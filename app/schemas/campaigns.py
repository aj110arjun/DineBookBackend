"""Request/response models for promotional campaigns (customer, manager, admin)."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.campaigns import CampaignStatus, CampaignType

DiscountType = Literal["PERCENTAGE", "FIXED"]
COUPON_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_-]{2,39}$"


def _aware_utc(value: datetime | None) -> datetime | None:
    """Reject naive datetimes: an ambiguous wall-clock time cannot be a campaign deadline."""
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Include a timezone offset, for example 2026-10-25T23:59:00+05:30.")
    return value.astimezone(timezone.utc)


def _clean_text(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value or None


class CampaignFields(BaseModel):
    """Fields shared by create and update; every one is optional for PATCH."""

    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, min_length=3, max_length=120)
    description: str | None = Field(default=None, max_length=2000)
    campaign_type: CampaignType | None = None
    discount_type: DiscountType | None = None
    discount_value: Decimal | None = Field(default=None, gt=0, max_digits=10, decimal_places=2)
    max_discount: Decimal | None = Field(default=None, gt=0, max_digits=10, decimal_places=2)
    minimum_booking_amount: Decimal | None = Field(default=None, ge=0, max_digits=10, decimal_places=2)
    coupon_code: str | None = Field(default=None, pattern=COUPON_PATTERN)
    max_redemptions: int | None = Field(default=None, ge=1, le=1_000_000)
    per_customer_limit: int | None = Field(default=None, ge=1, le=1000)
    starts_at: datetime | None = None
    expires_at: datetime | None = None
    is_active: bool | None = None
    terms_and_conditions: str | None = Field(default=None, max_length=5000)

    @field_validator("starts_at", "expires_at")
    @classmethod
    def timezone_aware(cls, value: datetime | None) -> datetime | None:
        return _aware_utc(value)

    @field_validator("title", "description", "terms_and_conditions")
    @classmethod
    def strip_text(cls, value: str | None) -> str | None:
        return _clean_text(value)

    @field_validator("coupon_code")
    @classmethod
    def normalise_code(cls, value: str | None) -> str | None:
        return value.strip().upper() if value else None


class CampaignCreate(CampaignFields):
    """Request body for creating a campaign."""

    title: str = Field(min_length=3, max_length=120)
    campaign_type: CampaignType = CampaignType.CUSTOM
    starts_at: datetime
    expires_at: datetime
    is_active: bool = True
    # Admins only: omit/None for a platform-wide campaign. Managers' campaigns are
    # always scoped to their own restaurant and must not send this field.
    restaurant_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def consistent(self) -> CampaignCreate:
        validate_campaign_rules(
            discount_type=self.discount_type,
            discount_value=self.discount_value,
            max_discount=self.max_discount,
            starts_at=self.starts_at,
            expires_at=self.expires_at,
        )
        return self


class CampaignUpdate(CampaignFields):
    """Partial update; cross-field rules are re-checked on the merged record by the service."""

    restaurant_id: uuid.UUID | None = None


def validate_campaign_rules(
    *,
    discount_type: str | None,
    discount_value: Decimal | None,
    max_discount: Decimal | None,
    starts_at: datetime | None,
    expires_at: datetime | None,
) -> None:
    """Cross-field rules shared by the request models and the merged PATCH record."""
    if starts_at is not None and expires_at is not None and expires_at <= starts_at:
        raise ValueError("The campaign must end after it starts.")
    if (discount_type is None) != (discount_value is None):
        raise ValueError("Provide both a discount type and a discount value, or neither.")
    if discount_type == "PERCENTAGE" and discount_value is not None and discount_value > 100:
        raise ValueError("A percentage discount cannot exceed 100%.")
    if max_discount is not None and discount_type != "PERCENTAGE":
        raise ValueError("A maximum discount only applies to percentage discounts.")


class CampaignPublic(BaseModel):
    """What customers (and anonymous visitors) may see."""

    id: str
    title: str
    description: str | None
    banner_image_url: str | None
    campaign_type: str
    discount_type: str | None
    discount_value: float | None
    max_discount: float | None
    minimum_booking_amount: float
    coupon_code: str | None
    requires_coupon: bool
    status: CampaignStatus
    starts_at: datetime
    expires_at: datetime
    restaurant_id: str | None
    restaurant_name: str | None
    is_global: bool
    terms_and_conditions: str | None


class CampaignManaged(CampaignPublic):
    """Management view: adds activation, limits, usage and audit fields."""

    is_active: bool
    max_redemptions: int | None
    per_customer_limit: int | None
    redemptions: int
    created_at: datetime
    updated_at: datetime


class CampaignPage(BaseModel):
    """A page of campaigns visible to customers, with the server time for countdowns."""

    items: list[CampaignPublic]
    total: int
    page: int
    page_size: int
    # The countdown is computed client-side against this clock, not the browser's.
    server_time: datetime


class CampaignManagedPage(BaseModel):
    """A page of campaigns for administrators or managers, with the server time."""

    items: list[CampaignManaged]
    total: int
    page: int
    page_size: int
    server_time: datetime


class CampaignDetail(BaseModel):
    """One campaign with the server time for countdowns."""

    campaign: CampaignPublic
    server_time: datetime


class CampaignQuoteRequest(BaseModel):
    """Preview a campaign on a prospective booking; the fee is priced on the server."""

    model_config = ConfigDict(extra="forbid")

    restaurant_id: uuid.UUID
    table_ids: list[uuid.UUID] = Field(min_length=1, max_length=20)
    duration_minutes: int = Field(default=90, ge=30, le=720)
    campaign_id: uuid.UUID | None = None
    campaign_code: str | None = Field(default=None, max_length=40)

    @model_validator(mode="after")
    def one_reference(self) -> CampaignQuoteRequest:
        if self.campaign_id is None and not (self.campaign_code or "").strip():
            raise ValueError("Choose an offer or enter a campaign code.")
        return self


class CampaignQuote(BaseModel):
    """Result of pricing a booking with a campaign."""

    valid: bool
    reason: str | None = None
    campaign: CampaignPublic | None = None
    fee_before_discount: float
    discount_amount: float
    fee_after_discount: float
    server_time: datetime
