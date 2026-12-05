"""Documents uploaded with a manager's restaurant application."""

import enum
import uuid

from datetime import datetime, timezone

from sqlalchemy import DateTime, Enum, ForeignKey, Index, String
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.database import Base


class RestaurantDocumentType(str, enum.Enum):
    """Kind of registration document."""

    FSSAI_LICENSE = "FSSAI_LICENSE"
    BUSINESS_REGISTRATION = "BUSINESS_REGISTRATION"
    GST_CERTIFICATE = "GST_CERTIFICATE"
    OWNER_IDENTITY = "OWNER_IDENTITY"
    BRANDING_IMAGE = "BRANDING_IMAGE"


class RestaurantDocument(Base):
    """A registration document stored in Cloudinary for admin review."""

    __tablename__ = "restaurant_documents"
    __table_args__ = (
        Index(
            "ix_restaurant_documents_restaurant_type_created",
            "restaurant_id",
            "document_type",
            "created_at",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )

    restaurant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("restaurants.id", ondelete="CASCADE"),
        nullable=False,
    )

    document_type: Mapped[RestaurantDocumentType] = mapped_column(
        Enum(
            RestaurantDocumentType,
            name="restaurant_document_type",
        ),
        nullable=False,
    )

    file_name: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
    )

    file_path: Mapped[str] = mapped_column(
        String(500),
        nullable=False,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
