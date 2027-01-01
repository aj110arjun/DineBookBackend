"""Cloudinary media backend (used when ``DEBUG`` is true, i.e. local development only).

Keys, prefixes and content checks are enforced by ``app.core.storage``. Public keys are stored as
ordinary images; ``private/`` keys are stored as ``authenticated`` raw assets reachable only by signed URL.
"""

import time
from urllib.request import urlopen

import cloudinary
import cloudinary.api
import cloudinary.uploader
import cloudinary.utils

from app.core.config import reveal, settings


cloudinary.config(
    cloud_name=settings.cloudinary_cloud_name,
    api_key=settings.cloudinary_api_key,
    api_secret=reveal(settings.cloudinary_api_secret),
)

_IMAGE_EXTENSIONS = (".jpg", ".png", ".webp")


def configured() -> bool:
    """Return whether all Cloudinary credentials are set."""
    return all((settings.cloudinary_cloud_name, settings.cloudinary_api_key, settings.cloudinary_api_secret))


def _is_private(key: str) -> bool:
    return key.startswith("private/")


def _image_public_id(key: str) -> str:
    # Cloudinary image public ids carry no extension; legacy ids never had one.
    for extension in _IMAGE_EXTENSIONS:
        if key.endswith(extension):
            return key[: -len(extension)]
    return key


def _signed_private_url(key: str, expires: int, *, attachment: bool = False) -> str:
    return cloudinary.utils.private_download_url(
        key,
        "",
        resource_type="raw",
        type="authenticated",
        expires_at=int(time.time()) + expires,
        attachment=attachment,
    )


def public_url(key: str) -> str:
    """Return the delivery URL of a public image."""
    return cloudinary.utils.cloudinary_url(_image_public_id(key), resource_type="image", secure=True)[0]


def put(key: str, data: bytes, content_type: str) -> str | None:
    """Store ``data`` at ``key``; return its public URL for public keys, else ``None``."""
    if _is_private(key):
        cloudinary.uploader.upload(data, public_id=key, resource_type="raw", type="authenticated", overwrite=False)
        return None
    result = cloudinary.uploader.upload(data, public_id=_image_public_id(key), resource_type="image", overwrite=False)
    return result["secure_url"]


def presign(key: str, filename: str, content_type: str, expires: int) -> str:
    """Return a signed, expiring download URL for a private asset."""
    return _signed_private_url(key, expires, attachment=True)


def exists(key: str) -> bool:
    """Return whether the asset exists."""
    try:
        if _is_private(key):
            cloudinary.api.resource(key, resource_type="raw", type="authenticated")
        else:
            cloudinary.api.resource(_image_public_id(key), resource_type="image")
    except cloudinary.api.NotFound:
        return False
    return True


def read(key: str) -> bytes:
    """Return the bytes of a private asset via a freshly signed URL."""
    url = _signed_private_url(key, 60)
    with urlopen(url, timeout=20) as upstream:  # noqa: S310 - signed Cloudinary API URL  # nosec B310
        return upstream.read()


def delete(key: str) -> dict:
    """Delete an asset by key and return the API response."""
    if _is_private(key):
        return cloudinary.uploader.destroy(key, resource_type="raw", type="authenticated")
    return cloudinary.uploader.destroy(_image_public_id(key), resource_type="image")
