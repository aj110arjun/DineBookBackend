"""Cloudinary media backend (used when ``DEBUG`` is true)."""

import cloudinary
import cloudinary.uploader

from app.core.config import reveal, settings


cloudinary.config(
    cloud_name=settings.cloudinary_cloud_name,
    api_key=settings.cloudinary_api_key,
    api_secret=reveal(settings.cloudinary_api_secret),
)


def configured() -> bool:
    """Return whether all Cloudinary credentials are set."""
    return all((settings.cloudinary_cloud_name, settings.cloudinary_api_key, settings.cloudinary_api_secret))


def upload_file(file, folder: str, resource_type: str = "auto"):
    """Upload a file to Cloudinary under ``folder`` and return the API response."""
    result = cloudinary.uploader.upload(
        file,
        folder=folder,
        resource_type=resource_type,
    )
    return result


def delete_file(public_id: str, resource_type: str = "image"):
    """Delete a Cloudinary asset by its public id and return the API response."""
    return cloudinary.uploader.destroy(
        public_id,
        resource_type=resource_type,
    )
