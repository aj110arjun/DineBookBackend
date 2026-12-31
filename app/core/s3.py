"""AWS S3 media backend (used when ``DEBUG`` is false)."""

import io
import uuid
from functools import lru_cache

import boto3

from app.core.config import reveal, settings

# Callers already validate content; this only picks the stored Content-Type and extension.
_SIGNATURES = (
    (b"\xff\xd8\xff", "image/jpeg", ".jpg"),
    (b"\x89PNG\r\n\x1a\n", "image/png", ".png"),
    (b"%PDF", "application/pdf", ".pdf"),
)


def configured() -> bool:
    """Return whether S3 credentials, region and bucket are all set."""
    return all(
        (settings.aws_access_key_id, settings.aws_secret_access_key, settings.aws_region, settings.aws_s3_bucket_name)
    )


@lru_cache(maxsize=1)
def _client():
    return boto3.client(
        "s3",
        region_name=settings.aws_region,
        aws_access_key_id=settings.aws_access_key_id,
        aws_secret_access_key=reveal(settings.aws_secret_access_key),
    )


def _content_type(data: bytes) -> tuple[str, str]:
    for magic, mime, ext in _SIGNATURES:
        if data.startswith(magic):
            return mime, ext
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp", ".webp"
    return "application/octet-stream", ""


def _bucket_host() -> str:
    return f"{settings.aws_s3_bucket_name}.s3.{settings.aws_region}.amazonaws.com"


def public_url(key: str) -> str:
    """Return the public HTTPS URL of an object in the configured bucket."""
    return f"https://{_bucket_host()}/{key}"


def is_bucket_url(hostname: str) -> bool:
    """Return whether ``hostname`` is the configured bucket's virtual-hosted S3 host."""
    return configured() and hostname == _bucket_host()


def upload_file(file, folder: str, resource_type: str = "auto"):
    """Upload bytes or a file object under ``folder``; return ``public_id`` (S3 key) and ``secure_url``.

    ``resource_type`` is accepted for call-site compatibility; S3 stores every type the same way.
    """
    data = file.read() if hasattr(file, "read") else bytes(file)
    content_type, ext = _content_type(data)
    key = f"{folder.strip('/')}/{uuid.uuid4().hex}{ext}"
    _client().upload_fileobj(io.BytesIO(data), settings.aws_s3_bucket_name, key, ExtraArgs={"ContentType": content_type})
    return {"public_id": key, "secure_url": public_url(key)}


def delete_file(public_id: str, resource_type: str = "image"):
    """Delete an object by key. S3 deletes are idempotent, so a missing key also reports ``ok``."""
    _client().delete_object(Bucket=settings.aws_s3_bucket_name, Key=public_id)
    return {"result": "ok"}
