"""Promotional campaign rules: status, discount maths, listing, management and booking validation.

Time: every comparison uses the server's UTC clock (``utcnow``). Campaign
``starts_at``/``expires_at`` are stored as ``timestamptz``; naive values are
rejected at the API boundary and normalised defensively here. The validity
window is half-open — ``starts_at <= now < expires_at`` — so a campaign is
never both active and expired at its boundary instant.

Complexity: listing is one indexed query (``ix_promotional_campaigns_active_expires``)
with the restaurant name joined in, plus one COUNT — O(page) rows and no N+1.
Management listings fetch redemption counts for the whole page with a single
GROUP BY. Booking validation is O(1) queries: one row lock and two indexed
COUNTs (``ix_reservations_campaign_user``).
"""

from __future__ import annotations

import io
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

from fastapi import HTTPException, UploadFile
from sqlalchemy import case, func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Query, Session

from app.core.config import settings
from app.models.campaigns import CampaignStatus, PromotionalCampaign
from app.models.offers import OfferDiscountType
from app.models.reservation import Reservation, ReservationStatus
from app.models.restaurant import Restaurant, RestaurantStatus
from app.models.user import User
from app.schemas.campaigns import CampaignCreate, CampaignUpdate, validate_campaign_rules

logger = logging.getLogger(__name__)

CENT = Decimal("0.01")
VisibleState = Literal["ACTIVE", "UPCOMING", "CURRENT"]
# Reservations in these states no longer hold a campaign redemption.
RELEASED_RESERVATION_STATUSES = (
    ReservationStatus.CANCELLED.value,
    ReservationStatus.EXPIRED.value,
    ReservationStatus.REJECTED.value,
)


def utcnow() -> datetime:
    """Return the current time as a timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


def as_utc(value: datetime) -> datetime:
    """Return ``value`` as an aware UTC datetime."""
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def money(value: Decimal | int | float | str | None) -> Decimal:
    """Round a value to two decimal places as money."""
    return Decimal(str(value or 0)).quantize(CENT, rounding=ROUND_HALF_UP)


# ---------------------------------------------------------------------------
# Pure rules
# ---------------------------------------------------------------------------


def campaign_status(campaign: PromotionalCampaign, now: datetime) -> CampaignStatus:
    """Derive the status from the activation switch and the half-open window."""
    if not campaign.is_active:
        return CampaignStatus.INACTIVE
    if now < as_utc(campaign.starts_at):
        return CampaignStatus.SCHEDULED
    if now >= as_utc(campaign.expires_at):
        return CampaignStatus.EXPIRED
    return CampaignStatus.ACTIVE


def campaign_discount(campaign: PromotionalCampaign, amount: Decimal) -> Decimal:
    """Discount on ``amount``: percentage (optionally capped) or fixed, never above the amount."""
    amount = money(amount)
    if not campaign.has_discount or amount <= 0:
        return Decimal("0.00")
    value = Decimal(str(campaign.discount_value))
    if campaign.discount_type == OfferDiscountType.PERCENTAGE:
        discount = amount * value / Decimal("100")
        if campaign.max_discount is not None:
            discount = min(discount, Decimal(str(campaign.max_discount)))
    else:
        discount = value
    return min(money(discount), amount)


def public_data(campaign: PromotionalCampaign, now: datetime, restaurant_name: str | None = None) -> dict[str, Any]:
    """Serialise a campaign for customers, with its phase and countdown fields."""
    return {
        "id": str(campaign.id),
        "title": campaign.title,
        "description": campaign.description,
        "banner_image_url": campaign.banner_image_url,
        "campaign_type": campaign.campaign_type,
        "discount_type": campaign.discount_type,
        "discount_value": float(campaign.discount_value) if campaign.discount_value is not None else None,
        "max_discount": float(campaign.max_discount) if campaign.max_discount is not None else None,
        "minimum_booking_amount": float(campaign.minimum_booking_amount or 0),
        "coupon_code": campaign.coupon_code,
        "requires_coupon": campaign.coupon_code is not None,
        "status": campaign_status(campaign, now),
        "starts_at": as_utc(campaign.starts_at),
        "expires_at": as_utc(campaign.expires_at),
        "restaurant_id": str(campaign.restaurant_id) if campaign.restaurant_id else None,
        "restaurant_name": restaurant_name,
        "is_global": campaign.restaurant_id is None,
        "terms_and_conditions": campaign.terms_and_conditions,
    }


def managed_data(
    campaign: PromotionalCampaign, now: datetime, restaurant_name: str | None, redemptions: int
) -> dict[str, Any]:
    """Serialise a campaign for administrators and managers, with status and redemption count."""
    return {
        **public_data(campaign, now, restaurant_name),
        "is_active": campaign.is_active,
        "max_redemptions": campaign.max_redemptions,
        "per_customer_limit": campaign.per_customer_limit,
        "redemptions": redemptions,
        "created_at": as_utc(campaign.created_at),
        "updated_at": as_utc(campaign.updated_at),
    }


# ---------------------------------------------------------------------------
# Customer-facing queries
# ---------------------------------------------------------------------------


def _visible_query(db: Session) -> Query[Any]:
    """Active-switch campaigns that are global or belong to an approved restaurant."""
    return (
        db.query(PromotionalCampaign, Restaurant.name)
        .outerjoin(Restaurant, Restaurant.id == PromotionalCampaign.restaurant_id)
        .filter(
            PromotionalCampaign.is_active.is_(True),
            or_(PromotionalCampaign.restaurant_id.is_(None), Restaurant.status == RestaurantStatus.APPROVED),
        )
    )


def list_visible_campaigns(
    db: Session,
    *,
    state: VisibleState,
    restaurant_id: uuid.UUID | None,
    page: int,
    page_size: int,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Page of live (and/or upcoming) campaigns; expired ones are never listed."""
    now = now or utcnow()
    query = _visible_query(db).filter(PromotionalCampaign.expires_at > now)
    if state == "ACTIVE":
        query = query.filter(PromotionalCampaign.starts_at <= now)
    elif state == "UPCOMING":
        query = query.filter(PromotionalCampaign.starts_at > now)
    if restaurant_id is not None:
        # A restaurant's page shows its own campaigns and platform-wide ones.
        query = query.filter(
            or_(PromotionalCampaign.restaurant_id.is_(None), PromotionalCampaign.restaurant_id == restaurant_id)
        )
    total = query.order_by(None).count()
    # Live campaigns first, ending soonest; then upcoming ones, starting soonest.
    upcoming_last = case((PromotionalCampaign.starts_at > now, 1), else_=0)
    order_time = case(
        (PromotionalCampaign.starts_at > now, PromotionalCampaign.starts_at), else_=PromotionalCampaign.expires_at
    )
    rows = (
        query.order_by(upcoming_last, order_time, PromotionalCampaign.id)
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return {
        "items": [public_data(campaign, now, name) for campaign, name in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
        "server_time": now,
    }


def get_visible_campaign(db: Session, campaign_id: uuid.UUID, now: datetime | None = None) -> dict[str, Any]:
    """Return a campaign customers may see, or raise 404."""
    now = now or utcnow()
    row = _visible_query(db).filter(PromotionalCampaign.id == campaign_id).first()
    if row is None:
        raise HTTPException(status_code=404, detail="This offer is not available.")
    campaign, name = row
    return {"campaign": public_data(campaign, now, name), "server_time": now}


# ---------------------------------------------------------------------------
# Booking integration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AppliedCampaign:
    """A campaign applied to a booking fee, with the discount and resulting fee."""

    campaign: PromotionalCampaign
    fee_before_discount: Decimal
    discount_amount: Decimal

    @property
    def fee_after_discount(self) -> Decimal:
        """Return the booking fee after the campaign discount."""
        return money(self.fee_before_discount - self.discount_amount)


def redemption_counts(db: Session, campaign_id: uuid.UUID, customer_id: uuid.UUID) -> tuple[int, int]:
    """Return (all redemptions, this customer's) from reservations still holding the campaign."""
    held = (
        db.query(Reservation.user_id)
        .filter(
            Reservation.campaign_id == campaign_id,
            Reservation.status.notin_(RELEASED_RESERVATION_STATUSES),
        )
        .subquery()
    )
    total, mine = (
        db.query(
            func.count(),
            func.count().filter(held.c.user_id == customer_id),
        )
        .select_from(held)
        .one()
    )
    return int(total or 0), int(mine or 0)


def resolve_booking_campaign(
    db: Session,
    *,
    restaurant_id: uuid.UUID,
    customer_id: uuid.UUID,
    campaign_id: uuid.UUID | None,
    campaign_code: str | None,
    lock: bool,
    now: datetime | None = None,
) -> PromotionalCampaign:
    """Find and validate a campaign for a booking at ``restaurant_id`` (all non-amount rules).

    With ``lock=True`` the campaign row is locked ``FOR UPDATE`` so redemption
    limits are counted and claimed atomically by concurrent bookings. Callers
    must take this lock after any food-offer locks and before table locks
    (lock order: reservation → offers → campaign → tables → wallet → restaurant).
    """
    now = now or utcnow()
    code = (campaign_code or "").strip().upper() or None
    query = db.query(PromotionalCampaign)
    if code is not None:
        query = query.filter(func.upper(PromotionalCampaign.coupon_code) == code)
        if campaign_id is not None:
            query = query.filter(PromotionalCampaign.id == campaign_id)
    elif campaign_id is not None:
        query = query.filter(PromotionalCampaign.id == campaign_id)
    else:
        raise HTTPException(status_code=422, detail="Choose an offer or enter a campaign code.")
    if lock:
        query = query.with_for_update()
    campaign = query.first()
    if campaign is None:
        raise HTTPException(status_code=422, detail="This offer code was not found.")
    if campaign.coupon_code is not None and code is None:
        raise HTTPException(status_code=422, detail="Enter the campaign code to use this offer.")
    status = campaign_status(campaign, now)
    if status == CampaignStatus.SCHEDULED:
        raise HTTPException(status_code=422, detail="This offer has not started yet.")
    if status == CampaignStatus.EXPIRED:
        raise HTTPException(status_code=422, detail="This offer has expired.")
    if status == CampaignStatus.INACTIVE:
        raise HTTPException(status_code=422, detail="This offer is no longer available.")
    if campaign.restaurant_id is not None and campaign.restaurant_id != restaurant_id:
        raise HTTPException(status_code=422, detail="This offer is not valid at this restaurant.")
    if not campaign.has_discount:
        raise HTTPException(status_code=422, detail="This campaign does not include a booking discount.")
    if campaign.max_redemptions is not None or campaign.per_customer_limit is not None:
        total, mine = redemption_counts(db, campaign.id, customer_id)
        if campaign.max_redemptions is not None and total >= campaign.max_redemptions:
            raise HTTPException(status_code=422, detail="This offer has been fully redeemed.")
        if campaign.per_customer_limit is not None and mine >= campaign.per_customer_limit:
            raise HTTPException(status_code=422, detail="You have already used this offer the maximum number of times.")
    return campaign


def apply_campaign_to_fee(campaign: PromotionalCampaign, fee_amount: Decimal) -> AppliedCampaign:
    """Check the amount-based rules and compute the discount on the server-priced fee."""
    fee = money(fee_amount)
    minimum = money(campaign.minimum_booking_amount)
    if fee < minimum:
        raise HTTPException(
            status_code=422,
            detail=f"This offer needs a booking amount of at least ₹{minimum:.2f}.",
        )
    discount = campaign_discount(campaign, fee)
    if discount <= 0:
        raise HTTPException(status_code=422, detail="This offer does not reduce the price of this booking.")
    return AppliedCampaign(campaign=campaign, fee_before_discount=fee, discount_amount=discount)


# ---------------------------------------------------------------------------
# Management (admin: everything; manager: own restaurant only)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CampaignScope:
    """Who is managing: ``restaurant_id`` None means platform admin (all campaigns)."""

    actor: User
    restaurant_id: uuid.UUID | None

    @property
    def is_admin(self) -> bool:
        """Return whether the scope covers all restaurants (administrator)."""
        return self.restaurant_id is None


def manager_scope(db: Session, manager: User) -> CampaignScope:
    """Return the campaign scope of a manager (their restaurant only)."""
    restaurant_id = db.query(Restaurant.id).filter(Restaurant.manager_id == manager.id).scalar()
    if restaurant_id is None:
        raise HTTPException(status_code=404, detail="No restaurant is linked to this account.")
    return CampaignScope(actor=manager, restaurant_id=restaurant_id)


def admin_scope(admin: User) -> CampaignScope:
    """Return the campaign scope of an administrator (all restaurants)."""
    return CampaignScope(actor=admin, restaurant_id=None)


def _scoped(db: Session, scope: CampaignScope) -> Query[Any]:
    query = db.query(PromotionalCampaign, Restaurant.name).outerjoin(
        Restaurant, Restaurant.id == PromotionalCampaign.restaurant_id
    )
    if not scope.is_admin:
        query = query.filter(PromotionalCampaign.restaurant_id == scope.restaurant_id)
    return query


def _redemptions_by_campaign(db: Session, campaign_ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
    if not campaign_ids:
        return {}
    rows = (
        db.query(Reservation.campaign_id, func.count(Reservation.id))
        .filter(
            Reservation.campaign_id.in_(campaign_ids),
            Reservation.status.notin_(RELEASED_RESERVATION_STATUSES),
        )
        .group_by(Reservation.campaign_id)
        .all()
    )
    return {campaign_id: int(count) for campaign_id, count in rows if campaign_id is not None}


def list_managed_campaigns(
    db: Session,
    scope: CampaignScope,
    *,
    status: CampaignStatus | None,
    restaurant_id: uuid.UUID | None,
    scope_filter: Literal["ALL", "GLOBAL", "RESTAURANT"],
    search: str,
    page: int,
    page_size: int,
) -> dict[str, Any]:
    """List the campaigns in a scope with filters and pagination."""
    now = utcnow()
    query = _scoped(db, scope)
    if scope.is_admin and restaurant_id is not None:
        query = query.filter(PromotionalCampaign.restaurant_id == restaurant_id)
    if scope.is_admin and scope_filter == "GLOBAL":
        query = query.filter(PromotionalCampaign.restaurant_id.is_(None))
    elif scope.is_admin and scope_filter == "RESTAURANT":
        query = query.filter(PromotionalCampaign.restaurant_id.is_not(None))
    if search.strip():
        needle = f"%{search.strip()}%"
        query = query.filter(
            or_(PromotionalCampaign.title.ilike(needle), PromotionalCampaign.coupon_code.ilike(needle))
        )
    if status == CampaignStatus.INACTIVE:
        query = query.filter(PromotionalCampaign.is_active.is_(False))
    elif status is not None:
        query = query.filter(PromotionalCampaign.is_active.is_(True))
        if status == CampaignStatus.SCHEDULED:
            query = query.filter(PromotionalCampaign.starts_at > now)
        elif status == CampaignStatus.ACTIVE:
            query = query.filter(PromotionalCampaign.starts_at <= now, PromotionalCampaign.expires_at > now)
        else:
            query = query.filter(PromotionalCampaign.expires_at <= now)
    total = query.order_by(None).count()
    rows = (
        query.order_by(PromotionalCampaign.expires_at.desc(), PromotionalCampaign.id)
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    counts = _redemptions_by_campaign(db, [campaign.id for campaign, _ in rows])
    return {
        "items": [managed_data(campaign, now, name, counts.get(campaign.id, 0)) for campaign, name in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
        "server_time": now,
    }


def _owned(db: Session, scope: CampaignScope, campaign_id: uuid.UUID, *, lock: bool = False) -> PromotionalCampaign:
    query = db.query(PromotionalCampaign).filter(PromotionalCampaign.id == campaign_id)
    if not scope.is_admin:
        query = query.filter(PromotionalCampaign.restaurant_id == scope.restaurant_id)
    if lock:
        query = query.with_for_update()
    campaign = query.first()
    if campaign is None:
        # 404 for other tenants' campaigns too: never reveal they exist.
        raise HTTPException(status_code=404, detail="Campaign not found.")
    return campaign


def managed_campaign(db: Session, scope: CampaignScope, campaign_id: uuid.UUID) -> dict[str, Any]:
    """Return one campaign in a scope."""
    campaign = _owned(db, scope, campaign_id)
    return _managed_response(db, campaign)


def _managed_response(db: Session, campaign: PromotionalCampaign) -> dict[str, Any]:
    name = None
    if campaign.restaurant_id is not None:
        name = db.query(Restaurant.name).filter(Restaurant.id == campaign.restaurant_id).scalar()
    count = _redemptions_by_campaign(db, [campaign.id]).get(campaign.id, 0)
    return managed_data(campaign, utcnow(), name, count)


def _check_restaurant(db: Session, restaurant_id: uuid.UUID) -> None:
    if db.query(Restaurant.id).filter(Restaurant.id == restaurant_id).first() is None:
        raise HTTPException(status_code=404, detail="Restaurant not found.")


def _check_conflicts(db: Session, campaign: PromotionalCampaign) -> None:
    """Reject a duplicate coupon code, or the same title running in an overlapping window for the same audience."""
    if campaign.coupon_code:
        clash = (
            db.query(PromotionalCampaign.id)
            .filter(
                func.upper(PromotionalCampaign.coupon_code) == campaign.coupon_code.upper(),
                PromotionalCampaign.id != campaign.id,
            )
            .first()
        )
        if clash is not None:
            raise HTTPException(status_code=409, detail="Another campaign already uses this campaign code.")
    same_scope = (
        PromotionalCampaign.restaurant_id.is_(None)
        if campaign.restaurant_id is None
        else PromotionalCampaign.restaurant_id == campaign.restaurant_id
    )
    duplicate = (
        db.query(PromotionalCampaign.id)
        .filter(
            PromotionalCampaign.id != campaign.id,
            same_scope,
            func.lower(PromotionalCampaign.title) == campaign.title.lower(),
            PromotionalCampaign.starts_at < campaign.expires_at,
            PromotionalCampaign.expires_at > campaign.starts_at,
        )
        .first()
    )
    if duplicate is not None:
        raise HTTPException(
            status_code=409, detail="A campaign with this title already runs during these dates for the same audience."
        )


def _validate_merged(campaign: PromotionalCampaign) -> None:
    try:
        validate_campaign_rules(
            discount_type=campaign.discount_type,
            discount_value=campaign.discount_value,
            max_discount=campaign.max_discount,
            starts_at=as_utc(campaign.starts_at),
            expires_at=as_utc(campaign.expires_at),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _commit(db: Session) -> None:
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        # The unique index is the final guard against two simultaneous creations.
        raise HTTPException(status_code=409, detail="Another campaign already uses this campaign code.") from exc


def create_campaign(db: Session, scope: CampaignScope, payload: CampaignCreate) -> dict[str, Any]:
    """Create a campaign in a scope."""
    data = payload.model_dump(exclude={"restaurant_id"})
    if scope.is_admin:
        restaurant_id = payload.restaurant_id
        if restaurant_id is not None:
            _check_restaurant(db, restaurant_id)
    else:
        if payload.restaurant_id is not None and payload.restaurant_id != scope.restaurant_id:
            raise HTTPException(status_code=403, detail="Managers can only create campaigns for their own restaurant.")
        restaurant_id = scope.restaurant_id
    if data.get("minimum_booking_amount") is None:
        data["minimum_booking_amount"] = Decimal("0.00")
    campaign = PromotionalCampaign(
        id=uuid.uuid4(),
        restaurant_id=restaurant_id,
        created_by_id=scope.actor.id,
        **{key: value.value if hasattr(value, "value") else value for key, value in data.items()},
    )
    _check_conflicts(db, campaign)
    db.add(campaign)
    _commit(db)
    logger.info("Campaign %s created by user %s", campaign.id, scope.actor.id)
    return _managed_response(db, campaign)


def update_campaign(
    db: Session, scope: CampaignScope, campaign_id: uuid.UUID, payload: CampaignUpdate
) -> dict[str, Any]:
    """Update a campaign in a scope."""
    changes = payload.model_dump(exclude_unset=True)
    campaign = _owned(db, scope, campaign_id, lock=True)
    if "restaurant_id" in changes:
        new_restaurant = changes.pop("restaurant_id")
        if not scope.is_admin:
            if new_restaurant != scope.restaurant_id:
                raise HTTPException(status_code=403, detail="Managers cannot move a campaign to another audience.")
        elif new_restaurant != campaign.restaurant_id:
            if _redemptions_by_campaign(db, [campaign.id]).get(campaign.id):
                raise HTTPException(
                    status_code=409, detail="A campaign that has been redeemed cannot change its audience."
                )
            if new_restaurant is not None:
                _check_restaurant(db, new_restaurant)
            campaign.restaurant_id = new_restaurant
    for required in ("title", "starts_at", "expires_at", "campaign_type", "is_active", "minimum_booking_amount"):
        if required in changes and changes[required] is None:
            raise HTTPException(status_code=422, detail=f"{required.replace('_', ' ').capitalize()} cannot be empty.")
    for key, value in changes.items():
        setattr(campaign, key, value.value if hasattr(value, "value") else value)
    _validate_merged(campaign)
    _check_conflicts(db, campaign)
    _commit(db)
    logger.info("Campaign %s updated by user %s", campaign.id, scope.actor.id)
    return _managed_response(db, campaign)


def delete_campaign(db: Session, scope: CampaignScope, campaign_id: uuid.UUID) -> None:
    """Delete a campaign in a scope and its banner."""
    campaign = _owned(db, scope, campaign_id, lock=True)
    used = db.query(Reservation.id).filter(Reservation.campaign_id == campaign.id).first()
    if used is not None:
        raise HTTPException(
            status_code=409, detail="This campaign has been used on bookings. Deactivate it instead of deleting it."
        )
    public_id = campaign.banner_public_id
    db.delete(campaign)
    db.commit()
    _cleanup_banner(public_id)
    logger.info("Campaign %s deleted by user %s", campaign_id, scope.actor.id)


def _cleanup_banner(public_id: str | None) -> None:
    if not public_id:
        return
    try:
        from app.core.cloudinary import delete_file

        delete_file(public_id, resource_type="image")
    except Exception:  # noqa: BLE001 - storage cleanup must never fail the request
        logger.warning("Unable to clean up a detached campaign banner.")


def replace_banner(db: Session, scope: CampaignScope, campaign_id: uuid.UUID, image: UploadFile) -> dict[str, Any]:
    """Upload a campaign banner and replace the old one."""
    from app.core.cloudinary import upload_file
    from app.services.customer_profile import validated_avatar

    _owned(db, scope, campaign_id)  # 404 before reading the upload
    content = validated_avatar(image, label="Campaign banners")
    if not all((settings.cloudinary_cloud_name, settings.cloudinary_api_key, settings.cloudinary_api_secret)):
        raise HTTPException(status_code=503, detail="Banner uploads are currently unavailable.")
    db.commit()  # no lock or transaction is held during the upload
    new_public_id = None
    try:
        result = upload_file(
            io.BytesIO(content), folder=f"dinebook/campaign-banners/{campaign_id}", resource_type="image"
        )
        new_public_id, url = result.get("public_id"), result.get("secure_url")
        if (
            not isinstance(new_public_id, str)
            or not 1 <= len(new_public_id) <= 255
            or not isinstance(url, str)
            or not url.startswith("https://")
            or len(url) > 2048
        ):
            raise ValueError("Incomplete image provider response")
        campaign = _owned(db, scope, campaign_id, lock=True)
        old_public_id = campaign.banner_public_id
        campaign.banner_image_url, campaign.banner_public_id = url, new_public_id
        db.commit()
    except HTTPException:
        db.rollback()
        _cleanup_banner(new_public_id)
        raise
    except Exception as exc:
        db.rollback()
        _cleanup_banner(new_public_id)
        raise HTTPException(status_code=502, detail="Unable to save the banner. Please try again.") from exc
    if old_public_id != new_public_id:
        _cleanup_banner(old_public_id)
    return _managed_response(db, campaign)


def remove_banner(db: Session, scope: CampaignScope, campaign_id: uuid.UUID) -> dict[str, Any]:
    """Remove a campaign's banner."""
    campaign = _owned(db, scope, campaign_id, lock=True)
    public_id = campaign.banner_public_id
    campaign.banner_image_url = None
    campaign.banner_public_id = None
    db.commit()
    _cleanup_banner(public_id)
    return _managed_response(db, campaign)


# ---------------------------------------------------------------------------
# Customer quote (preview only — booking re-validates and re-prices under locks)
# ---------------------------------------------------------------------------


def quote_campaign(
    db: Session,
    customer: User,
    *,
    restaurant_id: uuid.UUID,
    table_ids: list[uuid.UUID],
    duration_minutes: int,
    campaign_id: uuid.UUID | None,
    campaign_code: str | None,
) -> dict[str, Any]:
    """Price a booking fee with a campaign for a customer, checking eligibility and limits."""
    from app.models.dining import DiningTable
    from app.services.reservation_pricing import reservation_fee_quote

    now = utcnow()
    unique_ids = list(dict.fromkeys(table_ids))
    tables = (
        db.query(DiningTable)
        .join(Restaurant, Restaurant.id == DiningTable.restaurant_id)
        .filter(
            DiningTable.id.in_(unique_ids),
            DiningTable.restaurant_id == restaurant_id,
            Restaurant.status == RestaurantStatus.APPROVED,
        )
        .all()
    )
    if len(tables) != len(unique_ids):
        raise HTTPException(status_code=404, detail="Select tables from this restaurant first.")
    fee = money(reservation_fee_quote(tables, duration_minutes)["fee_amount"])
    result: dict[str, Any] = {
        "valid": False,
        "reason": None,
        "campaign": None,
        "fee_before_discount": float(fee),
        "discount_amount": 0.0,
        "fee_after_discount": float(fee),
        "server_time": now,
    }
    try:
        campaign = resolve_booking_campaign(
            db,
            restaurant_id=restaurant_id,
            customer_id=customer.id,
            campaign_id=campaign_id,
            campaign_code=campaign_code,
            lock=False,
            now=now,
        )
        result["campaign"] = public_data(campaign, now)
        applied = apply_campaign_to_fee(campaign, fee)
    except HTTPException as exc:
        result["reason"] = exc.detail
        return result
    result.update(
        valid=True,
        discount_amount=float(applied.discount_amount),
        fee_after_discount=float(applied.fee_after_discount),
    )
    return result
