"""Promotional campaigns shown on the customer portal with a live countdown.

A campaign is time-boxed marketing (Diwali Special, Weekend Specials, a
restaurant's own promotion …). It can optionally carry a discount on the
reservation fee, applied and re-validated by the booking service on the server.

Food-order discounts stay in ``app.models.offers`` (``FoodOrderOffer``): those are
restaurant-only, item/category scoped and drive the cart. Campaigns differ in
audience (platform-wide or one restaurant), target (reservation fee) and
presentation (banner, terms, countdown), so they live in their own table and
re-use the shared ``OfferDiscountType`` values.

Status is *derived* from ``is_active`` + ``starts_at``/``expires_at`` against the
server clock (see ``app.services.promotional_campaigns.campaign_status``) rather
than stored, so it can never go stale between a schedule and a background job.
"""

import uuid
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, Numeric, String, Text, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.database import Base


def now_utc() -> datetime:
    """Return the current time as a timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


class CampaignType(str, Enum):
    """Kind of promotional campaign (for example a discount or an announcement)."""

    FESTIVAL = "FESTIVAL"
    SEASONAL = "SEASONAL"
    WEEKEND = "WEEKEND"
    FLASH_SALE = "FLASH_SALE"
    RESTAURANT = "RESTAURANT"
    CUSTOM = "CUSTOM"


class CampaignStatus(str, Enum):
    """Lifecycle status of a promotional campaign."""

    SCHEDULED = "SCHEDULED"
    ACTIVE = "ACTIVE"
    EXPIRED = "EXPIRED"
    INACTIVE = "INACTIVE"


class PromotionalCampaign(Base):
    """An admin- or manager-created promotion shown to customers for a limited period."""

    __tablename__ = "promotional_campaigns"
    __table_args__ = (
        CheckConstraint("expires_at > starts_at", name="ck_promotional_campaigns_window"),
        CheckConstraint(
            "(discount_type IS NULL AND discount_value IS NULL) OR "
            "(discount_type IN ('PERCENTAGE', 'FIXED') AND discount_value > 0)",
            name="ck_promotional_campaigns_discount",
        ),
        CheckConstraint(
            "discount_type IS DISTINCT FROM 'PERCENTAGE' OR discount_value <= 100",
            name="ck_promotional_campaigns_percentage_cap",
        ),
        CheckConstraint("max_discount IS NULL OR max_discount > 0", name="ck_promotional_campaigns_max_discount"),
        CheckConstraint("minimum_booking_amount >= 0", name="ck_promotional_campaigns_minimum_nonnegative"),
        CheckConstraint("max_redemptions IS NULL OR max_redemptions > 0", name="ck_promotional_campaigns_max_uses"),
        CheckConstraint(
            "per_customer_limit IS NULL OR per_customer_limit > 0", name="ck_promotional_campaigns_customer_limit"
        ),
        CheckConstraint(
            "campaign_type IN ('FESTIVAL', 'SEASONAL', 'WEEKEND', 'FLASH_SALE', 'RESTAURANT', 'CUSTOM')",
            name="ck_promotional_campaigns_type",
        ),
        # Coupon codes are one namespace across the platform so a code never
        # resolves to two campaigns (global and restaurant-specific alike).
        Index(
            "uq_promotional_campaigns_coupon_code",
            text("upper(coupon_code)"),
            unique=True,
            postgresql_where=text("coupon_code IS NOT NULL"),
        ),
        # Customer listing: "live or upcoming, not yet expired" ordered by expiry.
        Index("ix_promotional_campaigns_active_expires", "is_active", "expires_at", "starts_at"),
        # Manager scope and restaurant-specific filtering.
        Index("ix_promotional_campaigns_restaurant_expires", "restaurant_id", "expires_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    banner_image_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    banner_public_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    campaign_type: Mapped[str] = mapped_column(
        String(20), nullable=False, default=CampaignType.CUSTOM.value, server_default=CampaignType.CUSTOM.value
    )
    discount_type: Mapped[str | None] = mapped_column(String(16), nullable=True)
    discount_value: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)
    max_discount: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)
    minimum_booking_amount: Mapped[Decimal] = mapped_column(
        Numeric(10, 2), nullable=False, default=Decimal("0.00"), server_default="0.00"
    )
    coupon_code: Mapped[str | None] = mapped_column(String(40), nullable=True)
    max_redemptions: Mapped[int | None] = mapped_column(Integer, nullable=True)
    per_customer_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    restaurant_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("restaurants.id", ondelete="CASCADE"), nullable=True
    )
    terms_and_conditions: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=now_utc)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc, onupdate=now_utc
    )

    @property
    def has_discount(self) -> bool:
        """Return whether the campaign carries a discount."""
        return self.discount_type is not None and self.discount_value is not None
