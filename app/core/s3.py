"""AWS S3 media backend (used when ``DEBUG`` is false).

Keys, prefixes and content checks are enforced by ``app.core.storage``; this module only talks to S3.
Credentials come from boto3's default chain (the EC2 instance role in production) unless both
``AWS_ACCESS_KEY_ID`` and ``AWS_SECRET_ACCESS_KEY`` are set for local development.
"""

import io
from functools import lru_cache

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from app.core.config import reveal, settings

_PUBLIC_PREFIX = "public/"


def configured() -> bool:
    """Return whether S3 storage is configured."""
    # Credentials must either both be configured or both be absent (instance role).
    credentials_valid = bool(settings.aws_access_key_id) == bool(settings.aws_secret_access_key)
    return bool(settings.aws_region and settings.aws_s3_bucket_name and credentials_valid)


@lru_cache(maxsize=1)
def _client():
    kwargs = {
        "region_name": settings.aws_region,
        # SigV4 on the regional endpoint so presigned URLs are valid outside us-east-1.
        "config": Config(signature_version="s3v4", s3={"addressing_style": "virtual"}),
        "endpoint_url": f"https://s3.{settings.aws_region}.amazonaws.com",
    }
    if settings.aws_access_key_id and settings.aws_secret_access_key:
        kwargs["aws_access_key_id"] = settings.aws_access_key_id
        kwargs["aws_secret_access_key"] = reveal(settings.aws_secret_access_key)
    return boto3.client("s3", **kwargs)


def _bucket() -> str:
    return settings.aws_s3_bucket_name or ""


def public_url(key: str) -> str:
    """Return the CloudFront URL of a public object (direct S3 URL only if CloudFront is not configured)."""
    if settings.aws_cloudfront_domain:
        return f"https://{settings.aws_cloudfront_domain}/{key}"
    if settings.is_production:
        # Never persist a direct bucket URL in production: it 403s under Block Public Access.
        raise RuntimeError("AWS_CLOUDFRONT_DOMAIN is not configured.")
    # Local/staging convenience only; these URLs work only if the bucket allows reads.
    return f"https://{_bucket()}.s3.{settings.aws_region}.amazonaws.com/{key}"


def put(key: str, data: bytes, content_type: str) -> str | None:
    """Store ``data`` at ``key``; return its public URL for ``public/`` keys, else ``None``."""
    is_public = key.startswith(_PUBLIC_PREFIX)
    url = public_url(key) if is_public else None  # resolve first so a misconfiguration uploads nothing
    extra = {
        "ContentType": content_type,
        "ServerSideEncryption": "AES256",
        # Public keys are unique per upload, so CloudFront may cache them indefinitely.
        "CacheControl": "public, max-age=31536000, immutable" if is_public else "private, no-store",
    }
    _client().upload_fileobj(io.BytesIO(data), _bucket(), key, ExtraArgs=extra)
    return url


def presign(key: str, filename: str, content_type: str, expires: int) -> str:
    """Return a short-lived GET URL for a private object."""
    return _client().generate_presigned_url(
        "get_object",
        Params={
            "Bucket": _bucket(),
            "Key": key,
            "ResponseContentDisposition": f'attachment; filename="{filename}"',
            "ResponseContentType": content_type,
        },
        ExpiresIn=expires,
    )


def exists(key: str) -> bool:
    """Return whether ``key`` exists.

    Only "not found" counts as absent. With ``s3:ListBucket`` granted, S3 answers a missing key with 404,
    so a 403 means a real permission problem and is raised for callers to log and report as unavailable.
    """
    try:
        _client().head_object(Bucket=_bucket(), Key=key)
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code", ""))
        if code in {"404", "NoSuchKey", "NotFound"}:
            return False
        raise
    return True


def read(key: str) -> bytes:
    """Return the bytes of a stored object."""
    return _client().get_object(Bucket=_bucket(), Key=key)["Body"].read()


def delete(key: str) -> dict:
    """Delete an object by key. S3 deletes are idempotent, so a missing key also reports ``ok``."""
    _client().delete_object(Bucket=_bucket(), Key=key)
    return {"result": "ok"}
