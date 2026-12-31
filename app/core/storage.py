"""Media storage entry point: ``DEBUG=true`` uses Cloudinary, ``DEBUG=false`` uses AWS S3.

Both backends return ``public_id`` and ``secure_url`` from uploads, so callers never branch.
The backend is chosen per call, so toggling ``settings.debug`` (e.g. in tests) takes effect at once.
"""

from app.core import cloudinary, s3
from app.core.config import settings


def _backend():
    return cloudinary if settings.debug else s3


def storage_configured() -> bool:
    """Return whether the active backend has all of its credentials."""
    return _backend().configured()


def upload_file(file, folder: str, resource_type: str = "auto"):
    """Upload ``file`` under ``folder`` with the active backend."""
    return _backend().upload_file(file, folder=folder, resource_type=resource_type)


def delete_file(public_id: str, resource_type: str = "image"):
    """Delete ``public_id`` with the active backend."""
    return _backend().delete_file(public_id, resource_type=resource_type)
