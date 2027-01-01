"""Authorised access to private restaurant registration documents.

Documents live under the ``private/`` storage prefix and ``restaurant_documents.file_path`` holds the
object key. Callers first scope the restaurant to the requester (admin review, or the owning manager);
this module then looks the document up *within that restaurant*, so a guessed document id or storage
key belonging to another restaurant is indistinguishable from a missing one (404).
"""

import logging
import uuid

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.core import storage
from app.models.restaurant_document import RestaurantDocument, RestaurantDocumentType

logger = logging.getLogger(__name__)

_NOT_FOUND = "Document not found."


def private_document(db: Session, restaurant_id: uuid.UUID, document_id: uuid.UUID) -> RestaurantDocument:
    """Return a private document of ``restaurant_id`` or raise 404."""
    document = (
        db.query(RestaurantDocument)
        .filter(
            RestaurantDocument.id == document_id,
            RestaurantDocument.restaurant_id == restaurant_id,
            RestaurantDocument.document_type != RestaurantDocumentType.BRANDING_IMAGE,
        )
        .first()
    )
    if document is None:
        raise HTTPException(404, _NOT_FOUND)
    if not storage.is_private_key(document.file_path):
        # Pre-migration rows still hold a legacy URL; run app/scripts/migrate_media_prefixes.py.
        logger.warning("Document %s has no private storage key; migration pending.", document.id)
        raise HTTPException(404, _NOT_FOUND)
    return document


def download_url(db: Session, restaurant_id: uuid.UUID, document_id: uuid.UUID) -> dict:
    """Return ``{"url", "expires_in"}`` for an authorised caller's document."""
    document = private_document(db, restaurant_id, document_id)
    try:
        if not storage.file_exists(document.file_path):
            raise HTTPException(404, _NOT_FOUND)
        return storage.generate_private_download_url(document.file_path, document.file_name)
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Unable to issue a download URL for document %s", document.id)
        raise HTTPException(503, "Document downloads are temporarily unavailable.") from exc


def read(db: Session, restaurant_id: uuid.UUID, document_id: uuid.UUID) -> tuple[RestaurantDocument, bytes, str]:
    """Return ``(document, bytes, content_type)`` for server-side streaming to an authorised caller."""
    document = private_document(db, restaurant_id, document_id)
    try:
        content, content_type = storage.read_private_file(document.file_path)
    except Exception as exc:
        logger.warning("Unable to read document %s from storage", document.id, exc_info=True)
        raise HTTPException(502, "Unable to load document preview.") from exc
    return document, content, content_type


def public_listing(document: RestaurantDocument) -> dict:
    """Serialise a document for admin/manager listings without exposing private storage locations."""
    is_branding = document.document_type == RestaurantDocumentType.BRANDING_IMAGE
    return {
        "id": str(document.id),
        "document_type": document.document_type.value,
        "file_name": document.file_name,
        # Branding images are public media; private documents are fetched via the download-url endpoint.
        "file_path": document.file_path if is_branding else None,
        "is_private": not is_branding,
        "created_at": document.created_at,
    }
