"""Coupon models, their item and category eligibility, and redemption records."""

import uuid
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.database import Base


def now_utc() -> datetime:
    """Return the current time as a timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


class OfferApplicationMode(str, Enum):
    """How a discount is applied; new records are always coupons, ``AUTOMATIC`` remains for historical rows."""

    AUTOMATIC = "AUTOMATIC"
    COUPON = "COUPON"


class OfferDiscountType(str, Enum):
    """Whether a discount is a percentage or a fixed amount."""

    PERCENTAGE = "PERCENTAGE"
    FIXED = "FIXED"


class OfferApplicability(str, Enum):
    """What a discount covers: the whole order, selected items or selected categories."""

    RESTAURANT = "RESTAURANT"
    ITEMS = "ITEMS"
    CATEGORIES = "CATEGORIES"


class OfferStatus(str, Enum):
    """Computed availability status of an offer (active, scheduled, expired and so on)."""

    ACTIVE = "ACTIVE"
    INACTIVE = "INACTIVE"
    SCHEDULED = "SCHEDULED"
    EXPIRED = "EXPIRED"
    EXHAUSTED = "EXHAUSTED"


class OfferRedemptionStatus(str, Enum):
    """Whether a redemption still counts towards usage limits."""

    APPLIED = "APPLIED"
    REVERSED = "REVERSED"


class FoodOrderOffer(Base):
    """A restaurant discount (coupon) with its value, limits, validity window and eligibility."""

    __tablename__ = "food_order_offers"
    __table_args__ = (
        Index("uq_food_order_offers_restaurant_code", "restaurant_id", text("upper(code)"), unique=True),
        CheckConstraint(
            "discount_percent > 0",
            name="ck_food_order_offer_discount_positive",
        ),
        CheckConstraint(
            "minimum_subtotal >= 0",
            name="ck_food_order_offer_minimum_nonnegative",
        ),
        CheckConstraint(
            "uses >= 0 AND (max_uses IS NULL OR (max_uses > 0 AND uses <= max_uses))",
            name="ck_food_order_offer_uses_within_limit",
        ),
        CheckConstraint(
            "discount_type IN ('PERCENTAGE', 'FIXED')",
            name="ck_food_order_offer_discount_type",
        ),
        CheckConstraint(
            "applicability IN ('RESTAURANT', 'ITEMS', 'CATEGORIES')",
            name="ck_food_order_offer_applicability",
        ),
        CheckConstraint("application_mode IN ('AUTOMATIC', 'COUPON')", name="ck_food_order_offer_application_mode"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    restaurant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("restaurants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    code: Mapped[str] = mapped_column(String(40), nullable=False)
    application_mode: Mapped[str] = mapped_column(
        String(16), nullable=False, default=OfferApplicationMode.AUTOMATIC.value, server_default="AUTOMATIC"
    )
    title: Mapped[str] = mapped_column(String(120), nullable=False, default="Offer")
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    discount_type: Mapped[str] = mapped_column(String(16), nullable=False, default=OfferDiscountType.PERCENTAGE.value)
    discount_percent: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    max_discount: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)
    minimum_subtotal: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False, default=Decimal("0.00"))
    per_customer_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    applicability: Mapped[str] = mapped_column(String(16), nullable=False, default=OfferApplicability.RESTAURANT.value)

    eligible_foods: Mapped[list["OfferEligibleFood"]] = relationship(
        back_populates="offer",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    eligible_categories: Mapped[list["OfferEligibleCategory"]] = relationship(
        back_populates="offer",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    max_uses: Mapped[int | None] = mapped_column(Integer, nullable=True)
    uses: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=now_utc)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=now_utc,
        onupdate=now_utc,
    )

    @property
    def eligible_food_ids(self) -> list[str]:
        """Return the ids of the foods this offer applies to."""
        return [str(link.food_id) for link in self.eligible_foods]

    @eligible_food_ids.setter
    def eligible_food_ids(self, values: list[str]) -> None:
        """Replace the foods this offer applies to."""
        self.eligible_foods = [OfferEligibleFood(food_id=uuid.UUID(str(value))) for value in values]

    @property
    def eligible_category_ids(self) -> list[str]:
        """Return the ids of the categories this offer applies to."""
        return [str(link.category_id) for link in self.eligible_categories]

    @eligible_category_ids.setter
    def eligible_category_ids(self, values: list[str]) -> None:
        """Replace the categories this offer applies to."""
        self.eligible_categories = [OfferEligibleCategory(category_id=uuid.UUID(str(value))) for value in values]


class OfferEligibleFood(Base):
    """Links an offer to a food it applies to."""

    __tablename__ = "offer_eligible_foods"

    offer_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("food_order_offers.id", ondelete="CASCADE"),
        primary_key=True,
    )
    food_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("food.id", ondelete="CASCADE"),
        primary_key=True,
    )

    offer: Mapped[FoodOrderOffer] = relationship(back_populates="eligible_foods")


class OfferEligibleCategory(Base):
    """Links an offer to a menu category it applies to."""

    __tablename__ = "offer_eligible_categories"

    offer_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("food_order_offers.id", ondelete="CASCADE"),
        primary_key=True,
    )
    category_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("categories.id", ondelete="CASCADE"),
        primary_key=True,
    )

    offer: Mapped[FoodOrderOffer] = relationship(back_populates="eligible_categories")


class OfferRedemption(Base):
    """Records an offer used on an order, for usage limits and reporting."""

    __tablename__ = "offer_redemptions"
    __table_args__ = (
        UniqueConstraint("order_id", "offer_id", name="uq_offer_redemptions_order_offer"),
        Index(
            "ix_offer_redemptions_offer_customer",
            "offer_id",
            "customer_id",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    offer_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("food_order_offers.id", ondelete="RESTRICT"),
        nullable=False,
    )
    order_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("food_orders.id", ondelete="RESTRICT"),
        nullable=False,
    )
    customer_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    discount_amount: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=OfferRedemptionStatus.APPLIED.value)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=now_utc)
