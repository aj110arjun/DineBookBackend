"""Food orders and coupons: customer checkout, reservation orders, walk-in orders, kitchen status changes and coupon
management.
"""

import uuid
from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy.orm import Session
from sqlalchemy import String, cast, false, func, or_
from sqlalchemy.exc import IntegrityError

from app.db.database import get_db
from app.core.config import settings
from app.models.dining import DiningTable
from app.models.menu import Category, Food, FoodVariant
from app.models.orders import FoodOrder, OrderServiceType, OrderSource, OrderStatus
from app.models.booking import BookingSession
from app.services.booking_reference import normalize_reference, order_code, session_for_reservation
from app.models.offers import (
    FoodOrderOffer,
    OfferApplicationMode,
    OfferApplicability,
    OfferDiscountType,
    OfferRedemption,
    OfferRedemptionStatus,
    OfferStatus,
)
from app.models.payment_values import PaymentMethod, PaymentStatus
from app.models.reservation import Reservation, ReservationFulfillmentType, ReservationStatus, ReservationTable
from app.models.restaurant import Restaurant, RestaurantStatus
from app.models.user import User
from app.models.wallet import WalletAccount, WalletTransaction, WalletTransactionType
from app.models.realtime import RealtimeEvent
from app.services.notifications import notify_order_status, notify_wallet_transaction
from app.services.cart_discounts import CartOfferPricing, allocate_discount, applied_offer_totals
from app.services.restaurant_wallet import record_restaurant_payment, reverse_restaurant_payment
from app.routers.auth.admin_auth import current_admin
from app.routers.auth.chef_auth import current_chef
from app.routers.auth.customer_auth import current_customer
from app.routers.auth.manager_auth import current_manager

customer_router = APIRouter(prefix="/api/customer/orders", tags=["customer orders"])
customer_reservation_orders_router = APIRouter(prefix="/api/customer/reservations", tags=["reservation orders"])
manager_router = APIRouter(prefix="/api/manager/orders", tags=["manager orders"])
manager_reservation_orders_router = APIRouter(prefix="/api/manager/reservations", tags=["manager reservation orders"])
chef_router = APIRouter(prefix="/api/chef/orders", tags=["chef orders"])
chef_reservation_orders_router = APIRouter(prefix="/api/chef/reservations", tags=["chef reservation orders"])
admin_router = APIRouter(prefix="/api/admin/orders", tags=["admin order support"])
PREORDER_ORDER_NAMESPACE = uuid.UUID("89dd0385-bbad-4aeb-b600-bf4377641e10")
CENT = Decimal("0.01")
MANAGER_TRANSITIONS = {
    OrderStatus.PLACED: {OrderStatus.ACCEPTED, OrderStatus.REJECTED, OrderStatus.CANCELLED},
    OrderStatus.ACCEPTED: {OrderStatus.CANCELLED},
    OrderStatus.PREPARING: {OrderStatus.CANCELLED},
    OrderStatus.READY: {OrderStatus.COMPLETED},
    OrderStatus.SERVED: {OrderStatus.COMPLETED},
}
CHEF_TRANSITIONS = {
    OrderStatus.ACCEPTED: {OrderStatus.PREPARING},
    OrderStatus.PREPARING: {OrderStatus.READY},
    OrderStatus.READY: {OrderStatus.SERVED},
}


def record_order_event(
    db: Session,
    order: FoodOrder,
    previous_status: str | None = None,
    actor: User | None = None,
    reason: str | None = None,
) -> None:
    """Write an order status change to the realtime event stream."""
    data = {
        "status": order.status,
        "payment_status": order.payment_status,
        "actor_id": str(actor.id) if actor else None,
        "occurred_at": datetime.now(timezone.utc).isoformat(),
    }
    if previous_status is not None:
        data.update({"previous_status": previous_status, "reason": reason})
    db.add(
        RealtimeEvent(
            user_id=order.customer_id,
            restaurant_id=order.restaurant_id,
            event_type="order.status_changed",
            resource_id=str(order.id),
            data=data,
        )
    )
    notify_order_status(db, order, previous_status)


def send_placed_order_to_kitchen(db: Session, order: FoodOrder, actor: User) -> None:
    """Accept a placed order so it appears in the kitchen queue, and notify staff."""
    order.status = OrderStatus.ACCEPTED
    order.accepted_at = datetime.now(timezone.utc)
    record_order_event(db, order, OrderStatus.PLACED, actor)


def reverse_offer_redemption(db: Session, order: FoodOrder) -> None:
    """Mark an order's coupon redemptions as reversed and release their usage."""
    redemptions = (
        db.query(OfferRedemption)
        .filter(OfferRedemption.order_id == order.id, OfferRedemption.status == OfferRedemptionStatus.APPLIED)
        .order_by(OfferRedemption.offer_id)
        .with_for_update()
        .all()
    )
    for redemption in redemptions:
        offer = db.query(FoodOrderOffer).filter(FoodOrderOffer.id == redemption.offer_id).with_for_update().first()
        if offer is not None:
            offer.uses = max(0, offer.uses - 1)
        redemption.status = OfferRedemptionStatus.REVERSED


@customer_router.get("/tax-rate")
def customer_order_tax_rate(customer: User = Depends(current_customer)) -> dict:
    """Expose the server-configured rate so checkout can preview the authoritative tax."""
    return {"tax_percent": float(settings.order_tax_percent)}


def utc_instant(value: datetime | None) -> datetime | None:
    """Return ``value`` as an aware UTC datetime, treating naive values as UTC."""
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.utcoffset() is None else value.astimezone(timezone.utc)


def calculate_offer_discount(offer: FoodOrderOffer, eligible_subtotal: Decimal) -> Decimal:
    """Calculate one offer against the deduplicated eligible merchandise subtotal."""
    base = Decimal(eligible_subtotal).quantize(CENT, rounding=ROUND_HALF_UP)
    raw = (
        base * Decimal(offer.discount_percent) / Decimal("100.00")
        if offer.discount_type == OfferDiscountType.PERCENTAGE
        else Decimal(offer.discount_percent)
    )
    if offer.max_discount is not None:
        raw = min(raw, Decimal(offer.max_discount))
    return min(raw, base).quantize(CENT, rounding=ROUND_HALF_UP)


def customer_offer_uses(db: Session, offer_id: uuid.UUID, customer_id: uuid.UUID) -> int:
    """Return how many times a customer has used an offer, including uses held by active reservations."""
    redemptions = (
        db.query(OfferRedemption.id)
        .filter(
            OfferRedemption.offer_id == offer_id,
            OfferRedemption.customer_id == customer_id,
            OfferRedemption.status == OfferRedemptionStatus.APPLIED,
        )
        .count()
    )
    reservations = (
        db.query(Reservation)
        .filter(
            Reservation.user_id == customer_id,
            Reservation.status.in_(
                (ReservationStatus.PENDING_PAYMENT, ReservationStatus.CONFIRMED, ReservationStatus.SEATED)
            ),
        )
        .all()
    )
    claim_ids = [
        row.id
        for row in reservations
        if any(
            entry["id"] == str(offer_id)
            for entry in applied_offer_totals(
                row.preorder_items, row.preorder_offer_id, row.preorder_offer_code, row.preorder_discount
            )
        )
        or row.preorder_offer_id == offer_id
    ]
    if not claim_ids:
        return redemptions
    keys = {uuid.uuid5(PREORDER_ORDER_NAMESPACE, str(claim_id)) for claim_id in claim_ids}
    queued = db.query(FoodOrder.idempotency_key).filter(FoodOrder.idempotency_key.in_(keys)).count()
    return redemptions + len(keys) - queued


def select_cart_offer(
    db: Session,
    restaurant_id: uuid.UUID,
    priced_variants: list,
    customer_id: uuid.UUID | None = None,
    code: str | None = None,
    *,
    lock: bool = False,
    strict: bool = True,
) -> CartOfferPricing:
    """Price a cart with an optional coupon; previews never consume a redemption."""
    normalized_code = (code or "").strip().upper()
    if not normalized_code:
        # Discounts only come from coupon codes; without one the cart is priced as-is.
        return CartOfferPricing()
    query = (
        db.query(FoodOrderOffer)
        .filter(
            FoodOrderOffer.restaurant_id == restaurant_id,
            FoodOrderOffer.application_mode == OfferApplicationMode.COUPON,
            func.upper(FoodOrderOffer.code) == normalized_code,
        )
        .order_by(FoodOrderOffer.id)
    )
    if lock:
        query = query.with_for_update()
    candidates = query.all()
    if not candidates:
        raise HTTPException(status_code=422, detail="Coupon code was not found.")
    pricing = CartOfferPricing()
    line_totals = {
        variant.id: Decimal(variant.price).quantize(CENT, rounding=ROUND_HALF_UP) * quantity
        for variant, quantity in priced_variants
    }
    now = datetime.now(timezone.utc)
    for offer in candidates:
        eligible_lines = {
            variant.id: line_totals[variant.id]
            for variant, _ in priced_variants
            if offer.applicability == OfferApplicability.RESTAURANT
            or (offer.applicability == OfferApplicability.ITEMS and str(variant.food_id) in offer.eligible_food_ids)
            or (
                offer.applicability == OfferApplicability.CATEGORIES
                and str(variant.food.category_id) in offer.eligible_category_ids
            )
        }
        base = sum(eligible_lines.values(), Decimal("0.00")).quantize(CENT, rounding=ROUND_HALF_UP)
        reason = None
        if not offer.is_active:
            reason = "Offer is inactive."
        elif offer.starts_at and utc_instant(offer.starts_at) > now:
            reason = "Offer is not active yet."
        elif offer.ends_at and utc_instant(offer.ends_at) < now:
            reason = "Offer has expired."
        elif offer.max_uses is not None and offer.uses >= offer.max_uses:
            reason = "Offer has been fully redeemed."
        elif offer.per_customer_limit is not None and customer_id is None:
            reason = "This offer requires a customer account and cannot be used for a walk-in guest."
        elif (
            offer.per_customer_limit is not None
            and customer_offer_uses(db, offer.id, customer_id) >= offer.per_customer_limit
        ):
            reason = "You have reached the redemption limit."
        elif base <= 0:
            reason = "This offer does not apply to the selected items."
        elif base < Decimal(offer.minimum_subtotal):
            reason = "Eligible items do not meet the minimum subtotal."
        discount = calculate_offer_discount(offer, base) if reason is None else Decimal("0.00")
        if reason:
            if strict:
                raise HTTPException(status_code=422, detail=reason)
            return CartOfferPricing(eligible_subtotal=base, reason=reason, checked_offer=offer)
        for variant_id, amount in allocate_discount(discount, eligible_lines).items():
            previous = pricing.line_offers.get(variant_id)
            if amount > 0 and (previous is None or amount > previous[1]):
                pricing.line_offers[variant_id] = (offer, amount)
    pricing.eligible_subtotal = sum((line_totals[key] for key in pricing.line_offers), Decimal("0.00"))
    return pricing


def cart_offer_preview(
    db: Session, restaurant_id: uuid.UUID, quantities: dict, variants: list, customer_id: uuid.UUID, code: str | None
) -> dict:
    """Price a cart with an optional coupon and return totals and per-item discounts without redeeming anything."""
    priced = [(variant, quantities[variant.id]) for variant in variants]
    pricing = select_cart_offer(db, restaurant_id, priced, customer_id, code, strict=False)
    subtotal = sum(
        (Decimal(variant.price).quantize(CENT, rounding=ROUND_HALF_UP) * quantity for variant, quantity in priced),
        Decimal("0.00"),
    )
    tax_percent = Decimal(settings.order_tax_percent).quantize(CENT, rounding=ROUND_HALF_UP)
    tax_amount = ((subtotal - pricing.discount_amount) * tax_percent / 100).quantize(CENT, rounding=ROUND_HALF_UP)
    return {
        "valid": bool(pricing.offers) and pricing.reason is None,
        "reason": pricing.reason,
        "offer": offer_data(pricing.offer) if pricing.offer else None,
        "applied_offers": pricing.applied_offers,
        "item_discounts": pricing.item_discounts,
        "eligible_subtotal": float(pricing.eligible_subtotal),
        "discount_amount": float(pricing.discount_amount),
        "subtotal": float(subtotal),
        "tax_percent": float(tax_percent),
        "tax_amount": float(tax_amount),
        "total": float(subtotal - pricing.discount_amount + tax_amount),
    }


class OrderLineInput(BaseModel):
    """One cart line: a menu variant and its quantity."""

    variant_id: uuid.UUID
    quantity: int = Field(ge=1, le=99)


class CheckoutInput(BaseModel):
    """Request body for a customer order placed during a seated reservation."""

    idempotency_key: uuid.UUID
    reservation_id: uuid.UUID | None = None
    restaurant_id: uuid.UUID | None = None
    items: list[OrderLineInput] = Field(min_length=1, max_length=50)
    offer_code: str | None = Field(default=None, max_length=40)
    expected_total: Decimal | None = Field(default=None, ge=0, max_digits=10, decimal_places=2)
    payment_method: str = Field(default=PaymentMethod.PAY_AT_DESK.value, pattern="^(PAY_AT_DESK|WALLET)$")
    customer_note: str | None = Field(default=None, max_length=500)


class OfferValidationInput(BaseModel):
    """Request body for checking a coupon against a reservation's order."""

    reservation_id: uuid.UUID
    items: list[OrderLineInput] = Field(min_length=1, max_length=50)
    offer_code: str | None = Field(default=None, min_length=3, max_length=40)


class OfferPreviewInput(BaseModel):
    """Request body for previewing a coupon against a restaurant cart."""

    restaurant_id: uuid.UUID
    items: list[OrderLineInput] = Field(min_length=1, max_length=50)
    offer_code: str | None = Field(default=None, min_length=3, max_length=40)


class SpotOrderPreviewInput(BaseModel):
    """Request body for previewing a walk-in (spot) order's totals."""

    items: list[OrderLineInput] = Field(min_length=1, max_length=50)
    offer_code: str | None = Field(default=None, max_length=40)


class SpotOrderInput(SpotOrderPreviewInput):
    """Request body for placing a walk-in (spot) order at the counter or a table."""

    idempotency_key: uuid.UUID
    expected_total: Decimal | None = Field(default=None, ge=0, max_digits=10, decimal_places=2)
    service_type: OrderServiceType = OrderServiceType.DINE_IN
    table_id: uuid.UUID | None = None
    guest_name: str = Field(min_length=1, max_length=120)
    customer_note: str | None = Field(default=None, max_length=500)

    @field_validator("guest_name")
    @classmethod
    def clean_guest_name(cls, value: str) -> str:
        value = " ".join(value.split())
        if not value:
            raise ValueError("Guest name is required.")
        return value

    @model_validator(mode="after")
    def validate_service_type(self):
        if self.service_type == OrderServiceType.DINE_IN and self.table_id is None:
            raise ValueError("A table is required for dine-in orders.")

        if self.service_type == OrderServiceType.TAKEAWAY and self.table_id is not None:
            raise ValueError("Takeaway orders cannot have a table.")

        return self


class StatusInput(BaseModel):
    """Request body for changing an order's status, with a reason for cancellations and rejections."""

    status: str = Field(pattern="^(ACCEPTED|PREPARING|READY|SERVED|COMPLETED|CANCELLED|REJECTED)$")
    reason: str | None = Field(default=None, max_length=500)
    desk_refund_confirmed: bool = False

    @field_validator("reason")
    @classmethod
    def clean_reason(cls, value: str | None) -> str | None:
        return value.strip() if value is not None else None

    @model_validator(mode="after")
    def require_reason_for_terminal_action(self):
        if self.status in {OrderStatus.CANCELLED, OrderStatus.REJECTED} and not self.reason:
            raise ValueError("A reason is required to cancel or reject an order.")
        return self


class CustomerOrderCancellation(BaseModel):
    """Request body for a customer cancelling their own order."""

    reason: str = Field(min_length=1, max_length=500)

    @field_validator("reason")
    @classmethod
    def clean_reason(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("A reason is required to cancel an order.")
        return cleaned


class OfferInput(BaseModel):
    """Request body for creating or updating a coupon; only coupon mode is accepted."""

    code: str | None = Field(default=None, min_length=3, max_length=40, pattern=r"^[A-Za-z0-9_-]+$")
    application_mode: OfferApplicationMode = OfferApplicationMode.COUPON
    discount_percent: Decimal = Field(gt=0, le=1000000)
    minimum_subtotal: Decimal = Field(default=Decimal("0.00"), ge=0)
    max_uses: int | None = Field(default=None, gt=0)
    starts_at: datetime
    ends_at: datetime
    timezone_name: str | None = Field(default=None, max_length=100)
    title: str = Field(default="Offer", min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=1000)
    discount_type: OfferDiscountType = OfferDiscountType.PERCENTAGE
    max_discount: Decimal | None = Field(default=None, gt=0)
    per_customer_limit: int | None = Field(default=None, gt=0)
    applicability: OfferApplicability = OfferApplicability.RESTAURANT
    eligible_food_ids: list[uuid.UUID] = Field(default_factory=list, max_length=100)
    eligible_category_ids: list[uuid.UUID] = Field(default_factory=list, max_length=100)

    @field_validator("title", mode="before")
    @classmethod
    def clean_title(cls, value: str) -> str:
        return " ".join(value.split()) if isinstance(value, str) else value

    @model_validator(mode="after")
    def validate_rules(self):
        if self.application_mode != OfferApplicationMode.COUPON:
            raise ValueError("Automatic offers are no longer supported. Create a coupon instead.")
        if not self.code:
            raise ValueError("Enter a code for this coupon.")
        try:
            local_timezone = ZoneInfo(self.timezone_name) if self.timezone_name else timezone.utc
        except ZoneInfoNotFoundError as exc:
            raise ValueError("Provide a valid timezone for offer dates.") from exc
        today = datetime.now(local_timezone).date()
        start_date = self.starts_at.astimezone(local_timezone).date() if self.starts_at else None
        end_date = self.ends_at.astimezone(local_timezone).date() if self.ends_at else None
        if start_date and start_date < today:
            raise ValueError("Offer start date cannot be in the past.")
        if end_date and end_date < today:
            raise ValueError("Offer end date cannot be in the past.")
        if start_date and end_date and end_date < start_date:
            raise ValueError("Offer end date must be the same as or later than its start date.")
        if start_date:
            self.starts_at = datetime.combine(start_date, datetime.min.time(), tzinfo=local_timezone).astimezone(
                timezone.utc
            )
        if end_date:
            self.ends_at = datetime.combine(end_date, datetime.max.time(), tzinfo=local_timezone).astimezone(
                timezone.utc
            )
        if self.applicability == OfferApplicability.ITEMS and self.eligible_category_ids:
            raise ValueError("Item offers cannot include category selections.")
        if self.applicability == OfferApplicability.CATEGORIES and self.eligible_food_ids:
            raise ValueError("Category offers cannot include item selections.")
        if len(set(self.eligible_food_ids)) != len(self.eligible_food_ids) or len(
            set(self.eligible_category_ids)
        ) != len(self.eligible_category_ids):
            raise ValueError("Eligible selections must not contain duplicates.")
        if self.applicability == OfferApplicability.ITEMS and not self.eligible_food_ids:
            raise ValueError("Select at least one eligible item.")
        if self.applicability == OfferApplicability.CATEGORIES and not self.eligible_category_ids:
            raise ValueError("Select at least one eligible category.")
        if self.applicability == OfferApplicability.RESTAURANT and (
            self.eligible_food_ids or self.eligible_category_ids
        ):
            raise ValueError("Restaurant-wide offers cannot have item or category selections.")
        if self.discount_type == OfferDiscountType.PERCENTAGE and self.discount_percent > 100:
            raise ValueError("Percentage discounts cannot exceed 100%.")
        return self

    @field_validator("starts_at", "ends_at")
    @classmethod
    def require_timezone(cls, value: datetime | None) -> datetime | None:
        if value is not None and value.utcoffset() is None:
            raise ValueError("Offer timestamps must include a timezone; submit UTC timestamps.")
        return value


def staff_restaurant(staff: User, db: Session) -> Restaurant:
    """Return the restaurant a manager or chef works for, or raise 404."""
    owner_id = staff.manager_id or staff.id
    restaurant = db.query(Restaurant).filter(Restaurant.manager_id == owner_id).first()
    if restaurant is None:
        raise HTTPException(status_code=404, detail="No restaurant is linked to this account.")
    return restaurant


def can_customer_cancel_order(order: FoodOrder) -> bool:
    """Return whether the customer may still cancel this order."""
    return order.status == OrderStatus.PLACED or (
        order.status == OrderStatus.ACCEPTED
        and order.reservation_id is not None
        and order.idempotency_key != uuid.uuid5(PREORDER_ORDER_NAMESPACE, str(order.reservation_id))
        and (order.payment_method != PaymentMethod.PAY_AT_DESK or order.payment_status != PaymentStatus.PAID)
    )


def order_number(order: FoodOrder) -> str:
    """Customer-facing order number (independent of any booking reference)."""
    return f"ORD-{order.id.hex[:8].upper()}"


def serialize(order: FoodOrder, db: Session) -> dict:
    """Serialise an order with its restaurant, items, pricing and booking reference for API responses."""
    restaurant = db.query(Restaurant).filter(Restaurant.id == order.restaurant_id).first()
    customer = db.query(User).filter(User.id == order.customer_id).first() if order.customer_id else None
    reservation = (
        db.query(Reservation).filter(Reservation.id == order.reservation_id).first() if order.reservation_id else None
    )
    assigned_tables = []
    if reservation:
        assigned_tables = (
            db.query(DiningTable)
            .join(ReservationTable, ReservationTable.table_id == DiningTable.id)
            .filter(ReservationTable.reservation_id == reservation.id)
            .order_by(DiningTable.table_number)
            .all()
        )
    elif order.table_id:
        table = db.query(DiningTable).filter(DiningTable.id == order.table_id).first()
        assigned_tables = [table] if table else []
    is_preorder = (
        order.idempotency_key == uuid.uuid5(PREORDER_ORDER_NAMESPACE, str(order.reservation_id))
        if order.reservation_id
        else False
    )
    booking = session_for_reservation(db, order.reservation_id) if order.reservation_id else None
    return {
        "id": str(order.id),
        "order_number": order_number(order),
        "reservation_id": str(order.reservation_id) if order.reservation_id else None,
        # DineBook Booking Reference of the reservation journey; None for walk-in/spot orders
        # and for reservations made before DBRs existed.
        "booking_reference": booking.public_reference if booking else None,
        "is_preorder": is_preorder,
        "can_customer_cancel": can_customer_cancel_order(order),
        "order_source": (
            OrderSource.PREORDER.value
            if is_preorder
            else OrderSource.RESERVATION.value
            if order.reservation_id
            else OrderSource.SPOT.value
            if order.table_id
            else OrderSource.WALK_IN.value
        ),
        "service_type": order.service_type,
        "reservation": (
            {
                "id": str(reservation.id),
                "status": reservation.status,
                "reservation_date": reservation.reservation_date.isoformat(),
                "start_time": reservation.start_time.strftime("%H:%M"),
                "number_of_guests": reservation.number_of_guests,
                "special_request": reservation.special_request,
                "tables": [
                    {
                        "id": str(table.id),
                        "table_number": table.table_number,
                        "floor_name": table.floor.floor_name if table.floor else None,
                    }
                    for table in assigned_tables
                ],
            }
            if reservation
            else None
        ),
        "tables": [
            {
                "id": str(table.id),
                "table_number": table.table_number,
                "floor_name": table.floor.floor_name if table.floor else None,
            }
            for table in assigned_tables
        ],
        "restaurant_id": str(order.restaurant_id),
        "table_id": str(order.table_id) if order.table_id else None,
        "restaurant_name": restaurant.name if restaurant else "Restaurant",
        "restaurant_location": ", ".join(part for part in (restaurant.city, restaurant.state) if part)
        if restaurant
        else None,
        "restaurant_address": restaurant.address if restaurant else None,
        "restaurant_email": restaurant.email if restaurant else None,
        "restaurant_phone": restaurant.phone if restaurant else None,
        "customer_id": str(order.customer_id) if order.customer_id else None,
        "customer_name": customer.name if customer else (order.guest_name or "Customer"),
        "customer_email": customer.email if customer else None,
        "items": order.items,
        "subtotal": float(order.subtotal),
        "discount_amount": float(order.discount_amount),
        "offer_code": order.offer_code,
        "applied_offers": applied_offer_totals(order.items, order.offer_id, order.offer_code, order.discount_amount),
        "tax_percent": float(order.tax_percent or 0),
        "tax_amount": float(order.tax_amount or 0),
        "total": float(order.total),
        "status": order.status,
        "payment_method": order.payment_method,
        "payment_status": order.payment_status,
        "customer_note": order.customer_note,
        "created_at": order.created_at.isoformat(),
        "accepted_at": order.accepted_at.isoformat() if order.accepted_at else None,
        "preparation_started_at": order.preparation_started_at.isoformat() if order.preparation_started_at else None,
        "ready_at": order.ready_at.isoformat() if order.ready_at else None,
        "completed_at": order.completed_at.isoformat() if order.completed_at else None,
        "status_reason": order.status_reason,
        "updated_at": order.updated_at.isoformat(),
    }


def create_reserved_order(
    reservation_id: uuid.UUID, payload: CheckoutInput, customer: User, db: Session, actor: User | None = None
) -> dict:
    """Create a food order for a seated reservation, applying an optional coupon and taking payment."""
    try:
        reservation = (
            db.query(Reservation)
            .filter(Reservation.id == reservation_id, Reservation.user_id == customer.id)
            .with_for_update()
            .first()
        )
        if reservation is None:
            raise HTTPException(status_code=404, detail="Reservation not found.")
        if reservation.status != ReservationStatus.SEATED:
            raise HTTPException(status_code=409, detail="Orders can only be created while the reservation is seated.")
        if payload.restaurant_id and payload.restaurant_id != reservation.restaurant_id:
            raise HTTPException(status_code=400, detail="The order restaurant must match the reservation restaurant.")

        previous = (
            db.query(FoodOrder)
            .filter(FoodOrder.customer_id == customer.id, FoodOrder.idempotency_key == payload.idempotency_key)
            .with_for_update()
            .first()
        )
        if previous is not None:
            if previous.reservation_id != reservation.id:
                raise HTTPException(
                    status_code=409, detail="This checkout key was already used for another reservation."
                )
            if previous.status == OrderStatus.PLACED:
                send_placed_order_to_kitchen(db, previous, actor or customer)
                db.commit()
            return serialize(previous, db)

        restaurant = (
            db.query(Restaurant)
            .filter(Restaurant.id == reservation.restaurant_id, Restaurant.status == RestaurantStatus.APPROVED)
            .first()
        )
        if restaurant is None:
            raise HTTPException(status_code=404, detail="Restaurant is not available for orders.")
        quantities: dict[uuid.UUID, int] = {}
        for line in payload.items:
            quantities[line.variant_id] = quantities.get(line.variant_id, 0) + line.quantity
        if len(quantities) != len(payload.items):
            raise HTTPException(status_code=422, detail="Each menu option can only appear once in your cart.")
        variants = (
            db.query(FoodVariant)
            .join(Food, FoodVariant.food_id == Food.id)
            .join(Category, Food.category_id == Category.id)
            .filter(
                FoodVariant.id.in_(quantities),
                Food.restaurant_id == reservation.restaurant_id,
                Food.is_available.is_(True),
                Food.deleted_at.is_(None),
                FoodVariant.is_available.is_(True),
                FoodVariant.deleted_at.is_(None),
                Category.is_active.is_(True),
                Category.deleted_at.is_(None),
            )
            .with_for_update()
            .all()
        )
        by_id = {variant.id: variant for variant in variants}
        if set(by_id) != set(quantities):
            raise HTTPException(status_code=409, detail="One or more menu items are unavailable at this restaurant.")

        snapshots = []
        subtotal = Decimal("0.00")
        for variant_id, quantity in quantities.items():
            variant = by_id[variant_id]
            price = Decimal(variant.price).quantize(CENT, rounding=ROUND_HALF_UP)
            line_total = (price * quantity).quantize(CENT, rounding=ROUND_HALF_UP)
            subtotal += line_total
            snapshots.append(
                {
                    "variant_id": str(variant.id),
                    "food_name": variant.food.name,
                    "description": variant.food.description,
                    "image_url": variant.food.image.image_url if variant.food.image else None,
                    "variant_name": variant.name,
                    "quantity": quantity,
                    "unit_price": float(price),
                    "line_total": float(line_total),
                }
            )
        subtotal = subtotal.quantize(CENT, rounding=ROUND_HALF_UP)
        pricing = select_cart_offer(
            db,
            reservation.restaurant_id,
            [(variant, quantities[variant.id]) for variant in variants],
            customer.id,
            payload.offer_code,
            lock=True,
        )
        discount = pricing.discount_amount
        snapshots = pricing.apply(snapshots)
        for offer in pricing.offers:
            offer.uses += 1
        taxable_total = max(Decimal("0.00"), subtotal - discount).quantize(CENT, rounding=ROUND_HALF_UP)
        tax_percent = Decimal(settings.order_tax_percent).quantize(CENT, rounding=ROUND_HALF_UP)
        tax_amount = (taxable_total * tax_percent / Decimal("100")).quantize(CENT, rounding=ROUND_HALF_UP)
        total = (taxable_total + tax_amount).quantize(CENT, rounding=ROUND_HALF_UP)
        if payload.expected_total is not None and total != payload.expected_total:
            raise HTTPException(
                status_code=409,
                detail="The menu price or available discount changed. Refresh checkout before placing the order.",
            )
        payment_status = PaymentStatus.PENDING
        if payload.payment_method == PaymentMethod.WALLET:
            account = db.query(WalletAccount).filter(WalletAccount.user_id == customer.id).with_for_update().first()
            if account is None or Decimal(account.balance) < total:
                raise HTTPException(status_code=409, detail="Your wallet balance is too low for this order.")
            account.balance = Decimal(account.balance) - total
            payment_status = PaymentStatus.PAID
        order = FoodOrder(
            customer_id=customer.id,
            reservation_id=reservation.id,
            restaurant_id=reservation.restaurant_id,
            idempotency_key=payload.idempotency_key,
            offer_id=pricing.offer_id,
            offer_code=pricing.offer_code,
            items=snapshots,
            subtotal=subtotal,
            discount_amount=discount,
            tax_percent=tax_percent,
            tax_amount=tax_amount,
            total=total,
            status=OrderStatus.ACCEPTED,
            accepted_at=datetime.now(timezone.utc),
            payment_method=payload.payment_method,
            payment_status=payment_status,
            paid_at=datetime.now(timezone.utc) if payment_status == PaymentStatus.PAID else None,
            customer_note=payload.customer_note,
        )
        db.add(order)
        db.flush()
        for entry in pricing.applied_offers:
            db.add(
                OfferRedemption(
                    offer_id=uuid.UUID(entry["id"]),
                    order_id=order.id,
                    customer_id=customer.id,
                    discount_amount=Decimal(str(entry["discount_amount"])),
                    status=OfferRedemptionStatus.APPLIED,
                )
            )
        record_order_event(db, order, actor=actor or customer)
        if payload.payment_method == PaymentMethod.WALLET:
            wallet_transaction = WalletTransaction(
                user_id=customer.id,
                amount=-total,
                transaction_type=WalletTransactionType.DEBIT,
                description=f"Food order at {restaurant.name}",
                reference=f"food-order:{order.id}",
            )
            db.add(wallet_transaction)
            notify_wallet_transaction(db, wallet_transaction)
            record_restaurant_payment(
                db,
                restaurant.id,
                total,
                f"Food order · {order_code(order)} · DineBook wallet",
                f"customer-payment:order:{order.id}",
            )
        db.commit()
        db.refresh(order)
        return serialize(order, db)
    except HTTPException:
        db.rollback()
        raise
    except IntegrityError:
        db.rollback()
        previous = (
            db.query(FoodOrder)
            .filter(FoodOrder.customer_id == customer.id, FoodOrder.idempotency_key == payload.idempotency_key)
            .first()
        )
        if previous is not None and previous.reservation_id == reservation_id:
            return serialize(previous, db)
        raise HTTPException(status_code=409, detail="Unable to place the order safely. Please retry checkout.")
    except Exception:
        db.rollback()
        raise


@customer_router.post("")
def checkout(payload: CheckoutInput, customer: User = Depends(current_customer), db: Session = Depends(get_db)) -> dict:
    """Place a customer order for a seated reservation."""
    if payload.reservation_id is None:
        raise HTTPException(status_code=422, detail="A seated reservation is required to place an order.")
    return create_reserved_order(payload.reservation_id, payload, customer, db)


@customer_reservation_orders_router.post("/{reservation_id}/orders")
def create_reservation_order(
    reservation_id: uuid.UUID,
    payload: CheckoutInput,
    customer: User = Depends(current_customer),
    db: Session = Depends(get_db),
) -> dict:
    """Place a customer order for one of their reservations."""
    return create_reserved_order(reservation_id, payload, customer, db)


def reservation_orders_for_customer(reservation_id: uuid.UUID, customer: User, db: Session) -> list[dict]:
    """Return the customer's orders for one of their reservations."""
    reservation = (
        db.query(Reservation).filter(Reservation.id == reservation_id, Reservation.user_id == customer.id).first()
    )
    if reservation is None:
        raise HTTPException(status_code=404, detail="Reservation not found.")
    rows = (
        db.query(FoodOrder)
        .filter(FoodOrder.reservation_id == reservation.id)
        .order_by(FoodOrder.created_at.asc())
        .all()
    )
    return [serialize(row, db) for row in rows]


@customer_reservation_orders_router.get("/{reservation_id}/orders")
def customer_reservation_orders(
    reservation_id: uuid.UUID, customer: User = Depends(current_customer), db: Session = Depends(get_db)
) -> list[dict]:
    """List the customer's orders for a reservation."""
    return reservation_orders_for_customer(reservation_id, customer, db)


@manager_reservation_orders_router.get("/{reservation_id}/orders")
def manager_reservation_orders(
    reservation_id: uuid.UUID, manager: User = Depends(current_manager), db: Session = Depends(get_db)
) -> list[dict]:
    """List the orders for a reservation at the manager's restaurant."""
    restaurant = staff_restaurant(manager, db)
    reservation = (
        db.query(Reservation)
        .filter(Reservation.id == reservation_id, Reservation.restaurant_id == restaurant.id)
        .first()
    )
    if reservation is None:
        raise HTTPException(status_code=404, detail="Reservation not found for this restaurant.")
    rows = (
        db.query(FoodOrder)
        .filter(FoodOrder.reservation_id == reservation.id)
        .order_by(FoodOrder.created_at.asc())
        .all()
    )
    return [serialize(row, db) for row in rows]


@manager_reservation_orders_router.post("/{reservation_id}/orders")
def manager_create_reservation_order(
    reservation_id: uuid.UUID,
    payload: CheckoutInput,
    manager: User = Depends(current_manager),
    db: Session = Depends(get_db),
) -> dict:
    """Place an order on behalf of a guest for a reservation at the manager's restaurant."""
    restaurant = staff_restaurant(manager, db)
    reservation = (
        db.query(Reservation)
        .filter(
            Reservation.id == reservation_id,
            Reservation.restaurant_id == restaurant.id,
        )
        .first()
    )
    if reservation is None:
        raise HTTPException(status_code=404, detail="Reservation not found for this restaurant.")
    if reservation.status != ReservationStatus.SEATED:
        raise HTTPException(status_code=409, detail="Desk orders can only be added while the reservation is seated.")
    customer = db.query(User).filter(User.id == reservation.user_id).first()
    if customer is None:
        raise HTTPException(status_code=409, detail="The reservation customer is unavailable.")

    requested_items = {str(line.variant_id): line.quantity for line in payload.items}
    if len(requested_items) != len(payload.items):
        raise HTTPException(status_code=422, detail="Each menu option can only appear once in an order.")
    # Desk orders are paid at the restaurant. Ignore a client-supplied wallet method
    # so this manager action can never debit the customer's wallet.
    desk_payload = payload.model_copy(
        update={
            "reservation_id": reservation.id,
            "restaurant_id": restaurant.id,
            "payment_method": PaymentMethod.PAY_AT_DESK,
        }
    )
    return create_reserved_order(reservation.id, desk_payload, customer, db, actor=manager)


def queue_reservation_preorder(db: Session, reservation: Reservation, manager: User) -> FoodOrder:
    """Queue the saved preorder in the transaction that locks its reservation."""
    if reservation.status != ReservationStatus.SEATED:
        raise HTTPException(
            status_code=409, detail="A preorder can be sent to the kitchen only while the reservation is seated."
        )
    if reservation.fulfillment_type != ReservationFulfillmentType.PREORDER or not reservation.preorder_items:
        raise HTTPException(status_code=409, detail="This reservation does not have a preorder.")

    customer = db.query(User).filter(User.id == reservation.user_id).first()
    if customer is None:
        raise HTTPException(status_code=409, detail="The reservation customer is unavailable.")
    idempotency_key = uuid.uuid5(PREORDER_ORDER_NAMESPACE, str(reservation.id))
    existing = (
        db.query(FoodOrder)
        .filter(
            FoodOrder.customer_id == customer.id,
            FoodOrder.idempotency_key == idempotency_key,
        )
        .with_for_update()
        .first()
    )
    if existing is not None:
        if existing.reservation_id != reservation.id:
            raise HTTPException(
                status_code=409, detail="The preorder order key is already associated with another reservation."
            )
        if existing.status == OrderStatus.PLACED:
            send_placed_order_to_kitchen(db, existing, manager)
        return existing

    # The reservation snapshot is authoritative: it was priced and, when
    # selected, paid during reservation checkout. Do not reprice or charge it.
    snapshots = []
    subtotal = Decimal("0.00")
    for entry in reservation.preorder_items:
        try:
            quantity = int(entry["quantity"])
            unit_price = Decimal(str(entry["unit_price"])).quantize(CENT, rounding=ROUND_HALF_UP)
            line_total = Decimal(str(entry["line_total"])).quantize(CENT, rounding=ROUND_HALF_UP)
            variant_id = uuid.UUID(str(entry["variant_id"]))
            food_name = str(entry["food_name"])
            variant_name = str(entry["variant_name"])
        except (KeyError, TypeError, ValueError, ArithmeticError):
            raise HTTPException(
                status_code=409, detail="The saved preorder details are invalid and cannot be sent to the kitchen."
            )
        expected_total = (unit_price * quantity).quantize(CENT, rounding=ROUND_HALF_UP)
        if quantity < 1 or quantity > 99 or line_total != expected_total:
            raise HTTPException(status_code=409, detail="The saved preorder totals are inconsistent.")
        subtotal += line_total
        snapshots.append(
            {
                "variant_id": str(variant_id),
                "food_name": food_name,
                "description": entry.get("description"),
                "image_url": entry.get("image_url"),
                "variant_name": variant_name,
                "quantity": quantity,
                "unit_price": float(unit_price),
                "line_total": float(line_total),
                **{
                    key: entry[key]
                    for key in ("discount_amount", "discounted_line_total", "applied_offer")
                    if key in entry
                },
            }
        )
    subtotal = subtotal.quantize(CENT, rounding=ROUND_HALF_UP)
    preorder_discount = Decimal(reservation.preorder_discount or 0).quantize(CENT, rounding=ROUND_HALF_UP)
    preorder_tax = Decimal(reservation.preorder_tax_amount or 0).quantize(CENT, rounding=ROUND_HALF_UP)
    if subtotal != (
        Decimal(reservation.preorder_total).quantize(CENT, rounding=ROUND_HALF_UP) - preorder_tax + preorder_discount
    ):
        raise HTTPException(status_code=409, detail="The saved preorder total is inconsistent.")

    payment_method = reservation.preorder_payment_method
    payment_status = reservation.preorder_payment_status
    if payment_status is None:  # legacy reservation records
        legacy_paid = (
            reservation.payment_method == PaymentMethod.WALLET and reservation.payment_status == PaymentStatus.PAID
        )
        payment_method = PaymentMethod.WALLET if legacy_paid else PaymentMethod.PAY_AT_DESK
        payment_status = PaymentStatus.PAID if legacy_paid else PaymentStatus.PENDING
    if payment_status == PaymentStatus.REFUNDED:
        raise HTTPException(status_code=409, detail="The preorder was refunded and cannot be sent to the kitchen.")
    if payment_status != PaymentStatus.PAID:
        payment_method = PaymentMethod.PAY_AT_DESK

    preorder_offer = (
        db.query(FoodOrderOffer).filter(FoodOrderOffer.id == reservation.preorder_offer_id).first()
        if reservation.preorder_offer_id
        else None
    )
    order = FoodOrder(
        customer_id=customer.id,
        reservation_id=reservation.id,
        restaurant_id=reservation.restaurant_id,
        idempotency_key=idempotency_key,
        items=snapshots,
        subtotal=subtotal,
        offer_id=preorder_offer.id if preorder_offer else None,
        offer_code=reservation.preorder_offer_code,
        discount_amount=preorder_discount,
        tax_percent=Decimal(reservation.preorder_tax_percent or 0),
        tax_amount=preorder_tax,
        total=Decimal(reservation.preorder_total).quantize(CENT, rounding=ROUND_HALF_UP),
        status=OrderStatus.ACCEPTED,
        accepted_at=datetime.now(timezone.utc),
        payment_method=payment_method or PaymentMethod.PAY_AT_DESK,
        payment_status=payment_status,
        paid_at=datetime.now(timezone.utc) if payment_status == PaymentStatus.PAID else None,
        customer_note=(
            reservation.special_request.strip()[:500]
            if reservation.special_request and reservation.special_request.strip()
            else "Reservation preorder"
        ),
    )
    db.add(order)
    db.flush()
    for entry in applied_offer_totals(
        snapshots, reservation.preorder_offer_id, reservation.preorder_offer_code, preorder_discount
    ):
        db.add(
            OfferRedemption(
                offer_id=uuid.UUID(entry["id"]),
                order_id=order.id,
                customer_id=customer.id,
                discount_amount=Decimal(str(entry["discount_amount"])),
                status=OfferRedemptionStatus.APPLIED,
            )
        )
    record_order_event(db, order, actor=manager)
    return order


@manager_reservation_orders_router.post("/{reservation_id}/preorder-order")
def manager_queue_reservation_preorder(
    reservation_id: uuid.UUID, manager: User = Depends(current_manager), db: Session = Depends(get_db)
) -> dict:
    """Send a reservation's pre-order to the kitchen as a food order."""
    restaurant = staff_restaurant(manager, db)
    try:
        reservation = (
            db.query(Reservation)
            .filter(
                Reservation.id == reservation_id,
                Reservation.restaurant_id == restaurant.id,
            )
            .with_for_update()
            .first()
        )
        if reservation is None:
            raise HTTPException(status_code=404, detail="Reservation not found for this restaurant.")
        order = queue_reservation_preorder(db, reservation, manager)
        db.commit()
        db.refresh(order)
        return serialize(order, db)
    except HTTPException:
        db.rollback()
        raise
    except IntegrityError:
        db.rollback()
        existing = (
            db.query(FoodOrder)
            .filter(
                FoodOrder.idempotency_key == uuid.uuid5(PREORDER_ORDER_NAMESPACE, str(reservation_id)),
            )
            .first()
        )
        if existing is not None and existing.reservation_id == reservation_id:
            return serialize(existing, db)
        raise HTTPException(status_code=409, detail="Unable to queue this preorder safely. Please retry.")
    except Exception:
        db.rollback()
        raise


@chef_reservation_orders_router.get("/{reservation_id}/orders")
def chef_reservation_orders(
    reservation_id: uuid.UUID, chef: User = Depends(current_chef), db: Session = Depends(get_db)
) -> list[dict]:
    """List the orders for a reservation at the chef's restaurant."""
    restaurant = staff_restaurant(chef, db)
    reservation = (
        db.query(Reservation)
        .filter(Reservation.id == reservation_id, Reservation.restaurant_id == restaurant.id)
        .first()
    )
    if reservation is None:
        raise HTTPException(status_code=404, detail="Reservation not found for this restaurant.")
    rows = (
        db.query(FoodOrder)
        .filter(FoodOrder.reservation_id == reservation.id)
        .order_by(FoodOrder.created_at.asc())
        .all()
    )
    return [serialize(row, db) for row in rows]


class OrderListParams(BaseModel):
    """Query parameters for paginated order lists."""

    page: int | None = Field(default=None, ge=1)
    page_size: int = Field(default=10, ge=1, le=100)
    search: str = ""
    status: str = "ALL"
    date_from: date | None = None
    date_to: date | None = None
    selected_date: date | None = None
    calendar_from: date | None = None
    calendar_to: date | None = None
    sort: str = Field(default="newest", pattern="^(newest|oldest|amount-low|amount-high)$")


def paginated_orders(query, params: OrderListParams, db: Session) -> dict:
    # Scope is established by the caller before either aggregates or rows are read.
    """Apply filters, sorting and pagination to an order query and serialise the page."""
    visit_date = func.coalesce(Reservation.reservation_date, func.date(FoodOrder.created_at))
    query = query.outerjoin(Reservation, Reservation.id == FoodOrder.reservation_id)
    calendar_query = query
    if params.calendar_from:
        calendar_query = calendar_query.filter(visit_date >= params.calendar_from)
    if params.calendar_to:
        calendar_query = calendar_query.filter(visit_date <= params.calendar_to)
    calendar_counts: dict[str, int] = {}
    calendar_statuses: dict[str, list[str]] = {}
    for day, status, count in (
        calendar_query.with_entities(visit_date, FoodOrder.status, func.count(FoodOrder.id))
        .group_by(visit_date, FoodOrder.status)
        .all()
    ):
        key = str(day)
        calendar_counts[key] = calendar_counts.get(key, 0) + count
        calendar_statuses.setdefault(key, []).append(status)
    booking_reference = normalize_reference(params.search)
    if params.search.strip():
        needle = f"%{params.search.strip()}%"
        table_match = (
            db.query(ReservationTable.reservation_id)
            .join(DiningTable, DiningTable.id == ReservationTable.table_id)
            .filter(DiningTable.table_number.ilike(needle))
        )
        query = (
            query.outerjoin(Restaurant, Restaurant.id == FoodOrder.restaurant_id)
            .outerjoin(User, User.id == FoodOrder.customer_id)
            .filter(
                or_(
                    # A DBR matches the journey's orders; a 12-letter word still searches as text.
                    FoodOrder.reservation_id.in_(
                        db.query(BookingSession.reservation_id).filter(
                            BookingSession.public_reference == booking_reference
                        )
                    )
                    if booking_reference
                    else false(),
                    cast(FoodOrder.id, String).ilike(needle),
                    Restaurant.name.ilike(needle),
                    User.name.ilike(needle),
                    User.email.ilike(needle),
                    FoodOrder.guest_name.ilike(needle),
                    cast(FoodOrder.items, String).ilike(needle),
                    FoodOrder.reservation_id.in_(table_match),
                    FoodOrder.table_id.in_(db.query(DiningTable.id).filter(DiningTable.table_number.ilike(needle))),
                )
            )
        )
    if params.status == OfferStatus.ACTIVE:
        query = query.filter(
            FoodOrder.status.in_([OrderStatus.PLACED, OrderStatus.ACCEPTED, OrderStatus.PREPARING, OrderStatus.READY])
        )
    elif params.status != "ALL":
        query = query.filter(FoodOrder.status == params.status)
    if params.selected_date:
        query = query.filter(visit_date == params.selected_date)
    if params.date_from:
        query = query.filter(func.date(FoodOrder.created_at) >= params.date_from)
    if params.date_to:
        query = query.filter(func.date(FoodOrder.created_at) <= params.date_to)
    total, guests = query.with_entities(
        func.count(FoodOrder.id), func.coalesce(func.sum(Reservation.number_of_guests), 0)
    ).one()
    ordering = {
        "newest": FoodOrder.created_at.desc(),
        "oldest": FoodOrder.created_at.asc(),
        "amount-low": FoodOrder.total.asc(),
        "amount-high": FoodOrder.total.desc(),
    }[params.sort]
    page = params.page if params.page is not None else 1
    rows = query.order_by(ordering, FoodOrder.id).offset((page - 1) * params.page_size).limit(params.page_size).all()
    return {
        "items": [serialize(row, db) for row in rows],
        "total": total,
        "guests": guests,
        "page": params.page,
        "page_size": params.page_size,
        "calendar_counts": calendar_counts,
        "calendar_statuses": calendar_statuses,
    }


@customer_router.get("")
def customer_orders(
    customer: User = Depends(current_customer), db: Session = Depends(get_db), params: OrderListParams = Depends()
):
    """List the signed-in customer's orders."""
    query = db.query(FoodOrder).filter(FoodOrder.customer_id == customer.id)
    if isinstance(params, OrderListParams) and params.page is not None:
        return paginated_orders(query, params, db)
    return [serialize(row, db) for row in query.order_by(FoodOrder.created_at.desc()).all()]


@customer_router.post("/{order_id}/cancel")
def cancel_customer_order(
    order_id: uuid.UUID,
    payload: CustomerOrderCancellation,
    customer: User = Depends(current_customer),
    db: Session = Depends(get_db),
) -> dict:
    """Cancel a customer's own order while it is still cancellable and refund any prepayment."""
    row = (
        db.query(FoodOrder)
        .filter(FoodOrder.id == order_id, FoodOrder.customer_id == customer.id)
        .with_for_update()
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Order not found.")
    if not can_customer_cancel_order(row):
        raise HTTPException(status_code=409, detail="This order can no longer be cancelled by the customer.")
    if row.payment_status == PaymentStatus.PAID:
        account = db.query(WalletAccount).filter(WalletAccount.user_id == customer.id).with_for_update().first()
        if account is None:
            raise HTTPException(status_code=409, detail="Wallet refund could not be completed. Contact support.")
        account.balance = Decimal(account.balance) + Decimal(row.total)
        wallet_transaction = WalletTransaction(
            user_id=customer.id,
            amount=Decimal(row.total),
            transaction_type=WalletTransactionType.REFUND,
            description="Wallet refund for cancelled food order",
            reference=f"food-order:{row.id}",
        )
        db.add(wallet_transaction)
        notify_wallet_transaction(db, wallet_transaction)
        if row.payment_method in {PaymentMethod.WALLET, PaymentMethod.RAZORPAY}:
            reverse_restaurant_payment(
                db,
                row.restaurant_id,
                Decimal(row.total),
                f"Customer wallet refund · {order_code(row)}",
                f"customer-refund:order:{row.id}",
            )
        row.payment_status = PaymentStatus.REFUNDED
    previous_status = row.status
    reverse_offer_redemption(db, row)
    row.status = OrderStatus.CANCELLED
    row.status_reason = payload.reason
    record_order_event(db, row, previous_status, customer, payload.reason)
    db.commit()
    return serialize(row, db)


def list_for_staff(staff: User, db: Session) -> list[dict]:
    """Return every order for the staff member's restaurant."""
    restaurant = staff_restaurant(staff, db)
    rows = (
        db.query(FoodOrder).filter(FoodOrder.restaurant_id == restaurant.id).order_by(FoodOrder.created_at.desc()).all()
    )
    return [serialize(row, db) for row in rows]


def release_order_table(db: Session, order: FoodOrder) -> None:
    """Free the dining table held by a finished walk-in order."""
    table = (
        db.query(DiningTable)
        .filter(
            DiningTable.id == order.table_id,
            DiningTable.restaurant_id == order.restaurant_id,
        )
        .with_for_update()
        .first()
    )
    if table is not None and table.status == "occupied":
        table.status = "available"


def update_status(
    order_id: uuid.UUID,
    next_status: str,
    allowed: dict,
    staff: User,
    db: Session,
    reason: str | None = None,
    *,
    desk_refund_confirmed: bool = False,
) -> dict:
    """Move an order to ``next_status`` if the transition is allowed for the caller's role."""
    restaurant = staff_restaurant(staff, db)
    row = (
        db.query(FoodOrder)
        .filter(FoodOrder.id == order_id, FoodOrder.restaurant_id == restaurant.id)
        .with_for_update()
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Order not found for this restaurant.")
    if next_status not in allowed.get(row.status, set()):
        raise HTTPException(status_code=409, detail=f"Order cannot move from {row.status} to {next_status}.")
    previous_status = row.status
    cancelling = next_status in {OrderStatus.CANCELLED, OrderStatus.REJECTED}
    refund_at_desk = (
        cancelling
        and row.payment_status == PaymentStatus.PAID
        and row.payment_method == PaymentMethod.PAY_AT_DESK
        and row.customer_id is None
    )
    if refund_at_desk and not desk_refund_confirmed:
        raise HTTPException(status_code=409, detail="Confirm the guest was refunded at the desk.")
    if cancelling:
        if row.table_id is not None and row.reservation_id is None:
            # Spot checkout locks the table before checking the offer.
            release_order_table(db, row)
        reverse_offer_redemption(db, row)
    if refund_at_desk:
        reverse_restaurant_payment(
            db,
            row.restaurant_id,
            Decimal(row.total),
            f"Desk refund · {order_code(row)}",
            f"customer-refund:order:{row.id}",
            debit_gross=False,
        )
        row.payment_status = PaymentStatus.REFUNDED
    elif cancelling and row.payment_status == PaymentStatus.PAID:
        is_preorder = row.reservation_id is not None and row.idempotency_key == uuid.uuid5(
            PREORDER_ORDER_NAMESPACE, str(row.reservation_id)
        )
        if is_preorder:
            reservation = db.query(Reservation).filter(Reservation.id == row.reservation_id).with_for_update().first()
            if row.payment_method in {PaymentMethod.WALLET, PaymentMethod.RAZORPAY}:
                account = (
                    db.query(WalletAccount).filter(WalletAccount.user_id == row.customer_id).with_for_update().first()
                )
                if account is None:
                    raise HTTPException(
                        status_code=409, detail="Wallet refund could not be completed. Contact support."
                    )
                account.balance = Decimal(account.balance) + Decimal(row.total)
                wallet_transaction = WalletTransaction(
                    user_id=row.customer_id,
                    reservation_id=row.reservation_id,
                    amount=Decimal(row.total),
                    transaction_type=WalletTransactionType.REFUND,
                    description="Wallet refund for cancelled reservation preorder",
                    reference=f"food-order:{row.id}",
                )
                db.add(wallet_transaction)
                notify_wallet_transaction(db, wallet_transaction)
                reverse_restaurant_payment(
                    db,
                    row.restaurant_id,
                    Decimal(row.total),
                    f"Customer wallet refund · pre-order · {order_code(row)}",
                    f"customer-refund:order:{row.id}",
                )
            if reservation is not None:
                reservation.preorder_payment_status = PaymentStatus.REFUNDED
            row.payment_status = PaymentStatus.REFUNDED
        else:
            account = db.query(WalletAccount).filter(WalletAccount.user_id == row.customer_id).with_for_update().first()
            if account is None:
                raise HTTPException(status_code=409, detail="Wallet refund could not be completed. Contact support.")
            account.balance = Decimal(account.balance) + Decimal(row.total)
            row.payment_status = PaymentStatus.REFUNDED
            db.add(
                WalletTransaction(
                    user_id=row.customer_id,
                    amount=Decimal(row.total),
                    transaction_type=WalletTransactionType.REFUND,
                    description="Wallet refund for cancelled food order",
                    reference=f"food-order:{row.id}",
                )
            )
            if row.payment_method in {PaymentMethod.WALLET, PaymentMethod.RAZORPAY}:
                reverse_restaurant_payment(
                    db,
                    row.restaurant_id,
                    Decimal(row.total),
                    f"Customer wallet refund · {order_code(row)}",
                    f"customer-refund:order:{row.id}",
                )
    row.status = next_status
    now = datetime.now(timezone.utc)
    if next_status == OrderStatus.ACCEPTED:
        row.accepted_at = now
    elif next_status == OrderStatus.PREPARING:
        row.preparation_started_at = now
    elif next_status == OrderStatus.READY:
        row.ready_at = now
    elif next_status == OrderStatus.COMPLETED:
        row.completed_at = now
        if row.table_id and row.payment_status == PaymentStatus.PAID:
            release_order_table(db, row)
    if cancelling:
        row.status_reason = reason.strip() if reason and reason.strip() else None
    record_order_event(db, row, previous_status, staff, reason)
    db.commit()
    db.refresh(row)
    return serialize(row, db)


@manager_router.get("")
def manager_orders(
    manager: User = Depends(current_manager), db: Session = Depends(get_db), params: OrderListParams = Depends()
):
    """List orders for the manager's restaurant."""
    if isinstance(params, OrderListParams) and params.page is not None:
        restaurant = staff_restaurant(manager, db)
        return paginated_orders(db.query(FoodOrder).filter(FoodOrder.restaurant_id == restaurant.id), params, db)
    return list_for_staff(manager, db)


def spot_order_totals(
    payload: SpotOrderPreviewInput, restaurant_id: uuid.UUID, db: Session
) -> tuple[dict, CartOfferPricing]:
    """Price a walk-in order's items with an optional coupon and return the snapshot and totals."""
    quantities: dict[uuid.UUID, int] = {}
    for line in payload.items:
        quantities[line.variant_id] = quantities.get(line.variant_id, 0) + line.quantity
    if len(quantities) != len(payload.items):
        raise HTTPException(status_code=422, detail="Each menu option can only appear once in an order.")
    variants = (
        db.query(FoodVariant)
        .join(Food, FoodVariant.food_id == Food.id)
        .join(Category, Food.category_id == Category.id)
        .filter(
            FoodVariant.id.in_(quantities),
            Food.restaurant_id == restaurant_id,
            Food.is_available.is_(True),
            Food.deleted_at.is_(None),
            FoodVariant.is_available.is_(True),
            FoodVariant.deleted_at.is_(None),
            Category.is_active.is_(True),
            Category.deleted_at.is_(None),
        )
        .with_for_update()
        .all()
    )
    by_id = {variant.id: variant for variant in variants}
    if set(by_id) != set(quantities):
        raise HTTPException(status_code=409, detail="One or more menu items are unavailable at this restaurant.")
    snapshots = []
    subtotal = Decimal("0.00")
    for variant_id, quantity in quantities.items():
        variant = by_id[variant_id]
        price = Decimal(variant.price).quantize(CENT, rounding=ROUND_HALF_UP)
        line_total = (price * quantity).quantize(CENT, rounding=ROUND_HALF_UP)
        subtotal += line_total
        snapshots.append(
            {
                "variant_id": str(variant.id),
                "food_name": variant.food.name,
                "description": variant.food.description,
                "image_url": variant.food.image.image_url if variant.food.image else None,
                "variant_name": variant.name,
                "quantity": quantity,
                "unit_price": float(price),
                "line_total": float(line_total),
            }
        )
    subtotal = subtotal.quantize(CENT, rounding=ROUND_HALF_UP)
    pricing = select_cart_offer(
        db,
        restaurant_id,
        [(variant, quantities[variant.id]) for variant in variants],
        code=payload.offer_code,
        lock=True,
    )
    discount = pricing.discount_amount
    snapshots = pricing.apply(snapshots)
    taxable = (subtotal - discount).quantize(CENT, rounding=ROUND_HALF_UP)
    tax_percent = Decimal(settings.order_tax_percent).quantize(CENT, rounding=ROUND_HALF_UP)
    tax_amount = (taxable * tax_percent / Decimal("100")).quantize(CENT, rounding=ROUND_HALF_UP)
    return dict(
        items=snapshots,
        subtotal=subtotal,
        discount_amount=discount,
        offer_id=pricing.offer_id,
        offer_code=pricing.offer_code,
        tax_percent=tax_percent,
        tax_amount=tax_amount,
        total=(taxable + tax_amount).quantize(CENT, rounding=ROUND_HALF_UP),
    ), pricing


@manager_router.post("/spot/preview")
def manager_preview_spot_order(
    payload: SpotOrderPreviewInput, manager: User = Depends(current_manager), db: Session = Depends(get_db)
) -> dict:
    """Preview a walk-in order's totals before it is placed."""
    restaurant = staff_restaurant(manager, db)
    totals, pricing = spot_order_totals(payload, restaurant.id, db)
    totals["offer"] = offer_data(pricing.offer) if pricing.offer else None
    totals["applied_offers"] = pricing.applied_offers
    totals["item_discounts"] = pricing.item_discounts
    return {
        key: float(value) if isinstance(value, Decimal) else str(value) if isinstance(value, uuid.UUID) else value
        for key, value in totals.items()
    }


def existing_spot_order(
    payload: SpotOrderInput,
    restaurant_id: uuid.UUID,
    db: Session,
) -> FoodOrder | None:
    """Return a walk-in order already created with the same idempotency key, if any."""
    previous = (
        db.query(FoodOrder)
        .filter(
            FoodOrder.customer_id.is_(None),
            FoodOrder.idempotency_key == payload.idempotency_key,
        )
        .first()
    )

    if previous is not None and (
        previous.restaurant_id != restaurant_id
        or previous.table_id != payload.table_id
        or previous.service_type != payload.service_type
    ):
        raise HTTPException(
            status_code=409,
            detail="This checkout key was already used for another order.",
        )

    return previous


@manager_router.post("/spot", status_code=201)
def manager_create_spot_order(
    payload: SpotOrderInput, manager: User = Depends(current_manager), db: Session = Depends(get_db)
) -> dict:
    """Place a walk-in (spot) order; repeated requests with the same idempotency key return the first order."""
    restaurant_id = staff_restaurant(manager, db).id
    try:
        previous = existing_spot_order(payload, restaurant_id, db)
        if previous is not None:
            return serialize(previous, db)
        table = None

        if payload.service_type == OrderServiceType.DINE_IN:
            table = (
                db.query(DiningTable)
                .filter(
                    DiningTable.id == payload.table_id,
                    DiningTable.restaurant_id == restaurant_id,
                )
                .with_for_update()
                .first()
            )

            if table is None:
                raise HTTPException(
                    status_code=404,
                    detail="Table not found for this restaurant.",
                )

            # Another request may have committed while we waited for the lock.
            previous = existing_spot_order(payload, restaurant_id, db)
            if previous is not None:
                return serialize(previous, db)

            if table.status != "available":
                raise HTTPException(
                    status_code=409,
                    detail="This table is not available for a spot order.",
                )
        totals, pricing = spot_order_totals(payload, restaurant_id, db)
        if payload.expected_total is not None and totals["total"] != payload.expected_total:
            raise HTTPException(
                status_code=409,
                detail="The menu price or available discount changed. Refresh checkout before placing the order.",
            )
        order = FoodOrder(
            customer_id=None,
            guest_name=payload.guest_name,
            service_type=payload.service_type,
            table_id=table.id if table is not None else None,
            restaurant_id=restaurant_id,
            idempotency_key=payload.idempotency_key,
            **totals,
            status=OrderStatus.ACCEPTED,
            accepted_at=datetime.now(timezone.utc),
            payment_method=PaymentMethod.PAY_AT_DESK,
            payment_status=PaymentStatus.PENDING,
            customer_note=payload.customer_note,
        )
        if table is not None:
            table.status = "occupied"
        db.add(order)
        db.flush()
        for offer in pricing.offers:
            offer.uses += 1
        for entry in pricing.applied_offers:
            db.add(
                OfferRedemption(
                    offer_id=uuid.UUID(entry["id"]),
                    order_id=order.id,
                    customer_id=None,
                    discount_amount=Decimal(str(entry["discount_amount"])),
                    status=OfferRedemptionStatus.APPLIED,
                )
            )
        record_order_event(db, order, actor=manager)
        db.commit()
        db.refresh(order)
        return serialize(order, db)
    except HTTPException:
        db.rollback()
        raise
    except IntegrityError:
        db.rollback()
        previous = existing_spot_order(payload, restaurant_id, db)
        if previous is not None:
            return serialize(previous, db)
        raise
    except Exception:
        db.rollback()
        raise


@manager_router.patch("/{order_id}/status")
def manager_update_order(
    order_id: uuid.UUID, payload: StatusInput, manager: User = Depends(current_manager), db: Session = Depends(get_db)
) -> dict:
    """Change an order's status as a manager."""
    return update_status(
        order_id,
        payload.status,
        MANAGER_TRANSITIONS,
        manager,
        db,
        payload.reason,
        desk_refund_confirmed=payload.desk_refund_confirmed,
    )


@manager_router.post("/{order_id}/mark-paid")
def manager_mark_order_paid(
    order_id: uuid.UUID, manager: User = Depends(current_manager), db: Session = Depends(get_db)
) -> dict:
    """Mark a pay-at-desk order as paid."""
    restaurant = staff_restaurant(manager, db)
    row = (
        db.query(FoodOrder)
        .filter(FoodOrder.id == order_id, FoodOrder.restaurant_id == restaurant.id)
        .with_for_update()
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Order not found for this restaurant.")
    if row.payment_method != PaymentMethod.PAY_AT_DESK or row.status in {OrderStatus.CANCELLED, OrderStatus.REJECTED}:
        raise HTTPException(status_code=409, detail="This order cannot be marked paid.")
    if row.payment_status == PaymentStatus.PAID:
        return serialize(row, db)
    row.payment_status = PaymentStatus.PAID
    row.paid_at = datetime.now(timezone.utc)
    record_restaurant_payment(
        db,
        row.restaurant_id,
        Decimal(row.total),
        f"Food order · {order_code(row)} · Desk",
        f"customer-payment:order:{row.id}",
        credit_gross=False,
        occurred_at=row.paid_at,
    )
    if row.table_id is not None and row.status == OrderStatus.COMPLETED:
        release_order_table(db, row)
    if row.reservation_id is not None and row.idempotency_key == uuid.uuid5(
        PREORDER_ORDER_NAMESPACE, str(row.reservation_id)
    ):
        reservation = db.query(Reservation).filter(Reservation.id == row.reservation_id).with_for_update().first()
        if reservation is not None:
            reservation.preorder_payment_method = PaymentMethod.PAY_AT_DESK
            reservation.preorder_payment_status = PaymentStatus.PAID
            reservation.preorder_paid_at = row.paid_at
    record_order_event(db, row, actor=manager)
    db.commit()
    db.refresh(row)
    return serialize(row, db)


@manager_router.get("/offers")
def manager_offers(
    search: str | None = None,
    status: str | None = None,
    discount_type: str | None = Query(None, pattern="^(PERCENTAGE|FIXED)$"),
    applicability: str | None = Query(None, pattern="^(RESTAURANT|ITEMS|CATEGORIES)$"),
    application_mode: OfferApplicationMode | None = None,
    valid_from: datetime | None = None,
    valid_to: datetime | None = None,
    sort: str = Query("created_at", pattern="^(created_at|discount_value|starts_at|ends_at)$"),
    direction: str = Query("desc", pattern="^(asc|desc)$"),
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    manager: User = Depends(current_manager),
    db: Session = Depends(get_db),
) -> dict:
    """List the manager's coupons with search, status, type, scope, date and mode filters."""
    if (valid_from and valid_from.utcoffset() is None) or (valid_to and valid_to.utcoffset() is None):
        raise HTTPException(status_code=422, detail="Date filters must include a timezone.")
    restaurant = staff_restaurant(manager, db)
    query = db.query(FoodOrderOffer).filter(FoodOrderOffer.restaurant_id == restaurant.id)
    if search:
        query = query.filter(
            FoodOrderOffer.code.ilike(f"%{search.strip()}%") | FoodOrderOffer.title.ilike(f"%{search.strip()}%")
        )
    if discount_type:
        query = query.filter(FoodOrderOffer.discount_type == discount_type)
    if applicability:
        query = query.filter(FoodOrderOffer.applicability == applicability)
    if application_mode:
        query = query.filter(FoodOrderOffer.application_mode == application_mode)
    if valid_from:
        query = query.filter(or_(FoodOrderOffer.ends_at.is_(None), FoodOrderOffer.ends_at >= valid_from))
    if valid_to:
        query = query.filter(or_(FoodOrderOffer.starts_at.is_(None), FoodOrderOffer.starts_at <= valid_to))
    rows = query.all()
    if status:
        rows = [row for row in rows if offer_data(row)["status"] == status.upper()]
    attr = {"discount_value": "discount_percent"}.get(sort, sort)
    rows.sort(
        key=lambda row: (
            utc_instant(getattr(row, attr))
            if attr in {"starts_at", "ends_at", "created_at"} and getattr(row, attr)
            else (
                Decimal(getattr(row, attr)) if attr == "discount_percent" else datetime.min.replace(tzinfo=timezone.utc)
            )
        ),
        reverse=direction == "desc",
    )
    total = len(rows)
    rows = rows[offset : offset + limit]
    return {"items": [offer_data(row) for row in rows], "total": total, "offset": offset, "limit": limit}


@manager_router.get("/offers/summary")
def manager_offer_summary(manager: User = Depends(current_manager), db: Session = Depends(get_db)) -> dict:
    """Return coupon counts and redemption totals for the manager's restaurant."""
    restaurant = staff_restaurant(manager, db)
    rows = db.query(FoodOrderOffer).filter(FoodOrderOffer.restaurant_id == restaurant.id).all()
    return {
        "offer_count": len(rows),
        "active_count": sum(offer_data(row)["status"] == OfferStatus.ACTIVE for row in rows),
        "redemption_count": sum(row.uses for row in rows),
        "remaining_capacity": sum(max(0, row.max_uses - row.uses) for row in rows if row.max_uses is not None),
    }


@manager_router.get("/offers/{offer_id}")
def manager_offer_detail(
    offer_id: uuid.UUID, manager: User = Depends(current_manager), db: Session = Depends(get_db)
) -> dict:
    """Return one of the manager's coupons."""
    restaurant = staff_restaurant(manager, db)
    row = (
        db.query(FoodOrderOffer)
        .filter(FoodOrderOffer.id == offer_id, FoodOrderOffer.restaurant_id == restaurant.id)
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Offer not found.")
    return offer_data(row)


def offer_data(row: FoodOrderOffer) -> dict:
    """Serialise an offer with its computed status and remaining uses."""
    now = datetime.now(timezone.utc)
    start, end = utc_instant(row.starts_at), utc_instant(row.ends_at)
    state = (
        OfferStatus.INACTIVE
        if not row.is_active
        else OfferStatus.SCHEDULED
        if start and start > now
        else OfferStatus.EXPIRED
        if end and end < now
        else OfferStatus.EXHAUSTED
        if row.max_uses is not None and row.uses >= row.max_uses
        else OfferStatus.ACTIVE
    )
    return {
        "id": str(row.id),
        "title": row.title,
        "description": row.description,
        "code": row.code,
        "application_mode": getattr(row, "application_mode", OfferApplicationMode.AUTOMATIC.value),
        "discount_type": row.discount_type,
        "discount_percent": float(row.discount_percent),
        "discount_value": float(row.discount_percent),
        "max_discount": float(row.max_discount) if row.max_discount is not None else None,
        "minimum_subtotal": float(row.minimum_subtotal),
        "uses": row.uses,
        "max_uses": row.max_uses,
        "remaining_uses": max(0, row.max_uses - row.uses) if row.max_uses is not None else None,
        "per_customer_limit": row.per_customer_limit,
        "applicability": row.applicability,
        "eligible_food_ids": row.eligible_food_ids or [],
        "eligible_category_ids": row.eligible_category_ids or [],
        "status": state,
        "is_active": row.is_active,
        "starts_at": row.starts_at.isoformat() if row.starts_at else None,
        "ends_at": row.ends_at.isoformat() if row.ends_at else None,
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
    }


def validate_offer_scope(db: Session, restaurant_id: uuid.UUID, payload: OfferInput) -> None:
    """Check that the items or categories a coupon targets belong to the restaurant."""
    if payload.applicability == OfferApplicability.ITEMS:
        count = (
            db.query(Food.id)
            .filter(
                Food.id.in_(payload.eligible_food_ids), Food.restaurant_id == restaurant_id, Food.deleted_at.is_(None)
            )
            .count()
        )
        if count != len(set(payload.eligible_food_ids)):
            raise HTTPException(status_code=422, detail="All selected items must belong to your restaurant.")
    if payload.applicability == OfferApplicability.CATEGORIES:
        count = (
            db.query(Category.id)
            .filter(
                Category.id.in_(payload.eligible_category_ids),
                Category.restaurant_id == restaurant_id,
                Category.deleted_at.is_(None),
            )
            .count()
        )
        if count != len(set(payload.eligible_category_ids)):
            raise HTTPException(status_code=422, detail="All selected categories must belong to your restaurant.")


def apply_offer_input(row: FoodOrderOffer, payload: OfferInput) -> None:
    """Copy validated coupon fields from the request onto the database row."""
    row.code = payload.code.strip().upper()
    row.application_mode = payload.application_mode
    row.title = payload.title.strip()
    row.description = payload.description.strip() if payload.description else None
    row.discount_type = payload.discount_type
    row.discount_percent = payload.discount_percent
    row.max_discount = payload.max_discount if payload.discount_type == OfferDiscountType.PERCENTAGE else None
    row.minimum_subtotal = payload.minimum_subtotal
    row.max_uses = payload.max_uses
    row.per_customer_limit = payload.per_customer_limit
    row.applicability = payload.applicability
    row.eligible_food_ids = (
        [str(value) for value in payload.eligible_food_ids] if payload.applicability == OfferApplicability.ITEMS else []
    )
    row.eligible_category_ids = (
        [str(value) for value in payload.eligible_category_ids]
        if payload.applicability == OfferApplicability.CATEGORIES
        else []
    )
    row.starts_at, row.ends_at = payload.starts_at, payload.ends_at


@manager_router.post("/offers")
def create_offer(payload: OfferInput, manager: User = Depends(current_manager), db: Session = Depends(get_db)) -> dict:
    """Create a coupon for the manager's restaurant."""
    restaurant = staff_restaurant(manager, db)
    code = payload.code.strip().upper() if payload.code else None
    if payload.ends_at and payload.starts_at and payload.ends_at <= payload.starts_at:
        raise HTTPException(status_code=422, detail="Offer end time must be after its start time.")
    validate_offer_scope(db, restaurant.id, payload)
    if (
        db.query(FoodOrderOffer.id)
        .filter(FoodOrderOffer.restaurant_id == restaurant.id, func.upper(FoodOrderOffer.code) == code)
        .first()
    ):
        raise HTTPException(
            status_code=409, detail="That offer code already exists for your restaurant. Choose another code."
        )
    row = FoodOrderOffer(restaurant_id=restaurant.id)
    apply_offer_input(row, payload)
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=409, detail="That offer code already exists for your restaurant. Choose another code."
        )
    db.refresh(row)
    return offer_data(row)


@manager_router.put("/offers/{offer_id}")
def update_offer(
    offer_id: uuid.UUID, payload: OfferInput, manager: User = Depends(current_manager), db: Session = Depends(get_db)
) -> dict:
    """Update one of the manager's coupons."""
    restaurant = staff_restaurant(manager, db)
    row = (
        db.query(FoodOrderOffer)
        .filter(FoodOrderOffer.id == offer_id, FoodOrderOffer.restaurant_id == restaurant.id)
        .with_for_update()
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Offer not found.")
    if payload.ends_at and payload.starts_at and payload.ends_at <= payload.starts_at:
        raise HTTPException(status_code=422, detail="Offer end time must be after its start time.")
    conflict = (
        db.query(FoodOrderOffer.id)
        .filter(
            FoodOrderOffer.restaurant_id == restaurant.id,
            func.upper(FoodOrderOffer.code) == (payload.code.strip().upper() if payload.code else row.code),
            FoodOrderOffer.id != row.id,
        )
        .first()
    )
    if conflict:
        raise HTTPException(
            status_code=409, detail="That offer code already exists for your restaurant. Choose another code."
        )
    if payload.max_uses is not None and payload.max_uses < row.uses:
        raise HTTPException(
            status_code=409, detail="The redemption limit cannot be lower than the number already used."
        )
    validate_offer_scope(db, restaurant.id, payload)
    apply_offer_input(row, payload)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Offer changes conflict with an existing offer.")
    db.refresh(row)
    return offer_data(row)


@manager_router.patch("/offers/{offer_id}")
def toggle_offer(
    offer_id: uuid.UUID,
    is_active: bool = Query(...),
    manager: User = Depends(current_manager),
    db: Session = Depends(get_db),
) -> dict:
    """Activate or deactivate a coupon; legacy automatic offers cannot be reactivated."""
    restaurant = staff_restaurant(manager, db)
    row = (
        db.query(FoodOrderOffer)
        .filter(FoodOrderOffer.id == offer_id, FoodOrderOffer.restaurant_id == restaurant.id)
        .with_for_update()
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Offer not found.")
    if is_active and row.application_mode != OfferApplicationMode.COUPON:
        raise HTTPException(
            status_code=409, detail="Automatic offers are no longer supported. Create a coupon instead."
        )
    row.is_active = is_active
    db.commit()
    return offer_data(row)


@manager_router.get("/offers/{offer_id}/redemptions")
def manager_offer_redemptions(
    offer_id: uuid.UUID,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    manager: User = Depends(current_manager),
    db: Session = Depends(get_db),
) -> dict:
    """List the redemptions of one of the manager's coupons."""
    restaurant = staff_restaurant(manager, db)
    offer = (
        db.query(FoodOrderOffer)
        .filter(FoodOrderOffer.id == offer_id, FoodOrderOffer.restaurant_id == restaurant.id)
        .first()
    )
    if offer is None:
        raise HTTPException(status_code=404, detail="Offer not found.")
    query = (
        db.query(OfferRedemption)
        .join(FoodOrder, OfferRedemption.order_id == FoodOrder.id)
        .filter(OfferRedemption.offer_id == offer_id, FoodOrder.restaurant_id == restaurant.id)
    )
    return {
        "items": [
            {
                "id": str(r.id),
                "offer_id": str(r.offer_id),
                "order_id": str(r.order_id),
                "customer_id": str(r.customer_id) if r.customer_id else None,
                "discount_amount": float(r.discount_amount),
                "status": r.status,
                "created_at": r.created_at.isoformat(),
            }
            for r in query.order_by(OfferRedemption.created_at.desc()).offset(offset).limit(limit).all()
        ],
        "total": query.count(),
    }


# Keep the UUID catch-all after static paths such as /offers, or FastAPI will
# treat "offers" as an order_id and return a UUID validation error.
@manager_router.get("/{order_id}")
def manager_order(order_id: uuid.UUID, manager: User = Depends(current_manager), db: Session = Depends(get_db)) -> dict:
    """Return one order at the manager's restaurant."""
    restaurant = staff_restaurant(manager, db)
    row = (
        db.query(FoodOrder)
        .filter(
            FoodOrder.id == order_id,
            FoodOrder.restaurant_id == restaurant.id,
        )
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Order not found for this restaurant.")
    return serialize(row, db)


@customer_router.get("/offers")
def customer_offers(
    restaurant_id: uuid.UUID, customer: User = Depends(current_customer), db: Session = Depends(get_db)
) -> list[dict]:
    """List a restaurant's active coupons for customers, with the names of the items or categories they cover."""
    rows = (
        db.query(FoodOrderOffer)
        .join(Restaurant, Restaurant.id == FoodOrderOffer.restaurant_id)
        .filter(
            FoodOrderOffer.restaurant_id == restaurant_id,
            FoodOrderOffer.application_mode == OfferApplicationMode.COUPON,
            Restaurant.status == RestaurantStatus.APPROVED,
        )
        .order_by(FoodOrderOffer.created_at.desc())
        .all()
    )
    result = []
    for row in rows:
        data = offer_data(row)
        if not row.is_active:
            continue
        if row.per_customer_limit is not None:
            data["customer_remaining_uses"] = max(
                0, row.per_customer_limit - customer_offer_uses(db, row.id, customer.id)
            )
        if row.applicability == OfferApplicability.ITEMS:
            ids = [uuid.UUID(value) for value in (row.eligible_food_ids or [])]
            data["applicable_names"] = (
                [
                    name
                    for (name,) in db.query(Food.name)
                    .filter(Food.id.in_(ids), Food.restaurant_id == restaurant_id)
                    .order_by(Food.name)
                    .all()
                ]
                if ids
                else []
            )
        elif row.applicability == OfferApplicability.CATEGORIES:
            ids = [uuid.UUID(value) for value in (row.eligible_category_ids or [])]
            data["applicable_names"] = (
                [
                    name
                    for (name,) in db.query(Category.name)
                    .filter(Category.id.in_(ids), Category.restaurant_id == restaurant_id)
                    .order_by(Category.name)
                    .all()
                ]
                if ids
                else []
            )
        else:
            data["applicable_names"] = []
        result.append(data)
    return result


@customer_router.post("/offers/validate")
def validate_customer_offer(
    payload: OfferValidationInput, customer: User = Depends(current_customer), db: Session = Depends(get_db)
) -> dict:
    """Validate a proposed code against current database prices; never reserves capacity."""
    reservation = (
        db.query(Reservation)
        .filter(Reservation.id == payload.reservation_id, Reservation.user_id == customer.id)
        .first()
    )
    if reservation is None:
        raise HTTPException(status_code=404, detail="Reservation not found.")
    q = {line.variant_id: line.quantity for line in payload.items}
    if len(q) != len(payload.items):
        raise HTTPException(status_code=422, detail="Each menu option can only appear once in your cart.")
    variants = (
        db.query(FoodVariant)
        .join(Food, FoodVariant.food_id == Food.id)
        .join(Category, Food.category_id == Category.id)
        .filter(
            FoodVariant.id.in_(q),
            Food.restaurant_id == reservation.restaurant_id,
            Food.is_available.is_(True),
            FoodVariant.is_available.is_(True),
            FoodVariant.deleted_at.is_(None),
            Food.deleted_at.is_(None),
            Category.is_active.is_(True),
            Category.deleted_at.is_(None),
        )
        .all()
    )
    if len(variants) != len(q):
        raise HTTPException(status_code=409, detail="One or more cart items are unavailable.")
    return cart_offer_preview(db, reservation.restaurant_id, q, variants, customer.id, payload.offer_code)


@customer_router.post("/offers/preview")
def preview_customer_offer(
    payload: OfferPreviewInput, customer: User = Depends(current_customer), db: Session = Depends(get_db)
) -> dict:
    """Validate an offer against preorder items before reservation creation."""
    restaurant = (
        db.query(Restaurant)
        .filter(Restaurant.id == payload.restaurant_id, Restaurant.status == RestaurantStatus.APPROVED)
        .first()
    )
    if restaurant is None:
        raise HTTPException(status_code=404, detail="Restaurant not found.")
    quantities = {line.variant_id: line.quantity for line in payload.items}
    if len(quantities) != len(payload.items):
        raise HTTPException(status_code=422, detail="Each menu option can only appear once in the preorder.")
    variants = (
        db.query(FoodVariant)
        .join(Food, FoodVariant.food_id == Food.id)
        .join(Category, Food.category_id == Category.id)
        .filter(
            FoodVariant.id.in_(quantities),
            Food.restaurant_id == restaurant.id,
            Food.is_available.is_(True),
            FoodVariant.is_available.is_(True),
            FoodVariant.deleted_at.is_(None),
            Food.deleted_at.is_(None),
            Category.is_active.is_(True),
            Category.deleted_at.is_(None),
        )
        .all()
    )
    if len(variants) != len(quantities):
        raise HTTPException(status_code=409, detail="One or more selected menu options are no longer available.")
    return cart_offer_preview(db, restaurant.id, quantities, variants, customer.id, payload.offer_code)


# Keep the UUID catch-all after static offer paths.
@customer_router.get("/{order_id}")
def customer_order(
    order_id: uuid.UUID, customer: User = Depends(current_customer), db: Session = Depends(get_db)
) -> dict:
    """Return one of the signed-in customer's orders."""
    row = db.query(FoodOrder).filter(FoodOrder.id == order_id, FoodOrder.customer_id == customer.id).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Order not found.")
    return serialize(row, db)


@admin_router.get("/offers")
def admin_offers(
    search: str | None = None,
    status: str | None = None,
    discount_type: str | None = Query(None, pattern="^(PERCENTAGE|FIXED)$"),
    valid_from: datetime | None = None,
    valid_to: datetime | None = None,
    restaurant_id: uuid.UUID | None = None,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    admin: User = Depends(current_admin),
    db: Session = Depends(get_db),
) -> dict:
    """List offers across all restaurants for administrators."""
    query = db.query(FoodOrderOffer)
    if restaurant_id:
        query = query.filter(FoodOrderOffer.restaurant_id == restaurant_id)
    if discount_type:
        query = query.filter(FoodOrderOffer.discount_type == discount_type)
    if valid_from and valid_from.utcoffset() is None or valid_to and valid_to.utcoffset() is None:
        raise HTTPException(status_code=422, detail="Date filters must include a timezone.")
    if valid_from:
        query = query.filter(or_(FoodOrderOffer.ends_at.is_(None), FoodOrderOffer.ends_at >= valid_from))
    if valid_to:
        query = query.filter(or_(FoodOrderOffer.starts_at.is_(None), FoodOrderOffer.starts_at <= valid_to))
    if search:
        query = query.outerjoin(Restaurant, Restaurant.id == FoodOrderOffer.restaurant_id).filter(
            FoodOrderOffer.title.ilike(f"%{search}%")
            | FoodOrderOffer.code.ilike(f"%{search}%")
            | Restaurant.name.ilike(f"%{search}%")
        )
    rows = query.order_by(FoodOrderOffer.created_at.desc()).all()
    if status:
        rows = [row for row in rows if offer_data(row)["status"] == status.upper()]
    total = len(rows)
    rows = rows[offset : offset + limit]
    # One lookup for the page instead of one query per offer.
    restaurant_names = (
        dict(db.query(Restaurant.id, Restaurant.name).filter(Restaurant.id.in_({r.restaurant_id for r in rows})).all())
        if rows
        else {}
    )
    return {
        "items": [
            dict(
                offer_data(r),
                restaurant_name=restaurant_names.get(r.restaurant_id) or "Restaurant",
                restaurant_id=str(r.restaurant_id),
            )
            for r in rows
        ],
        "total": total,
        "offset": offset,
        "limit": limit,
    }


@admin_router.get("/offers/statistics")
def admin_offer_statistics(admin: User = Depends(current_admin), db: Session = Depends(get_db)) -> dict:
    """Return platform-wide offer and redemption totals."""
    return {
        "offer_count": db.query(FoodOrderOffer.id).count(),
        "redemption_count": db.query(OfferRedemption.id)
        .filter(OfferRedemption.status == OfferRedemptionStatus.APPLIED)
        .count(),
        "discount_total": float(
            db.query(func.coalesce(func.sum(OfferRedemption.discount_amount), 0))
            .filter(OfferRedemption.status == OfferRedemptionStatus.APPLIED)
            .scalar()
            or 0
        ),
    }


@admin_router.get("/offers/{offer_id}")
def admin_offer_detail(
    offer_id: uuid.UUID, admin: User = Depends(current_admin), db: Session = Depends(get_db)
) -> dict:
    """Return one offer with its restaurant for administrators."""
    row = db.query(FoodOrderOffer).filter(FoodOrderOffer.id == offer_id).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Offer not found.")
    return dict(
        offer_data(row),
        restaurant_id=str(row.restaurant_id),
        restaurant_name=(db.query(Restaurant.name).filter(Restaurant.id == row.restaurant_id).scalar() or "Restaurant"),
    )


@admin_router.get("/offer-redemptions")
def admin_offer_redemptions(
    search: str | None = None,
    restaurant_id: uuid.UUID | None = None,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    admin: User = Depends(current_admin),
    db: Session = Depends(get_db),
) -> dict:
    """List offer redemptions across restaurants for administrators."""
    query = (
        db.query(OfferRedemption, FoodOrderOffer, FoodOrder)
        .join(FoodOrderOffer, OfferRedemption.offer_id == FoodOrderOffer.id)
        .join(FoodOrder, OfferRedemption.order_id == FoodOrder.id)
    )
    if restaurant_id:
        query = query.filter(FoodOrder.restaurant_id == restaurant_id)
    if search:
        query = query.filter(FoodOrderOffer.code.ilike(f"%{search}%") | FoodOrderOffer.title.ilike(f"%{search}%"))
    total = query.count()
    rows = query.order_by(OfferRedemption.created_at.desc()).offset(offset).limit(limit).all()
    return {
        "items": [
            {
                "id": str(r.id),
                "offer_title": o.title,
                "offer_code": o.code,
                "restaurant_id": str(order.restaurant_id),
                "order_id": str(order.id),
                "customer_id": str(r.customer_id) if r.customer_id else None,
                "discount_amount": float(r.discount_amount),
                "status": r.status,
                "created_at": r.created_at.isoformat(),
            }
            for r, o, order in rows
        ],
        "total": total,
    }


@admin_router.get("/offer-redemptions/{redemption_id}")
def admin_offer_redemption_detail(
    redemption_id: uuid.UUID, admin: User = Depends(current_admin), db: Session = Depends(get_db)
) -> dict:
    """Return one offer redemption for administrators."""
    row = db.query(OfferRedemption).filter(OfferRedemption.id == redemption_id).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Redemption not found.")
    offer = db.query(FoodOrderOffer).filter(FoodOrderOffer.id == row.offer_id).first()
    order = db.query(FoodOrder).filter(FoodOrder.id == row.order_id).first()
    return {
        "id": str(row.id),
        "offer": offer_data(offer) if offer else None,
        "restaurant_id": str(order.restaurant_id) if order else None,
        "order_id": str(row.order_id),
        "customer_id": str(row.customer_id) if row.customer_id else None,
        "discount_amount": float(row.discount_amount),
        "status": row.status,
        "created_at": row.created_at.isoformat(),
    }


@chef_router.get("")
def chef_orders(chef: User = Depends(current_chef), db: Session = Depends(get_db), params: OrderListParams = Depends()):
    """List orders for the chef's restaurant."""
    if isinstance(params, OrderListParams) and params.page is not None:
        restaurant = staff_restaurant(chef, db)
        return paginated_orders(db.query(FoodOrder).filter(FoodOrder.restaurant_id == restaurant.id), params, db)
    return list_for_staff(chef, db)


@chef_router.patch("/{order_id}/status")
def chef_update_order(
    order_id: uuid.UUID, payload: StatusInput, chef: User = Depends(current_chef), db: Session = Depends(get_db)
) -> dict:
    """Change an order's status as a chef."""
    return update_status(order_id, payload.status, CHEF_TRANSITIONS, chef, db, payload.reason)


@admin_router.get("")
def admin_orders(
    restaurant_id: uuid.UUID | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    admin: User = Depends(current_admin),
    db: Session = Depends(get_db),
    params: OrderListParams = Depends(),
):
    """List orders across restaurants for administrators."""
    query = db.query(FoodOrder)
    if restaurant_id:
        query = query.filter(FoodOrder.restaurant_id == restaurant_id)
    if isinstance(params, OrderListParams) and params.page is not None:
        return paginated_orders(query, params, db)
    return [serialize(row, db) for row in query.order_by(FoodOrder.created_at.desc()).limit(limit).all()]


@admin_router.get("/{order_id}")
def admin_order(order_id: uuid.UUID, admin: User = Depends(current_admin), db: Session = Depends(get_db)) -> dict:
    """Return one order for administrators."""
    row = db.query(FoodOrder).filter(FoodOrder.id == order_id).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Order not found.")
    return serialize(row, db)
