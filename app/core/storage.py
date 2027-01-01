"""Media storage entry point: ``DEBUG=true`` uses Cloudinary, ``DEBUG=false`` uses AWS S3.

Two storage classes share one bucket:

* ``public/...``  — images anyone may see (menu, avatars, restaurant branding, campaign banners).
  Served through CloudFront; ``upload_public_file`` returns the public URL.
* ``private/...`` — registration and identity documents. Never given a permanent URL; callers
  must authorise the requester, then use ``generate_private_download_url`` (short-lived) or
  ``read_private_file`` (server-side streaming).

This module owns every key, prefix and content rule so both backends stay thin. The backend is
chosen per call, so toggling ``settings.debug`` (e.g. in tests) takes effect at once.
"""

import logging
import re
import unicodedata
import uuid
from urllib.parse import quote

from app.core import cloudinary, s3
from app.core.config import settings

logger = logging.getLogger(__name__)

PUBLIC_PREFIX = "public/"
PRIVATE_PREFIX = "private/"

# Hard ceiling; callers enforce their own (smaller) per-feature limits first.
MAX_STORED_FILE_BYTES = 10 * 1024 * 1024

_JPEG, _PNG, _WEBP, _PDF = "image/jpeg", "image/png", "image/webp", "application/pdf"
PUBLIC_CONTENT_TYPES = frozenset({_JPEG, _PNG, _WEBP})
PRIVATE_CONTENT_TYPES = frozenset({_PDF, _JPEG, _PNG})
_EXTENSIONS = {_JPEG: ".jpg", _PNG: ".png", _WEBP: ".webp", _PDF: ".pdf"}

_SEGMENT = r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}"
_FOLDER_RE = re.compile(rf"{_SEGMENT}(?:/{_SEGMENT}){{0,7}}")
_GENERATED_KEY_RE = re.compile(
    rf"(?:public|private)/{_SEGMENT}(?:/{_SEGMENT}){{0,7}}/[0-9a-f]{{32}}\.(?:jpg|png|webp|pdf)"
)
# Keys written before the public/private split (``dinebook/...``); only ever deleted, never served.
_LEGACY_KEY_RE = re.compile(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_.-]+){0,10}")


class InvalidStorageRequest(ValueError):
    """Raised for content, size, prefix or key violations. Messages are safe to show users."""


def _backend():
    return cloudinary if settings.debug else s3


def storage_configured() -> bool:
    """Return whether the active backend has all of its settings."""
    return _backend().configured()


def detect_content_type(data: bytes) -> str | None:
    """Return the MIME type implied by the file's magic bytes, or ``None`` if unrecognised."""
    if data.startswith(b"\xff\xd8\xff"):
        return _JPEG
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return _PNG
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return _WEBP
    if data.startswith(b"%PDF-"):
        return _PDF
    return None


def _read(file) -> bytes:
    return file.read() if hasattr(file, "read") else bytes(file)


def _build_key(prefix: str, folder: str, data: bytes, allowed: frozenset[str]) -> tuple[str, str]:
    folder = folder.strip("/")
    if folder.split("/", 1)[0] in {"public", "private"}:
        raise InvalidStorageRequest("Storage folders must not include a public/ or private/ prefix.")
    if not _FOLDER_RE.fullmatch(folder):
        raise InvalidStorageRequest("Invalid storage folder.")
    if not data:
        raise InvalidStorageRequest("The uploaded file is empty.")
    if len(data) > MAX_STORED_FILE_BYTES:
        raise InvalidStorageRequest("The uploaded file is too large.")
    content_type = detect_content_type(data)
    if content_type not in allowed:
        raise InvalidStorageRequest("The uploaded file type is not allowed.")
    return f"{prefix}{folder}/{uuid.uuid4().hex}{_EXTENSIONS[content_type]}", content_type


def is_private_key(value: str | None) -> bool:
    """Return whether ``value`` is a well-formed key under ``private/``."""
    return bool(value and value.startswith(PRIVATE_PREFIX) and _GENERATED_KEY_RE.fullmatch(value))


def _require_private_key(key: str) -> None:
    if not is_private_key(key):
        raise InvalidStorageRequest("Only private storage keys can be used here.")


def upload_public_file(file, folder: str) -> dict:
    """Upload a public image under ``public/<folder>/``; return ``public_id`` (the key) and ``secure_url``."""
    data = _read(file)
    key, content_type = _build_key(PUBLIC_PREFIX, folder, data, PUBLIC_CONTENT_TYPES)
    url = _backend().put(key, data, content_type)
    logger.info("Stored public object %s (%s, %d bytes)", key, content_type, len(data))
    return {"public_id": key, "secure_url": url}


def upload_private_file(file, folder: str) -> dict:
    """Upload a private document under ``private/<folder>/``; return only ``public_id`` (the key), never a URL."""
    data = _read(file)
    key, content_type = _build_key(PRIVATE_PREFIX, folder, data, PRIVATE_CONTENT_TYPES)
    _backend().put(key, data, content_type)
    logger.info("Stored private object %s (%s, %d bytes)", key, content_type, len(data))
    return {"public_id": key}


def generate_public_url(key: str) -> str:
    """Return the public (CloudFront) URL of a ``public/`` key."""
    if not key.startswith(PUBLIC_PREFIX) or not _GENERATED_KEY_RE.fullmatch(key):
        raise InvalidStorageRequest("Only public storage keys have a public URL.")
    return _backend().public_url(key)


def _content_type_for_key(key: str) -> str:
    return next(mime for mime, extension in _EXTENSIONS.items() if key.endswith(extension))


def _download_filename(filename: str | None, key: str) -> str:
    name = re.sub(r"[^A-Za-z0-9._ -]", "_", (filename or "").replace("\\", "/").rsplit("/", 1)[-1])
    return name.strip(" .")[:120] or f"document{key[key.rfind('.') :]}"


def content_disposition(disposition: str, filename: str | None, key: str) -> str:
    """Return a header-safe ``Content-Disposition`` for ``filename`` (RFC 6266 / RFC 5987).

    The quoted ``filename`` is an ASCII-only fallback; ``filename*`` carries the original UTF-8 name
    percent-encoded, so CR/LF, quotes and non-Latin-1 characters can never reach the raw header.
    """
    base = (filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    base = "".join(character for character in base if unicodedata.category(character)[0] != "C").strip(" .")[:120]
    ascii_name = _download_filename(base, key)
    if not base or base == ascii_name:
        return f'{disposition}; filename="{ascii_name}"'
    return f"{disposition}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(base, safe='')}"


def generate_private_download_url(key: str, filename: str | None = None) -> dict:
    """Return ``{"url", "expires_in"}``: a short-lived download URL for a private key.

    Callers MUST have authorised the requester for this specific document first.
    """
    _require_private_key(key)
    expires = settings.aws_private_url_expiry_seconds
    url = _backend().presign(key, _download_filename(filename, key), _content_type_for_key(key), expires)
    # Log the key only: the URL's query string is a bearer credential.
    logger.info("Issued private download URL for %s (expires in %ss)", key, expires)
    return {"url": url, "expires_in": expires}


def read_private_file(key: str) -> tuple[bytes, str]:
    """Return ``(bytes, content_type)`` of a private object for server-side streaming (after authorisation)."""
    _require_private_key(key)
    return _backend().read(key), _content_type_for_key(key)


def file_exists(key: str) -> bool:
    """Return whether a generated (public or private) key exists in storage."""
    if not _GENERATED_KEY_RE.fullmatch(key):
        raise InvalidStorageRequest("Invalid storage key.")
    return _backend().exists(key)


def delete_file(public_id: str, resource_type: str | None = None) -> dict:
    """Delete an object by key. ``resource_type`` is accepted for legacy call sites and ignored."""
    if ".." in public_id or not (_GENERATED_KEY_RE.fullmatch(public_id) or _LEGACY_KEY_RE.fullmatch(public_id)):
        raise InvalidStorageRequest("Invalid storage key.")
    return _backend().delete(public_id)
