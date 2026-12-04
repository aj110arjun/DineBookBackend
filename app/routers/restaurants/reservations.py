import logging
import uuid
from typing import Annotated
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query, Response, status
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import String, and_, cast, func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.db.database import get_db
from app.models.notifications import NotificationCategory, NotificationType
from app.core.config import settings
from app.models.dining import DiningTable, RestaurantFloor
from app.models.menu import Category, Food, FoodVariant
from app.models.orders import FoodOrder, OrderStatus
from app.models.offers import (
    FoodOrderOffer,
    OfferApplicationMode,
    OfferApplicability,
    OfferDiscountType,
    OfferRedemption,
    OfferRedemptionStatus,
)
from app.models.payment_values import PaymentMethod, PaymentStatus
from app.services.cart_discounts import (
    CartOfferPricing,
    allocate_discount,
    applied_offer_totals,
    offer_snapshot,
)
from app.models.reservation import (
    BLOCKING_RESERVATION_STATUSES,
    Reservation,
    ReservationFulfillmentType,
    ReservationStatus,
    ReservationTable,
)
from app.models.restaurant import Restaurant, RestaurantStatus
from app.models.user import User
from app.models.wallet import WalletAccount, WalletTransaction, WalletTransactionType
from app.models.realtime import RealtimeEvent
from app.services.notifications import create_notification
from app.services.reservation_email import send_reservation_confirmation, send_reservation_confirmation_in_background
from app.services.restaurant_wallet import record_restaurant_payment
from app.services import razorpay
from app.services.reservation_booking import (  # noqa: F401 - re-exported for existing importers
    PREORDER_ORDER_NAMESPACE,
    reservation_table_ids,
    apply_captured_payment,
    cancel_reservation_record,
    confirm_desk_payment,
    expire_hold,
    preorder_order_key,
    hold_expired,
    lock_tables,
    record_reservation_event,
    reservation_code,
    refund_wallet_reservation,
    release_lapsed_holds,
    tables_still_free,
    unavailable_table_ids,
)
from app.services.reservation_state import MANAGER_STATUS_TRANSITIONS, can_transition
from app.routers.commerce.orders import queue_reservation_preorder, send_placed_order_to_kitchen
from app.routers.auth.customer_auth import current_customer
from app.routers.auth.chef_auth import current_chef
from app.routers.auth.manager_auth import current_manager
from app.routers.restaurants.operating_hours import effective_periods
from app.services.notifications import notify_wallet_transaction
from app.services.table_availability import table_statuses
from app.services.table_recommendation import (
    floor_table_positions,
    has_enough_free_seats,
    load_layout_tables,
    recommend_for_slot,
    slot_statuses,
)
from app.services.reservation_pricing import reservation_fee_quote
from app.services.promotional_campaigns import apply_campaign_to_fee, resolve_booking_campaign
from app.models.seating import AllocationType
from app.models.booking import BookingSession
from app.services.booking_reference import booking_references, normalize_reference, reference_exists
from app.services.seating_allocation import (
    FLEXI_HELD_STATUS,
    FULLY_BOOKED_MESSAGE,
    PolicyView,
    allocate_tables_locked,
    allocation_summary,
    is_public,
    load_policy,
    lock_policy,
    slot_window,
)
from app.services.table_queue import enqueue_capacity_event, process_capacity_events
from app.models.seating import ReservationStatusEvent
from app.db.database import SessionLocal


logger = logging.getLogger(__name__)
customer_router = APIRouter(prefix="/api/customer/reservations", tags=["reservations"])
manager_router = APIRouter(prefix="/api/manager/reservations", tags=["manager reservations"])
manager_calendar_router = APIRouter(prefix="/api/manager/calendar", tags=["manager calendar"])
chef_router = APIRouter(prefix="/api/chef/reservations", tags=["chef reservations"])
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
RESTAURANT_TIMEZONE = settings.restaurant_tz
NO_SHOW_RESERVATION_COOLDOWN = timedelta(minutes=30)
TABLE_TAKEN_DETAIL = "A selected table is no longer available. Choose again."
HOLD_EXPIRED_DETAIL = "Your table hold has expired and the tables were released. Choose your tables again."
# Checkout is refused this close to the hold's end so a payment cannot start
# on a hold that lapses while the payment sheet is opening.
CHECKOUT_MIN_REMAINING = timedelta(seconds=15)
IDEMPOTENCY_KEY_PATTERN = r"^[A-Za-z0-9_\-:.]{8,64}$"


def no_show_cooldown_until(db: Session, customer_id: uuid.UUID) -> datetime | None:
    latest_no_show = (
        db.query(Reservation.no_show_at)
        .filter(
            Reservation.user_id == customer_id,
            Reservation.no_show_at.is_not(None),
        )
        .order_by(Reservation.no_show_at.desc())
        .first()
    )
    if latest_no_show is None:
        return None
    no_show_at = latest_no_show[0]
    if no_show_at.tzinfo is None or no_show_at.utcoffset() is None:
        no_show_at = no_show_at.replace(tzinfo=timezone.utc)
    return no_show_at + NO_SHOW_RESERVATION_COOLDOWN


class PreorderItem(BaseModel):
    variant_id: uuid.UUID
    quantity: int = Field(ge=1, le=99)


class ManagerPreorderItem(BaseModel):
    variant_id: uuid.UUID
    quantity: int = Field(ge=1, le=99)


class ManagerReservationStatus(BaseModel):
    status: str = Field(pattern="^(SEATED|COMPLETED|NO_SHOW|REJECTED)$")
    reason: str | None = Field(default=None, max_length=500)


class ManagerReservationCancellation(BaseModel):
    reason: str | None = Field(default=None, max_length=500)


class ReservationCreate(BaseModel):
    restaurant_id: uuid.UUID
    reservation_date: date
    start_time: time
    duration_minutes: int = Field(default=90, ge=30, le=720)
    expected_fee_amount: Decimal | None = Field(default=None, ge=0, max_digits=10, decimal_places=2)
    number_of_guests: int = Field(ge=1, le=16)
    table_id: uuid.UUID | None = None
    table_ids: list[uuid.UUID] | None = Field(default=None, min_length=1)
    special_request: str | None = Field(default=None, max_length=1000)
    fulfillment_type: str = Field(
        default=ReservationFulfillmentType.TABLE_ONLY.value, pattern="^(TABLE_ONLY|PREORDER)$"
    )
    payment_method: str = Field(default=PaymentMethod.WALLET.value, pattern="^(WALLET|RAZORPAY)$")
    preorder_payment_method: str | None = Field(default=None, pattern="^(PAY_AT_DESK|WALLET|RAZORPAY)$")
    preorder_items: list[PreorderItem] = Field(default_factory=list, max_length=50)
    offer_code: str | None = Field(default=None, max_length=40)
    # Promotional campaign on the reservation fee: an id (from the offers banner)
    # and/or its campaign code. The discount is always computed on the server.
    campaign_id: uuid.UUID | None = None
    campaign_code: str | None = Field(default=None, max_length=40)
    # TABLES: the customer chose the tables (default, unchanged contract).
    # AUTO: the allocation engine chooses — Table Confirmed if public tables fit,
    # otherwise Flexi Seating when the restaurant offers it, otherwise 409.
    allocation_mode: str = Field(default="TABLES", pattern="^(TABLES|AUTO)$")

    @field_validator("start_time")
    @classmethod
    def local_booking_slot(cls, value: time) -> time:
        if value.tzinfo is not None or value.second or value.microsecond:
            raise ValueError("Choose a local booking time with minute precision and no timezone offset.")
        return value

    @model_validator(mode="after")
    def consistent_tables(self):
        if self.table_ids and len(set(self.table_ids)) != len(self.table_ids):
            raise ValueError("Select each table only once.")
        if self.table_id and self.table_ids and self.table_ids != [self.table_id]:
            raise ValueError("Provide either table_id or table_ids, or matching selections.")
        if self.allocation_mode == "AUTO" and (self.table_id or self.table_ids):
            raise ValueError("Leave tables empty when the restaurant allocates your seating.")
        return self


def resolve_preorder_payment_method(
    fulfillment_type: str, selected_method: str | None, reservation_method: str
) -> str | None:
    if fulfillment_type != ReservationFulfillmentType.PREORDER:
        return None
    method = selected_method or PaymentMethod.PAY_AT_DESK
    if method != PaymentMethod.PAY_AT_DESK and method != reservation_method:
        raise HTTPException(
            status_code=422,
            detail="Preorder payment must use the reservation payment method or be paid at the restaurant.",
        )
    return method


def restaurant_for_staff(staff: User, db: Session) -> Restaurant:
    restaurant = (
        db.query(Restaurant)
        .filter(Restaurant.manager_id == staff.manager_id if staff.manager_id else Restaurant.manager_id == staff.id)
        .first()
    )
    if restaurant is None:
        raise HTTPException(status_code=404, detail="No restaurant is linked to this account.")
    return restaurant


def razorpay_request(method: str, path: str, body: dict | None = None) -> dict:
    return razorpay.api_request(method, path, body)


class ReservationPaymentVerification(BaseModel):
    razorpay_order_id: str = Field(min_length=8, max_length=80)
    razorpay_payment_id: str = Field(min_length=8, max_length=80)
    razorpay_signature: str = Field(min_length=32, max_length=256)


def reservation_data(item: Reservation, db: Session, include_orders: bool = True, audience: str = "staff") -> dict:
    """Serialize one reservation (see :func:`reservations_data` for lists)."""
    return reservations_data([item], db, include_orders=include_orders, audience=audience)[0]


def reservations_data(
    items: list[Reservation], db: Session, include_orders: bool = True, audience: str = "staff"
) -> list[dict]:
    """Serialize reservations with a fixed number of queries (no per-row lookups).

    ``audience="customer"`` hides the provisional tables of a Flexi Seating
    booking until the restaurant finalises its seating.
    """
    if not items:
        return []
    ids = [item.id for item in items]
    customers = {row.id: row for row in db.query(User).filter(User.id.in_({item.user_id for item in items}))}
    restaurants = {
        row.id: row for row in db.query(Restaurant).filter(Restaurant.id.in_({item.restaurant_id for item in items}))
    }
    assignments: dict[uuid.UUID, list[ReservationTable]] = {item_id: [] for item_id in ids}
    for row in (
        db.query(ReservationTable)
        .options(joinedload(ReservationTable.table).joinedload(DiningTable.floor))
        .filter(ReservationTable.reservation_id.in_(ids))
        .order_by(ReservationTable.id)
    ):
        assignments[row.reservation_id].append(row)
    orders: dict[uuid.UUID, list[FoodOrder]] = {item_id: [] for item_id in ids}
    if include_orders:
        for order in (
            db.query(FoodOrder)
            .filter(FoodOrder.reservation_id.in_(ids))
            .order_by(FoodOrder.created_at.asc(), FoodOrder.id)
        ):
            orders[order.reservation_id].append(order)
    payloads = [
        _reservation_payload(
            item,
            customers.get(item.user_id),
            restaurants.get(item.restaurant_id),
            assignments[item.id],
            orders[item.id],
        )
        for item in items
    ]
    references = booking_references(db, (item.id for item in items))
    for item, payload in zip(items, payloads):
        payload["booking_reference"] = references.get(item.id)
    if audience == "customer":
        for payload in payloads:
            if payload["seating_status"] == "PENDING_ASSIGNMENT":
                payload["tables"] = []
    return payloads


def hold_state(item: Reservation, now: datetime | None = None) -> dict:
    """Server-side view of a booking's temporary table hold."""
    now = now or datetime.now(timezone.utc)
    expires_at = item.hold_expires_at
    if expires_at is not None and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    active = (
        item.status == ReservationStatus.PENDING_PAYMENT
        and item.payment_status != PaymentStatus.PAID
        and expires_at is not None
        and expires_at > now
    )
    return {
        "hold_expires_at": expires_at.isoformat() if expires_at else None,
        "hold_active": active,
        "hold_seconds_remaining": max(0, int((expires_at - now).total_seconds())) if active and expires_at else 0,
        "server_now": now.isoformat(),
    }


def online_payment_total(item: Reservation) -> Decimal:
    """Amount the Razorpay order of this booking was created for."""
    total = Decimal(item.fee_amount)
    if (
        item.fulfillment_type == ReservationFulfillmentType.PREORDER
        and item.preorder_payment_method == PaymentMethod.RAZORPAY
    ):
        total += Decimal(item.preorder_total or 0)
    return total


def checkout_payload(item: Reservation, restaurant: Restaurant | None, order_id: str, minor_units: int) -> dict:
    includes_preorder = item.preorder_payment_method == PaymentMethod.RAZORPAY
    restaurant_name = restaurant.name if restaurant else "Restaurant"
    return {
        "key_id": settings.razorpay_key_id,
        "order_id": order_id,
        "amount": minor_units,
        "currency": "INR",
        "name": "DineBook",
        "description": f"Reservation and preorder · {restaurant_name}"
        if includes_preorder
        else f"Reservation fee · {restaurant_name}",
        **hold_state(item),
    }


def replay_booking(db: Session, customer: User, key: str | None, payload: "ReservationCreate") -> dict | None:
    """Return the booking already created for this Idempotency-Key, if any.

    A repeated submit (double click, network retry) gets the original booking
    and, while its hold is active, the same checkout — never a second booking.
    """
    if not key:
        return None
    existing = (
        db.query(Reservation)
        .filter(Reservation.user_id == customer.id, Reservation.client_request_key == key)
        .populate_existing()
        .first()
    )
    if existing is None:
        return None
    if (
        existing.restaurant_id != payload.restaurant_id
        or existing.reservation_date != payload.reservation_date
        or existing.start_time != payload.start_time
    ):
        raise HTTPException(status_code=422, detail="This booking request key was already used for another booking.")
    result = reservation_data(existing, db, audience="customer")
    if existing.payment_method == PaymentMethod.RAZORPAY and existing.razorpay_order_id and result["hold_active"]:
        restaurant = db.get(Restaurant, existing.restaurant_id)
        result["payment_checkout"] = checkout_payload(
            existing, restaurant, existing.razorpay_order_id, razorpay.to_minor_units(online_payment_total(existing))
        )
    return result


def is_table_overlap_violation(exc: IntegrityError) -> bool:
    return "ex_reservation_tables_no_overlap" in str(getattr(exc, "orig", exc))


def _reservation_payload(
    item: Reservation,
    customer: User | None,
    restaurant: Restaurant | None,
    assignments: list[ReservationTable],
    food_orders: list[FoodOrder],
) -> dict:
    preorder_payment_method = item.preorder_payment_method
    preorder_payment_status = item.preorder_payment_status
    if item.fulfillment_type == ReservationFulfillmentType.PREORDER and preorder_payment_status is None:
        legacy_paid = item.payment_method == PaymentMethod.WALLET and item.payment_status == PaymentStatus.PAID
        preorder_payment_method = PaymentMethod.WALLET if legacy_paid else PaymentMethod.PAY_AT_DESK
        preorder_payment_status = PaymentStatus.PAID if legacy_paid else PaymentStatus.PENDING
    return {
        "id": str(item.id),
        "reservation_code": f"RES-{item.id.hex[:8].upper()}",
        "restaurant_id": str(item.restaurant_id),
        "restaurant_name": restaurant.name if restaurant else "Restaurant",
        "restaurant_location": ", ".join(part for part in (restaurant.city, restaurant.state) if part)
        if restaurant
        else None,
        "restaurant_address": restaurant.address if restaurant else None,
        "restaurant_email": restaurant.email if restaurant else None,
        "restaurant_phone": restaurant.phone if restaurant else None,
        "customer_name": customer.name if customer else "Customer",
        "customer_email": customer.email if customer else None,
        "customer_avatar_url": customer.avatar_url if customer else None,
        # Preserve the display label while exposing an unambiguous value for
        # calendar state, filters, and API requests.
        "reservation_date": item.reservation_date.strftime("%d %B %Y"),
        "reservation_date_iso": item.reservation_date.isoformat(),
        "start_time": item.start_time.strftime("%H:%M"),
        "end_time": item.end_time.strftime("%H:%M"),
        "number_of_guests": item.number_of_guests,
        "status": item.status,
        "created_at": item.created_at.strftime("%d %B %Y") if item.created_at else None,
        "checked_in_at": item.checked_in_at.strftime("%d %B %Y") if item.checked_in_at else None,
        "completed_at": item.completed_at.strftime("%d %B %Y") if item.completed_at else None,
        # Preserve legacy date labels while exposing full instants for customer
        # timezone/clock preferences. Calendar reservation_date stays unchanged.
        "timestamps": {
            field: getattr(item, field).isoformat() if getattr(item, field) else None
            for field in ("created_at", "checked_in_at", "completed_at")
        },
        "status_reason": item.status_reason,
        "payment_status": item.payment_status,
        # Hold state from the server clock: clients derive their countdown from
        # hold_expires_at and server_now (offset-corrected), never a local timer.
        **hold_state(item),
        "fee_amount": float(item.fee_amount),
        "base_fee_amount": float(
            item.base_fee_amount if item.base_fee_amount is not None else item.fee_amount - (item.extra_fee_amount or 0)
        ),
        "extra_hour_rate": float(item.extra_hour_rate or 0),
        "extra_hours": item.extra_hours or 0,
        "extra_fee_amount": float(item.extra_fee_amount or 0),
        "fee_before_discount": float(
            item.fee_before_discount if item.fee_before_discount is not None else item.fee_amount
        ),
        "campaign_id": str(item.campaign_id) if item.campaign_id else None,
        "campaign_code": item.campaign_code,
        "campaign_title": item.campaign_title,
        "campaign_discount_amount": float(item.campaign_discount_amount or 0),
        "razorpay_order_id": item.razorpay_order_id,
        "razorpay_payment_id": item.razorpay_payment_id,
        "preorder_payment_method": preorder_payment_method,
        "preorder_payment_status": preorder_payment_status,
        "preorder_due_at_desk": float(item.preorder_total or 0)
        if item.fulfillment_type == ReservationFulfillmentType.PREORDER
        and preorder_payment_method == PaymentMethod.PAY_AT_DESK
        and preorder_payment_status == PaymentStatus.PENDING
        else 0,
        "fulfillment_type": item.fulfillment_type,
        "payment_method": item.payment_method,
        "preorder_items": item.preorder_items or [],
        "preorder_total": float(item.preorder_total or 0),
        "preorder_discount": float(item.preorder_discount or 0),
        "preorder_offer_code": item.preorder_offer_code,
        "preorder_applied_offers": applied_offer_totals(
            item.preorder_items or [],
            item.preorder_offer_id,
            item.preorder_offer_code,
            item.preorder_discount,
        ),
        "preorder_tax_percent": float(item.preorder_tax_percent or 0),
        "preorder_tax_amount": float(item.preorder_tax_amount or 0),
        "special_request": item.special_request,
        "food_orders": [
            {
                "id": str(order.id),
                # Orders in a reservation journey are told apart by type, not by a code:
                # the reservation's booking reference (DBR) identifies them all.
                "is_preorder": order.idempotency_key == preorder_order_key(item.id),
                "order_source": "PREORDER" if order.idempotency_key == preorder_order_key(item.id) else "RESERVATION",
                "status": order.status,
                "status_reason": order.status_reason,
                "payment_status": order.payment_status,
                "subtotal": float(order.subtotal),
                "discount_amount": float(order.discount_amount or 0),
                "tax_percent": float(order.tax_percent or 0),
                "tax_amount": float(order.tax_amount or 0),
                "total": float(order.total),
                "items": order.items or [],
                "accepted_at": order.accepted_at.strftime("%d %B %Y") if order.accepted_at else None,
                "preparation_started_at": order.preparation_started_at.strftime("%d %B %Y")
                if order.preparation_started_at
                else None,
                "ready_at": order.ready_at.strftime("%d %B %Y") if order.ready_at else None,
                "completed_at": order.completed_at.strftime("%d %B %Y") if order.completed_at else None,
                "created_at": order.created_at.strftime("%d %B %Y") if order.created_at else None,
                "timestamps": {
                    field: getattr(order, field).isoformat() if getattr(order, field) else None
                    for field in ("created_at", "accepted_at", "preparation_started_at", "ready_at", "completed_at")
                },
            }
            for order in food_orders
        ],
        **allocation_fields(item),
        "tables": [
            {
                "id": str(a.table.id),
                "table_number": a.table.table_number,
                "capacity": a.table.capacity,
                "reservation_fee": float(a.table.reservation_fee),
                "floor_id": str(a.table.floor_id),
                "floor_name": a.table.floor.floor_name,
            }
            for a in assignments
        ],
    }


def allocation_fields(item: Reservation) -> dict:
    """Customer-facing allocation vocabulary (Table Confirmed / Flexi Seating)."""
    flexi = item.allocation_type == AllocationType.FLEXI.value
    return {
        "allocation_type": item.allocation_type or AllocationType.TABLE.value,
        "allocation_label": "Flexi Seating" if flexi else "Table Confirmed",
        "seating_status": ("ASSIGNED" if item.seating_assigned_at else "PENDING_ASSIGNMENT") if flexi else "ASSIGNED",
        "seating_assigned_at": item.seating_assigned_at.isoformat() if item.seating_assigned_at else None,
        "queue_entry_id": str(item.queue_entry_id) if item.queue_entry_id else None,
    }


def reservation_code_prefix(value: str) -> str | None:
    """Normalize an ID prefix or customer-facing ``RES-…`` reservation code."""
    normalized = value.strip().lower()
    if normalized.startswith("res-"):
        normalized = normalized[4:]
    normalized = normalized.replace("-", "")
    if len(normalized) >= 6 and all(char in "0123456789abcdef" for char in normalized):
        return normalized
    return None


def order_code_prefix(value: str) -> str | None:
    """Normalize an order code displayed as ``ORD-…`` or ``#…``."""
    normalized = value.strip().lower()
    if normalized.startswith("ord-"):
        normalized = normalized[4:]
    elif normalized.startswith("#"):
        normalized = normalized[1:]
    else:
        return None
    normalized = normalized.replace("-", "")
    if len(normalized) >= 6 and all(char in "0123456789abcdef" for char in normalized):
        return normalized
    return None


def overlapping(db: Session, table_id: uuid.UUID, day: date, start: time, end: time) -> bool:
    table = db.get(DiningTable, table_id)
    return table is not None and table_statuses(db, [table], day, start, end)[table_id] != "available"


def within_operating_hours(db: Session, restaurant_id: uuid.UUID, day: date, start: time, end: time) -> bool:
    starts = start.hour * 60 + start.minute
    ends = end.hour * 60 + end.minute
    if ends < starts:
        ends += 24 * 60
    periods, _ = effective_periods(db, restaurant_id, day)
    for period in periods:
        opens = time.fromisoformat(period["opens"])
        closes = time.fromisoformat(period["closes"])
        opening = opens.hour * 60 + opens.minute
        closing = closes.hour * 60 + closes.minute
        if closing <= opening:
            closing += 24 * 60
        if opening <= starts and ends <= closing and (starts - opening) % 30 == 0:
            return True
    return False


def suitable_table_groups(
    db: Session,
    restaurant_id: uuid.UUID,
    day: date,
    start: time,
    guests: int,
    lock: bool = False,
    duration_minutes: int = 90,
) -> list[tuple[DiningTable, ...]]:
    end = (datetime.combine(day, start) + timedelta(minutes=duration_minutes)).time()

    query = (
        db.query(DiningTable)
        .join(
            RestaurantFloor,
            DiningTable.floor_id == RestaurantFloor.id,
        )
        .filter(
            DiningTable.restaurant_id == restaurant_id,
            DiningTable.status.in_(("available", "occupied", "reserved")),
            RestaurantFloor.is_active.is_(True),
        )
        .order_by(DiningTable.id)
    )

    if lock:
        query = query.with_for_update(of=DiningTable)

    tables = query.all()
    statuses = table_statuses(db, tables, day, start, end)

    available_tables = [table for table in tables if statuses[table.id] == "available"]

    if sum(table.capacity for table in available_tables) < guests:
        return []

    return [(table,) for table in available_tables]


def table_group_data(group: tuple[DiningTable, ...], duration_minutes: int = 90) -> dict:
    floor_names = list(dict.fromkeys(table.floor.floor_name for table in group))
    table_types = [getattr(table.table_type, "value", table.table_type) for table in group]
    fee_quote = reservation_fee_quote(group, duration_minutes)
    return {
        "id": ",".join(str(table.id) for table in group),
        "table_ids": [str(table.id) for table in group],
        "table_number": " + ".join(table.table_number for table in group),
        "floor_name": " / ".join(floor_names),
        "capacity": sum(table.capacity for table in group),
        "table_type": " + ".join(table_types),
        "reservation_fee": float(fee_quote["base_fee_amount"]),
        **{key: float(value) if isinstance(value, Decimal) else value for key, value in fee_quote.items()},
        "floor_id": str(group[0].floor_id),
    }


def floor_layout_data(
    db: Session,
    restaurant_id: uuid.UUID,
    day: date,
    start: time,
    duration_minutes: int = 90,
    *,
    tables: list[DiningTable] | None = None,
    statuses: dict[uuid.UUID, str] | None = None,
) -> list[dict]:
    """Return every non-inactive table with its matrix position and status for a slot.

    Callers that already loaded ``tables``/``statuses`` for the slot pass them in
    so the floor plan is queried once per request.
    """
    if tables is None:
        tables = load_layout_tables(db, restaurant_id)
    if statuses is None:
        statuses = slot_statuses(db, tables, day, start, duration_minutes)
    positions = floor_table_positions(tables)
    return [
        {
            **table_group_data((table,), duration_minutes),
            "grid_row": positions[table.id][0],
            "grid_col": positions[table.id][1],
            "status": statuses[table.id],
            "zone_id": str(table.zone_id) if table.zone_id else None,
            "zone_name": table.zone.name if table.zone else None,
            "layout_source": "configured" if table.grid_row is not None and table.grid_col is not None else "automatic",
        }
        for table in tables
    ]


def customer_statuses(tables: list[DiningTable], statuses: dict, policy: PolicyView) -> dict:
    """Statuses for the customer floor plan: free tables held for Flexi Seating are not selectable."""
    return {
        table.id: (
            FLEXI_HELD_STATUS
            if statuses.get(table.id) == "available" and not is_public(table, policy)
            else statuses.get(table.id, table.status)
        )
        for table in tables
    }


def candidate_start_times(db: Session, restaurant_id: uuid.UUID, day: date, duration_minutes: int) -> list[time]:
    """30-minute start times on ``day`` whose stay fits inside an operating period."""
    periods, _ = effective_periods(db, restaurant_id, day)
    starts: list[time] = []
    for period in periods:
        opens = time.fromisoformat(period["opens"])
        closes = time.fromisoformat(period["closes"])
        opening = opens.hour * 60 + opens.minute
        closing = closes.hour * 60 + closes.minute
        if closing <= opening:
            closing += 24 * 60
        for minute in range(opening, closing - duration_minutes + 1, 30):
            if minute < 24 * 60:
                starts.append(time(minute // 60, minute % 60))
    return starts


@customer_router.get("/availability")
def availability(
    restaurant_id: uuid.UUID,
    reservation_date: date,
    start_time: time,
    number_of_guests: int = Query(ge=1, le=16),
    db: Session = Depends(get_db),
    duration_minutes: Annotated[int, Query(ge=30, le=720)] = 90,
) -> dict:
    try:
        ReservationCreate.local_booking_slot(start_time)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    restaurant = (
        db.query(Restaurant)
        .filter(Restaurant.id == restaurant_id, Restaurant.status == RestaurantStatus.APPROVED)
        .first()
    )
    if restaurant is None:
        raise HTTPException(status_code=404, detail="Restaurant not found.")
    end = (datetime.combine(reservation_date, start_time) + timedelta(minutes=duration_minutes)).time()
    if reservation_date <= datetime.now(RESTAURANT_TIMEZONE).date():
        return {
            "restaurant_id": str(restaurant_id),
            "reservation_date": reservation_date.strftime("%d %B %Y"),
            "start_time": start_time.strftime("%H:%M"),
            "end_time": end.strftime("%H:%M"),
            "available": False,
            "tables": [],
            "reason": "Reservations must be made at least one day in advance.",
        }
    if not within_operating_hours(db, restaurant_id, reservation_date, start_time, end):
        return {
            "restaurant_id": str(restaurant_id),
            "reservation_date": reservation_date.strftime("%d %B %Y"),
            "start_time": start_time.strftime("%H:%M"),
            "end_time": end.strftime("%H:%M"),
            "available": False,
            "tables": [],
            "reason": "The restaurant is closed or this time is outside its operating hours.",
        }

    # One table query and one reservation query serve the flag, the floor plan
    # and the recommendations. Recommendations are advisory: booking re-locks
    # and re-validates the chosen tables.
    layout_tables = load_layout_tables(db, restaurant_id)
    raw_statuses = slot_statuses(db, layout_tables, reservation_date, start_time, duration_minutes)
    seating_policy = load_policy(db, restaurant_id)
    statuses = customer_statuses(layout_tables, raw_statuses, seating_policy)
    allocation = allocation_summary(
        db,
        restaurant_id,
        slot_window(reservation_date, start_time, duration_minutes),
        duration_minutes,
        number_of_guests,
        tables=layout_tables,
        statuses=raw_statuses,
        candidate_starts=candidate_start_times(db, restaurant_id, reservation_date, duration_minutes),
        policy=seating_policy,
    )

    return {
        "restaurant_id": str(restaurant_id),
        "reservation_date": reservation_date.strftime("%d %B %Y"),
        "start_time": start_time.strftime("%H:%M"),
        "end_time": end.strftime("%H:%M"),
        "available": has_enough_free_seats(layout_tables, statuses, number_of_guests),
        "tables": floor_layout_data(
            db,
            restaurant_id,
            reservation_date,
            start_time,
            duration_minutes,
            tables=layout_tables,
            statuses=statuses,
        ),
        "requested_guests": number_of_guests,
        "recommendations": recommend_for_slot(layout_tables, statuses, number_of_guests),
        # Allocation engine outcome: TABLE_CONFIRMED / FLEXI_SEATING / TABLE_QUEUE / FULLY_BOOKED.
        "allocation": allocation,
    }


@customer_router.get("/time-slots")
def reservation_time_slots(
    restaurant_id: uuid.UUID,
    reservation_date: date,
    number_of_guests: int = Query(ge=1, le=16),
    db: Session = Depends(get_db),
    duration_minutes: Annotated[int, Query(ge=30, le=720)] = 90,
) -> dict:
    """Return bookable 30-minute start times for a date and party size."""
    restaurant = (
        db.query(Restaurant)
        .filter(Restaurant.id == restaurant_id, Restaurant.status == RestaurantStatus.APPROVED)
        .first()
    )
    if restaurant is None:
        raise HTTPException(status_code=404, detail="Restaurant not found.")
    operating_periods, _ = effective_periods(db, restaurant_id, reservation_date)
    slots = []
    # Load the floor plan once; only the per-slot booking overlap is re-queried.
    layout_tables = load_layout_tables(db, restaurant_id) if operating_periods else []
    seating_policy = load_policy(db, restaurant_id)
    if operating_periods:
        now = datetime.now(RESTAURANT_TIMEZONE)
        for period in operating_periods:
            opening_time = time.fromisoformat(period["opens"])
            closing_time = time.fromisoformat(period["closes"])
            opening = opening_time.hour * 60 + opening_time.minute
            closing = closing_time.hour * 60 + closing_time.minute
            if closing <= opening:
                closing += 24 * 60
            for start_minute in range(opening, closing, 30):
                end_minute = start_minute + duration_minutes
                if end_minute > closing:
                    break
                slot_day = reservation_date + timedelta(days=start_minute // (24 * 60))
                minute_of_day = start_minute % (24 * 60)
                start = time(minute_of_day // 60, minute_of_day % 60)
                if slot_day <= now.date() or (slot_day == now.date() and start <= now.replace(tzinfo=None).time()):
                    continue

                statuses = customer_statuses(
                    layout_tables,
                    slot_statuses(db, layout_tables, reservation_date, start, duration_minutes),
                    seating_policy,
                )

                slots.append(
                    {
                        "time": start.strftime("%H:%M"),
                        "end_time": (
                            datetime.combine(reservation_date, start) + timedelta(minutes=duration_minutes)
                        ).strftime("%H:%M"),
                        "duration_minutes": duration_minutes,
                        "available": has_enough_free_seats(layout_tables, statuses, number_of_guests),
                        "tables": floor_layout_data(
                            db,
                            restaurant_id,
                            reservation_date,
                            start,
                            duration_minutes,
                            tables=layout_tables,
                            statuses=statuses,
                        ),
                    }
                )
    return {
        "restaurant_id": str(restaurant_id),
        "reservation_date": reservation_date.strftime("%d %B %Y"),
        "slots": slots,
    }


def select_preorder_offers(
    db: Session, restaurant_id: uuid.UUID, priced_variants: list, customer_id: uuid.UUID
) -> CartOfferPricing:
    """Select the winning offer for each preorder line, matching cart checkout."""
    candidates = (
        db.query(FoodOrderOffer)
        .filter(
            FoodOrderOffer.restaurant_id == restaurant_id,
            FoodOrderOffer.application_mode == OfferApplicationMode.AUTOMATIC,
            FoodOrderOffer.is_active.is_(True),
        )
        .order_by(FoodOrderOffer.id)
        .all()
    )
    pricing = CartOfferPricing()
    line_totals = {
        variant.id: (Decimal(str(variant.price)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) * quantity).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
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
        base = sum(eligible_lines.values(), Decimal("0.00")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if (
            offer.starts_at
            and (offer.starts_at.replace(tzinfo=timezone.utc) if offer.starts_at.tzinfo is None else offer.starts_at)
            > now
        ):
            continue
        if (
            offer.ends_at
            and (offer.ends_at.replace(tzinfo=timezone.utc) if offer.ends_at.tzinfo is None else offer.ends_at) < now
        ):
            continue
        if offer.max_uses is not None and offer.uses >= offer.max_uses:
            continue
        if offer.per_customer_limit is not None:
            redeemed = (
                db.query(OfferRedemption.id)
                .filter(
                    OfferRedemption.offer_id == offer.id,
                    OfferRedemption.customer_id == customer_id,
                    OfferRedemption.status == OfferRedemptionStatus.APPLIED,
                )
                .count()
            )
            held_reservations = (
                db.query(Reservation.id)
                .filter(
                    Reservation.preorder_offer_id == offer.id,
                    Reservation.user_id == customer_id,
                    Reservation.status.in_(BLOCKING_RESERVATION_STATUSES),
                )
                .count()
            )
            if redeemed + held_reservations >= offer.per_customer_limit:
                continue
        if base <= 0 or base < Decimal(str(offer.minimum_subtotal)):
            continue
        if offer.discount_type == OfferDiscountType.PERCENTAGE:
            discount = base * Decimal(str(offer.discount_percent)) / Decimal("100")
            if offer.max_discount is not None:
                discount = min(discount, Decimal(str(offer.max_discount)))
        else:
            discount = Decimal(str(offer.discount_percent))
        discount = min(discount, base).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        for variant_id, amount in allocate_discount(discount, eligible_lines).items():
            previous = pricing.line_offers.get(variant_id)
            if amount > 0 and (previous is None or amount > previous[1]):
                pricing.line_offers[variant_id] = (offer, amount)
    pricing.eligible_subtotal = sum(
        (line_totals[key] for key in pricing.line_offers),
        Decimal("0.00"),
    )
    return pricing


@customer_router.post("", status_code=status.HTTP_201_CREATED)
def create_reservation(
    payload: ReservationCreate,
    background_tasks: BackgroundTasks,
    response: Response,
    customer: User = Depends(current_customer),
    db: Session = Depends(get_db),
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", pattern=IDEMPOTENCY_KEY_PATTERN)] = None,
) -> dict:
    replayed = replay_booking(db, customer, idempotency_key, payload)
    if replayed is not None:
        response.status_code = status.HTTP_200_OK
        response.headers["Idempotent-Replayed"] = "true"
        return replayed
    now_utc = datetime.now(timezone.utc)
    now = now_utc.astimezone(RESTAURANT_TIMEZONE)
    retry_at = no_show_cooldown_until(db, customer.id)
    if retry_at and retry_at > now_utc:
        retry_at_local = retry_at.astimezone(RESTAURANT_TIMEZONE)
        raise HTTPException(
            status_code=409,
            detail=(
                "You cannot make another reservation for 30 minutes after "
                f"a no-show. Please try again after "
                f"{retry_at_local.strftime('%d %b %Y at %I:%M %p')} IST."
            ),
        )
    if payload.reservation_date <= now.date():
        raise HTTPException(status_code=422, detail="Reservations must be made at least one day in advance.")
    restaurant = (
        db.query(Restaurant)
        .filter(Restaurant.id == payload.restaurant_id, Restaurant.status == RestaurantStatus.APPROVED)
        .first()
    )
    if restaurant is None:
        raise HTTPException(status_code=404, detail="Restaurant not found.")
    end = (
        datetime.combine(payload.reservation_date, payload.start_time) + timedelta(minutes=payload.duration_minutes)
    ).time()
    if not within_operating_hours(db, restaurant.id, payload.reservation_date, payload.start_time, end):
        raise HTTPException(
            status_code=409, detail="The restaurant is closed or this time is outside its operating hours."
        )
    if payload.fulfillment_type == ReservationFulfillmentType.PREORDER and not payload.preorder_items:
        raise HTTPException(status_code=422, detail="Add at least one menu item to your preorder.")
    if payload.fulfillment_type == ReservationFulfillmentType.TABLE_ONLY and payload.preorder_items:
        raise HTTPException(status_code=422, detail="Menu items can only be added to a preorder reservation.")
    if payload.fulfillment_type == ReservationFulfillmentType.TABLE_ONLY and payload.offer_code:
        raise HTTPException(status_code=422, detail="Offers can only be applied to a preorder.")
    preorder_method = resolve_preorder_payment_method(
        payload.fulfillment_type, payload.preorder_payment_method, payload.payment_method
    )
    preorder_snapshot = []
    preorder_subtotal = Decimal("0.00")
    preorder_discount = Decimal("0.00")
    preorder_offer = None
    preorder_offer_code = None
    preorder_priced_variants = []
    if payload.preorder_items:
        variant_ids = [entry.variant_id for entry in payload.preorder_items]
        if len(set(variant_ids)) != len(variant_ids):
            raise HTTPException(status_code=422, detail="Each menu option can only appear once in the preorder.")
        variants = (
            db.query(FoodVariant)
            .join(Food, FoodVariant.food_id == Food.id)
            .join(Category, Food.category_id == Category.id)
            .filter(
                FoodVariant.id.in_(variant_ids),
                Food.restaurant_id == restaurant.id,
                Food.is_available.is_(True),
                Food.deleted_at.is_(None),
                FoodVariant.is_available.is_(True),
                FoodVariant.deleted_at.is_(None),
                Category.is_active.is_(True),
                Category.deleted_at.is_(None),
            )
            .all()
        )
        variants_by_id = {variant.id: variant for variant in variants}
        if len(variants_by_id) != len(variant_ids):
            raise HTTPException(status_code=409, detail="One or more selected menu options are no longer available.")
        for entry in payload.preorder_items:
            variant = variants_by_id[entry.variant_id]
            food = variant.food
            preorder_priced_variants.append((variant, entry.quantity))
            unit_price = Decimal(variant.price).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            line_total = (unit_price * entry.quantity).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            preorder_subtotal += line_total
            preorder_snapshot.append(
                {
                    "variant_id": str(variant.id),
                    "food_name": food.name,
                    "description": food.description,
                    "image_url": food.image.image_url if food.image else None,
                    "variant_name": variant.name,
                    "quantity": entry.quantity,
                    "unit_price": float(unit_price),
                    "line_total": float(line_total),
                }
            )
    preorder_subtotal = preorder_subtotal.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if payload.offer_code:
        preorder_offer = (
            db.query(FoodOrderOffer)
            .filter(
                FoodOrderOffer.restaurant_id == restaurant.id,
                func.upper(FoodOrderOffer.code) == payload.offer_code.strip().upper(),
            )
            .with_for_update()
            .first()
        )
        if preorder_offer is None:
            raise HTTPException(status_code=422, detail="Offer code was not found.")
        if not preorder_offer.is_active:
            raise HTTPException(status_code=422, detail="Offer is inactive.")
        now_utc = datetime.now(timezone.utc)
        starts_at = (
            preorder_offer.starts_at.replace(tzinfo=timezone.utc)
            if preorder_offer.starts_at and preorder_offer.starts_at.tzinfo is None
            else preorder_offer.starts_at
        )
        ends_at = (
            preorder_offer.ends_at.replace(tzinfo=timezone.utc)
            if preorder_offer.ends_at and preorder_offer.ends_at.tzinfo is None
            else preorder_offer.ends_at
        )
        if starts_at and starts_at > now_utc:
            raise HTTPException(status_code=422, detail="Offer is not active yet.")
        if ends_at and ends_at < now_utc:
            raise HTTPException(status_code=422, detail="Offer has expired.")
        if preorder_offer.max_uses is not None and preorder_offer.uses >= preorder_offer.max_uses:
            raise HTTPException(status_code=422, detail="Offer has been fully redeemed.")
        customer_uses = (
            db.query(OfferRedemption.id)
            .filter(
                OfferRedemption.offer_id == preorder_offer.id,
                OfferRedemption.customer_id == customer.id,
                OfferRedemption.status == OfferRedemptionStatus.APPLIED,
            )
            .count()
        )
        customer_claim_ids = [
            reservation_id
            for (reservation_id,) in db.query(Reservation.id)
            .filter(
                Reservation.preorder_offer_id == preorder_offer.id,
                Reservation.user_id == customer.id,
                Reservation.status.in_(BLOCKING_RESERVATION_STATUSES),
            )
            .all()
        ]
        customer_claims = sum(
            1
            for claim_id in customer_claim_ids
            if not db.query(FoodOrder.id)
            .filter(
                FoodOrder.idempotency_key == uuid.uuid5(PREORDER_ORDER_NAMESPACE, str(claim_id)),
            )
            .first()
        )
        if (
            preorder_offer.per_customer_limit is not None
            and customer_uses + customer_claims >= preorder_offer.per_customer_limit
        ):
            raise HTTPException(status_code=422, detail="You have reached the redemption limit.")
        eligible_subtotal = Decimal("0.00")
        for entry in preorder_snapshot:
            variant = variants_by_id[uuid.UUID(entry["variant_id"])]
            matches = (
                preorder_offer.applicability == OfferApplicability.RESTAURANT
                or (
                    preorder_offer.applicability == OfferApplicability.ITEMS
                    and str(variant.food.id) in preorder_offer.eligible_food_ids
                )
                or (
                    preorder_offer.applicability == OfferApplicability.CATEGORIES
                    and str(variant.food.category_id) in preorder_offer.eligible_category_ids
                )
            )
            if matches:
                eligible_subtotal += Decimal(str(entry["line_total"]))
        eligible_subtotal = eligible_subtotal.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if eligible_subtotal <= 0:
            raise HTTPException(status_code=422, detail="This offer does not apply to the selected items.")
        if eligible_subtotal < Decimal(preorder_offer.minimum_subtotal):
            raise HTTPException(status_code=422, detail="Eligible items do not meet the minimum subtotal.")
        if preorder_offer.discount_type == OfferDiscountType.PERCENTAGE:
            preorder_discount = (
                eligible_subtotal * Decimal(preorder_offer.discount_percent) / Decimal("100")
            ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if preorder_offer.max_discount is not None:
                preorder_discount = min(preorder_discount, Decimal(preorder_offer.max_discount))
        else:
            preorder_discount = min(eligible_subtotal, Decimal(preorder_offer.discount_percent))
        preorder_discount = min(preorder_discount, eligible_subtotal).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        preorder_offer.uses += 1  # Claim the limited redemption while the preorder is held by this reservation.
        eligible_lines = {}
        for entry in preorder_snapshot:
            variant = variants_by_id[uuid.UUID(entry["variant_id"])]
            if (
                preorder_offer.applicability == OfferApplicability.RESTAURANT
                or (
                    preorder_offer.applicability == OfferApplicability.ITEMS
                    and str(variant.food_id) in preorder_offer.eligible_food_ids
                )
                or (
                    preorder_offer.applicability == OfferApplicability.CATEGORIES
                    and str(variant.food.category_id) in preorder_offer.eligible_category_ids
                )
            ):
                eligible_lines[uuid.UUID(entry["variant_id"])] = Decimal(str(entry["line_total"]))
        allocations = allocate_discount(preorder_discount, eligible_lines)
        for entry in preorder_snapshot:
            amount = allocations.get(uuid.UUID(entry["variant_id"]), Decimal("0.00"))
            if amount > 0:
                entry["applied_offer"] = offer_snapshot(preorder_offer)
                entry["discount_amount"] = float(amount)
                entry["discounted_line_total"] = float(Decimal(str(entry["line_total"])) - amount)
        preorder_offer_code = preorder_offer.code
    elif preorder_priced_variants:
        pricing = select_preorder_offers(db, restaurant.id, preorder_priced_variants, customer.id)
        preorder_discount = pricing.discount_amount
        winning_offers = pricing.offers
        if len(winning_offers) == 1:
            preorder_offer = winning_offers[0]
            preorder_offer_code = preorder_offer.code
        elif winning_offers:
            preorder_offer = max(
                winning_offers,
                key=lambda offer: sum(
                    amount
                    for winning_offer, amount in pricing.line_offers.values()
                    if str(winning_offer.id) == str(offer.id)
                ),
            )
            preorder_offer_code = "Automatic offers"
        else:
            preorder_offer_code = None
        if preorder_offer:
            preorder_offer_code = preorder_offer_code or preorder_offer.code
        for entry in preorder_snapshot:
            discount_entry = pricing.item_discounts.get(entry["variant_id"])
            if discount_entry:
                entry["applied_offer"] = discount_entry["applied_offer"]
                entry["discount_amount"] = discount_entry["discount_amount"]
                entry["discounted_line_total"] = float(
                    Decimal(str(entry["line_total"])) - Decimal(str(discount_entry["discount_amount"]))
                )
        for offer in winning_offers:
            offer.uses += 1
    preorder_taxable_total = (preorder_subtotal - preorder_discount).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    preorder_tax_percent = Decimal(settings.order_tax_percent).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    preorder_tax_amount = (preorder_taxable_total * preorder_tax_percent / Decimal("100")).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    preorder_total = (preorder_taxable_total + preorder_tax_amount).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    booking_campaign = None
    if payload.campaign_id is not None or (payload.campaign_code or "").strip():
        # Locked after the food-offer row and before the tables, matching the
        # documented lock order, so redemption limits are claimed atomically.
        booking_campaign = resolve_booking_campaign(
            db,
            restaurant_id=restaurant.id,
            customer_id=customer.id,
            campaign_id=payload.campaign_id,
            campaign_code=payload.campaign_code,
            lock=True,
        )
    try:
        requested_table_ids = payload.table_ids or ([payload.table_id] if payload.table_id else [])
        allocation_type = AllocationType.TABLE.value
        if payload.allocation_mode == "AUTO":
            # Locked after the campaign and before the tables (documented lock order).
            seating_policy = PolicyView.of(lock_policy(db, restaurant.id))
            allocation = allocate_tables_locked(
                db,
                restaurant.id,
                slot_window(payload.reservation_date, payload.start_time, payload.duration_minutes),
                payload.duration_minutes,
                payload.number_of_guests,
                seating_policy,
            )
            if allocation is None:
                db.rollback()
                raise HTTPException(status_code=409, detail={"code": "FULLY_BOOKED", "message": FULLY_BOOKED_MESSAGE})
            requested_table_ids = [table.id for table in allocation.tables]
            allocation_type = allocation.allocation_type
        else:
            seating_policy = load_policy(db, restaurant.id)

        if not requested_table_ids or len(set(requested_table_ids)) != len(requested_table_ids):
            raise HTTPException(
                status_code=422,
                detail="Select each table only once.",
            )

        # Lock only the requested tables (in id order), then re-read availability:
        # a concurrent booking of the same table waits here and then sees ours.
        # All requested tables are validated before anything is written, so a
        # request either holds every table or none (no partial holds).
        available_by_id = lock_tables(db, restaurant.id, requested_table_ids)
        if allocation_type == AllocationType.TABLE.value and any(
            not is_public(table, seating_policy) for table in available_by_id.values()
        ):
            db.rollback()
            raise HTTPException(
                status_code=409,
                detail="A selected table is held by the restaurant for Flexi Seating. Choose another table.",
            )
        release_lapsed_holds(db, available_by_id.keys())
        slot = Reservation(
            id=uuid.uuid4(), reservation_date=payload.reservation_date, start_time=payload.start_time, end_time=end
        )
        if unavailable_table_ids(db, slot, available_by_id, requested_table_ids):
            db.rollback()
            replayed = replay_booking(db, customer, idempotency_key, payload)
            if replayed is not None:  # the same request committed while we waited for the lock
                response.status_code = status.HTTP_200_OK
                response.headers["Idempotent-Replayed"] = "true"
                return replayed
            raise HTTPException(status_code=409, detail=TABLE_TAKEN_DETAIL)

        selected_group = tuple(available_by_id[table_id] for table_id in requested_table_ids)
        selected_capacity = sum(table.capacity for table in selected_group)

        if selected_capacity < payload.number_of_guests:
            missing_seats = payload.number_of_guests - selected_capacity
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Select more tables to seat all "
                    f"{payload.number_of_guests} guests. "
                    f"{missing_seats} more seats needed."
                ),
            )

        # Always calculate the charge on the server.
        fee_quote = reservation_fee_quote(selected_group, payload.duration_minutes)
        fee_amount = fee_quote["fee_amount"]
        if payload.expected_fee_amount is not None and payload.expected_fee_amount != fee_amount:
            db.rollback()
            raise HTTPException(
                status_code=409,
                detail="The reservation price changed. Refresh availability and review the new total before paying.",
            )
        applied_campaign = apply_campaign_to_fee(booking_campaign, fee_amount) if booking_campaign else None
        if applied_campaign is not None:
            # fee_amount is what the customer is charged; every payment, refund and
            # ledger path below keeps reading it, so they all see the discounted fee.
            fee_amount = applied_campaign.fee_after_discount
            online_total = fee_amount + (
                preorder_total if preorder_method == PaymentMethod.RAZORPAY else Decimal("0.00")
            )
            if payload.payment_method == PaymentMethod.RAZORPAY and online_total < Decimal("1.00"):
                db.rollback()
                raise HTTPException(
                    status_code=422,
                    detail="This offer covers the full booking fee. Choose DineBook wallet to confirm it.",
                )
        wallet_preorder_amount = preorder_total if preorder_method == PaymentMethod.WALLET else Decimal("0.00")
        wallet_debit_amount = wallet_preorder_amount + (
            fee_amount if payload.payment_method == PaymentMethod.WALLET else Decimal("0.00")
        )
        wallet_account = None
        if wallet_debit_amount > 0:
            wallet_account = (
                db.query(WalletAccount).filter(WalletAccount.user_id == customer.id).with_for_update().first()
            )
            if wallet_account is None or Decimal(wallet_account.balance) < wallet_debit_amount:
                db.rollback()
                raise HTTPException(
                    status_code=409,
                    detail="Your wallet balance must cover the wallet payments selected for this booking.",
                )
            wallet_account.balance = Decimal(wallet_account.balance) - wallet_debit_amount
        item = Reservation(
            user_id=customer.id,
            restaurant_id=restaurant.id,
            reservation_date=payload.reservation_date,
            start_time=payload.start_time,
            end_time=end,
            number_of_guests=payload.number_of_guests,
            special_request=payload.special_request,
            status=ReservationStatus.CONFIRMED
            if payload.payment_method == PaymentMethod.WALLET
            else ReservationStatus.PENDING_PAYMENT,
            payment_status=PaymentStatus.PAID
            if payload.payment_method == PaymentMethod.WALLET
            else PaymentStatus.PENDING,
            hold_expires_at=(
                datetime.now(timezone.utc) + timedelta(minutes=settings.reservation_hold_minutes)
                if payload.payment_method == PaymentMethod.RAZORPAY
                else None
            ),
            paid_at=datetime.now(timezone.utc) if payload.payment_method == PaymentMethod.WALLET else None,
            preorder_payment_status=(
                PaymentStatus.PAID if preorder_method == PaymentMethod.WALLET else PaymentStatus.PENDING
            )
            if preorder_method
            else None,
            preorder_paid_at=datetime.now(timezone.utc) if preorder_method == PaymentMethod.WALLET else None,
            preorder_payment_method=preorder_method,
            fulfillment_type=payload.fulfillment_type,
            payment_method=payload.payment_method,
            preorder_items=preorder_snapshot or None,
            preorder_total=preorder_total,
            preorder_discount=preorder_discount,
            preorder_tax_percent=preorder_tax_percent if preorder_snapshot else Decimal("0.00"),
            preorder_tax_amount=preorder_tax_amount if preorder_snapshot else Decimal("0.00"),
            preorder_offer_id=preorder_offer.id if preorder_offer else None,
            preorder_offer_code=preorder_offer_code,
            **{**fee_quote, "fee_amount": fee_amount},
            campaign_id=applied_campaign.campaign.id if applied_campaign else None,
            campaign_code=applied_campaign.campaign.coupon_code if applied_campaign else None,
            campaign_title=applied_campaign.campaign.title if applied_campaign else None,
            campaign_discount_amount=applied_campaign.discount_amount if applied_campaign else Decimal("0.00"),
            fee_before_discount=applied_campaign.fee_before_discount if applied_campaign else None,
            client_request_key=idempotency_key,
            allocation_type=allocation_type,
        )
        db.add(item)
        db.flush()
        record_reservation_event(db, item, actor=customer)
        db.add_all([ReservationTable(reservation_id=item.id, table_id=table.id) for table in selected_group])
        if wallet_debit_amount > 0:
            description = f"Reservation at {restaurant.name}"
            if preorder_method == PaymentMethod.WALLET:
                description += " including preorder"
            transaction = WalletTransaction(
                user_id=customer.id,
                reservation_id=item.id,
                amount=-wallet_debit_amount,
                transaction_type=WalletTransactionType.DEBIT,
                description=description,
            )
            db.add(transaction)
            db.flush()
            notify_wallet_transaction(db, transaction)
        if payload.payment_method == PaymentMethod.WALLET:
            record_restaurant_payment(
                db,
                restaurant.id,
                fee_amount,
                f"Reservation {reservation_code(item)} · DineBook wallet",
                f"customer-payment:reservation:{item.id}:fee",
            )
        if preorder_method == PaymentMethod.WALLET:
            record_restaurant_payment(
                db,
                restaurant.id,
                preorder_total,
                f"Preorder {reservation_code(item)} · DineBook wallet",
                f"customer-payment:reservation:{item.id}:preorder",
            )
        db.commit()  # releases the table, offer and wallet locks before any provider call
    except HTTPException:
        raise
    except IntegrityError as exc:
        # Final guards: the idempotency unique index and the overlap exclusion constraint.
        db.rollback()
        replayed = replay_booking(db, customer, idempotency_key, payload)
        if replayed is not None:
            response.status_code = status.HTTP_200_OK
            response.headers["Idempotent-Replayed"] = "true"
            return replayed
        if is_table_overlap_violation(exc):
            raise HTTPException(status_code=409, detail=TABLE_TAKEN_DETAIL) from exc
        raise
    except Exception:
        db.rollback()
        raise
    checkout = None
    if payload.payment_method == PaymentMethod.RAZORPAY:
        razorpay_total = fee_amount + (preorder_total if preorder_method == PaymentMethod.RAZORPAY else Decimal("0.00"))
        checkout = start_razorpay_checkout(
            db, item, customer, restaurant, razorpay_total, includes_preorder=preorder_method == PaymentMethod.RAZORPAY
        )
    db.refresh(item)
    if item.status == ReservationStatus.CONFIRMED and item.payment_status == PaymentStatus.PAID:
        background_tasks.add_task(send_reservation_confirmation_in_background, item.id)
    result = reservation_data(item, db, audience="customer")
    if checkout:
        result["payment_checkout"] = checkout
    return result


def start_razorpay_checkout(
    db: Session, item: Reservation, customer: User, restaurant: Restaurant, amount: Decimal, *, includes_preorder: bool
) -> dict:
    """Create the Razorpay order for a committed hold; expire the hold if the provider fails.

    Runs after the booking transaction committed so no row lock is held during
    the HTTP call. If the order cannot be created the hold is released at once
    (status EXPIRED) and the provider error is returned to the customer.
    """
    minor_units = razorpay.to_minor_units(amount)
    try:
        provider_order = razorpay_request(
            "POST",
            "orders",
            {
                "amount": minor_units,
                "currency": "INR",
                "receipt": f"reservation_{item.id.hex[:32]}",
                "notes": {"reservation_id": str(item.id), "customer_id": str(customer.id)},
            },
        )
        if provider_order.get("currency") != "INR" or int(provider_order.get("amount", -1)) != minor_units:
            raise HTTPException(status_code=502, detail="The provider returned an unexpected payment amount.")
    except HTTPException:
        locked = db.query(Reservation).filter(Reservation.id == item.id).populate_existing().with_for_update().one()
        locked.hold_expires_at = datetime.now(timezone.utc)
        expire_hold(db, locked)
        db.commit()
        raise
    locked = db.query(Reservation).filter(Reservation.id == item.id).populate_existing().with_for_update().one()
    locked.razorpay_order_id = provider_order["id"]
    db.commit()
    return checkout_payload(locked, restaurant, provider_order["id"], int(provider_order["amount"]))


@customer_router.get("")
def my_reservations(
    customer: User = Depends(current_customer),
    db: Session = Depends(get_db),
    page: int | None = Query(None, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    search: str = "",
    status: str = "ALL",
    restaurant_id: uuid.UUID | None = None,
    period: str = Query("ALL", pattern="^(ALL|UPCOMING|PAST)$"),
    date_from: date | None = None,
    date_to: date | None = None,
    today: date | None = None,
    sort: str = Query(
        "created-newest", pattern="^(created-newest|created-oldest|date-oldest|date-newest|fee-low|fee-high)$"
    ),
):
    query = db.query(Reservation).filter(Reservation.user_id == customer.id)
    if not isinstance(page, int):
        items = query.order_by(Reservation.reservation_date.desc(), Reservation.start_time.desc()).all()
        return reservations_data(items, db, audience="customer")
    restaurants = [
        {"id": str(row.id), "name": row.name}
        for row in db.query(Restaurant)
        .join(Reservation, Reservation.restaurant_id == Restaurant.id)
        .filter(Reservation.user_id == customer.id)
        .distinct()
        .order_by(Restaurant.name)
        .all()
    ]
    query = query.join(Restaurant, Restaurant.id == Reservation.restaurant_id)
    if restaurant_id:
        query = query.filter(Reservation.restaurant_id == restaurant_id)
    if status != "ALL":
        query = query.filter(Reservation.status == status)
    if search.strip():
        needle = f"%{search.strip()}%"
        query = query.filter(
            or_(
                cast(Reservation.id, String).ilike(needle),
                Restaurant.name.ilike(needle),
                Restaurant.city.ilike(needle),
                Restaurant.state.ilike(needle),
            )
        )
    today = today or datetime.now(RESTAURANT_TIMEZONE).date()
    if period == "UPCOMING":
        query = query.filter(Reservation.reservation_date >= today)
    elif period == "PAST":
        query = query.filter(Reservation.reservation_date < today)
    if date_from:
        query = query.filter(Reservation.reservation_date >= date_from)
    if date_to:
        query = query.filter(Reservation.reservation_date <= date_to)
    total = query.count()
    ordering = {
        "created-newest": [Reservation.created_at.desc()],
        "created-oldest": [Reservation.created_at.asc()],
        "date-oldest": [Reservation.reservation_date.asc(), Reservation.start_time.asc()],
        "date-newest": [Reservation.reservation_date.desc(), Reservation.start_time.desc()],
        "fee-low": [Reservation.fee_amount.asc()],
        "fee-high": [Reservation.fee_amount.desc()],
    }[sort]
    items = query.order_by(*ordering, Reservation.id).offset((page - 1) * page_size).limit(page_size).all()
    return {
        "items": reservations_data(items, db, audience="customer"),
        "total": total,
        "page": page,
        "page_size": page_size,
        "restaurants": restaurants,
    }


@customer_router.get("/booking-eligibility")
def reservation_booking_eligibility(
    customer: User = Depends(current_customer),
    db: Session = Depends(get_db),
) -> dict:
    retry_at = no_show_cooldown_until(db, customer.id)
    if retry_at and retry_at > datetime.now(timezone.utc):
        return {"can_reserve": False, "retry_at": retry_at.isoformat()}
    return {"can_reserve": True, "retry_at": None}


@customer_router.get("/{reservation_id}")
def get_my_reservation(
    reservation_id: uuid.UUID, customer: User = Depends(current_customer), db: Session = Depends(get_db)
) -> dict:
    item = db.query(Reservation).filter(Reservation.id == reservation_id, Reservation.user_id == customer.id).first()
    if item is None:
        raise HTTPException(status_code=404, detail="Reservation not found.")
    return reservation_data(item, db, audience="customer")


@customer_router.get("/{reservation_id}/hold")
def get_my_reservation_hold(
    reservation_id: uuid.UUID, customer: User = Depends(current_customer), db: Session = Depends(get_db)
) -> dict:
    """Lightweight hold status for the checkout countdown (owner only; 404 for anyone else)."""
    item = db.query(Reservation).filter(Reservation.id == reservation_id, Reservation.user_id == customer.id).first()
    if item is None:
        raise HTTPException(status_code=404, detail="Reservation not found.")
    return {
        "reservation_id": str(item.id),
        "status": item.status,
        "payment_status": item.payment_status,
        "payment_method": item.payment_method,
        **hold_state(item),
    }


@customer_router.post("/{reservation_id}/payment/checkout")
def resume_reservation_checkout(
    reservation_id: uuid.UUID, customer: User = Depends(current_customer), db: Session = Depends(get_db)
) -> dict:
    """Reopen Razorpay checkout for the caller's still-active hold (e.g. after closing the payment sheet).

    Reuses the order created with the hold, so no provider call and no new
    amount. Refused once the hold has lapsed: the tables may already be someone else's.
    """
    item = db.query(Reservation).filter(Reservation.id == reservation_id, Reservation.user_id == customer.id).first()
    if item is None:
        raise HTTPException(status_code=404, detail="Reservation not found.")
    if item.payment_status == PaymentStatus.PAID:
        raise HTTPException(status_code=409, detail="This reservation is already paid.")
    if item.payment_method != PaymentMethod.RAZORPAY or not item.razorpay_order_id:
        raise HTTPException(status_code=409, detail="This reservation has no online payment to complete.")
    if item.status != ReservationStatus.PENDING_PAYMENT:
        raise HTTPException(status_code=409, detail="This reservation is no longer awaiting payment.")
    expires_at = item.hold_expires_at
    if expires_at is not None and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at is None or expires_at - datetime.now(timezone.utc) < CHECKOUT_MIN_REMAINING:
        raise HTTPException(status_code=409, detail=HOLD_EXPIRED_DETAIL)
    restaurant = db.get(Restaurant, item.restaurant_id)
    return checkout_payload(
        item, restaurant, item.razorpay_order_id, razorpay.to_minor_units(online_payment_total(item))
    )


@customer_router.post("/{reservation_id}/payment/verify")
def verify_reservation_payment(
    reservation_id: uuid.UUID,
    payload: ReservationPaymentVerification,
    background_tasks: BackgroundTasks,
    customer: User = Depends(current_customer),
    db: Session = Depends(get_db),
) -> dict:
    # Read without a lock: the decisive checks repeat under a row lock after the
    # provider call, so no lock is held while talking to Razorpay.
    item = db.query(Reservation).filter(Reservation.id == reservation_id, Reservation.user_id == customer.id).first()
    if item is None:
        raise HTTPException(status_code=404, detail="Reservation not found.")
    if item.payment_status == PaymentStatus.PAID:
        if item.status == ReservationStatus.CONFIRMED:
            background_tasks.add_task(send_reservation_confirmation_in_background, item.id)
        return reservation_data(item, db, audience="customer")
    if item.payment_method != PaymentMethod.RAZORPAY or item.razorpay_order_id != payload.razorpay_order_id:
        raise HTTPException(status_code=409, detail="Payment does not match this reservation.")
    if not razorpay.is_configured():
        raise HTTPException(status_code=503, detail="Online payments are not configured.")
    if not razorpay.checkout_signature_valid(
        item.razorpay_order_id, payload.razorpay_payment_id, payload.razorpay_signature
    ):
        raise HTTPException(status_code=400, detail="Payment verification failed.")
    if item.status not in (ReservationStatus.PENDING_PAYMENT, ReservationStatus.EXPIRED):
        raise HTTPException(status_code=409, detail="This reservation is no longer awaiting payment.")
    db.commit()  # end the read transaction before the provider call
    payment = razorpay_request("GET", f"payments/{payload.razorpay_payment_id}")
    expected_total = Decimal(item.fee_amount)
    if (
        item.fulfillment_type == ReservationFulfillmentType.PREORDER
        and item.preorder_payment_method == PaymentMethod.RAZORPAY
    ):
        expected_total += Decimal(item.preorder_total)
    if not razorpay.payment_matches(payment, order_id=item.razorpay_order_id, amount=expected_total):
        raise HTTPException(status_code=409, detail="Payment is not captured yet. Reservation is still pending.")
    item = (
        db.query(Reservation)
        .filter(Reservation.id == reservation_id, Reservation.user_id == customer.id)
        .populate_existing()
        .with_for_update()
        .one()
    )
    if item.payment_status == PaymentStatus.PAID or (
        item.payment_status == PaymentStatus.REFUNDED and item.razorpay_payment_id == payload.razorpay_payment_id
    ):
        db.commit()
        return reservation_data(item, db, audience="customer")  # the webhook applied this payment meanwhile
    if item.status not in (ReservationStatus.PENDING_PAYMENT, ReservationStatus.EXPIRED):
        raise HTTPException(status_code=409, detail="This reservation is no longer awaiting payment.")
    outcome = apply_captured_payment(db, item, payload.razorpay_payment_id, actor=customer)
    paid = outcome == "confirmed"
    db.add(
        RealtimeEvent(
            user_id=customer.id,
            restaurant_id=item.restaurant_id,
            event_type="payment.status_changed",
            resource_id=str(item.id),
            data={"status": PaymentStatus.PAID if paid else PaymentStatus.REFUNDED, "resource_type": "reservation"},
        )
    )
    if paid:
        create_notification(
            db,
            customer,
            notification_type=NotificationType.PAYMENT_SUCCESS,
            category=NotificationCategory.PAYMENT,
            title="Reservation payment successful",
            message="Your reservation payment was received.",
            restaurant_id=item.restaurant_id,
            entity_type="reservation",
            entity_id=item.id,
            action_url=f"/customer/profile/reservations/{item.id}",
            dedupe_key=f"payment:reservation:{item.id}:paid",
        )
    db.commit()
    if not paid:
        raise HTTPException(status_code=409, detail=item.status_reason)
    db.refresh(item)
    background_tasks.add_task(send_reservation_confirmation_in_background, item.id)
    return reservation_data(item, db, audience="customer")


def process_released_capacity() -> None:
    """Best-effort immediate queue promotion after a commit that released capacity.

    The periodic worker (``app.services.table_queue_worker``) processes the same
    outbox rows, so a failure here only delays promotion.
    """
    try:
        process_capacity_events(SessionLocal)
    except Exception:
        logger.exception("Immediate capacity processing failed; the worker will retry")


@customer_router.post("/{reservation_id}/cancel")
def cancel_reservation(
    reservation_id: uuid.UUID,
    background_tasks: BackgroundTasks,
    customer: User = Depends(current_customer),
    db: Session = Depends(get_db),
) -> dict:
    item = (
        db.query(Reservation)
        .filter(Reservation.id == reservation_id, Reservation.user_id == customer.id)
        .with_for_update()
        .first()
    )
    if item is None:
        raise HTTPException(status_code=404, detail="Reservation not found.")
    if item.status not in (ReservationStatus.PENDING_PAYMENT, ReservationStatus.CONFIRMED):
        raise HTTPException(status_code=409, detail="This reservation can no longer be cancelled.")
    active_orders = (
        db.query(FoodOrder.id)
        .filter(
            FoodOrder.reservation_id == item.id,
            FoodOrder.status.notin_((ReservationStatus.CANCELLED, ReservationStatus.REJECTED)),
        )
        .first()
    )
    if active_orders:
        raise HTTPException(
            status_code=409, detail="Cancel or complete the linked food orders before cancelling this reservation."
        )
    refund_amount = cancel_reservation_record(db, item, customer, "Reservation cancelled by customer.")
    db.commit()
    background_tasks.add_task(process_released_capacity)
    return {"message": "Reservation cancelled.", "wallet_refund": float(refund_amount)}


@manager_calendar_router.get("/summary")
def manager_calendar_summary(
    start_date: date,
    end_date: date,
    manager: User = Depends(current_manager),
    db: Session = Depends(get_db),
) -> dict:
    if end_date < start_date or (end_date - start_date).days > 40:
        raise HTTPException(status_code=422, detail="Choose a calendar range of up to 41 days.")
    restaurant = restaurant_for_staff(manager, db)
    days: dict[str, dict] = {}

    reservation_rows = (
        db.query(
            Reservation.reservation_date,
            Reservation.status,
            func.count(Reservation.id),
            func.coalesce(func.sum(Reservation.number_of_guests), 0),
        )
        .filter(
            Reservation.restaurant_id == restaurant.id,
            Reservation.reservation_date.between(start_date, end_date),
        )
        .group_by(Reservation.reservation_date, Reservation.status)
        .all()
    )
    reservation_tones = {
        ReservationStatus.CONFIRMED: "confirmed",
        ReservationStatus.SEATED: "confirmed",
        ReservationStatus.PENDING_PAYMENT: "pending",
        ReservationStatus.CANCELLED: "cancelled",
        ReservationStatus.REJECTED: "cancelled",
        ReservationStatus.NO_SHOW: "cancelled",
        ReservationStatus.COMPLETED: "completed",
    }
    order_tones = {
        OrderStatus.PLACED: "pending",
        OrderStatus.ACCEPTED: "confirmed",
        OrderStatus.PREPARING: "confirmed",
        OrderStatus.READY: "completed",
        OrderStatus.SERVED: "completed",
        ReservationStatus.COMPLETED: "completed",
        ReservationStatus.CANCELLED: "cancelled",
        ReservationStatus.REJECTED: "cancelled",
    }
    for reservation_day, status_value, count, guest_count in reservation_rows:
        key = reservation_day.isoformat()
        day = days.setdefault(key, {"reservations_count": 0, "orders_count": 0, "guest_count": 0, "tones": []})
        day["reservations_count"] += count
        day["guest_count"] += int(guest_count or 0)
        tone = reservation_tones.get(status_value, "pending")
        if tone not in day["tones"]:
            day["tones"].append(tone)

    local_start = datetime.combine(start_date, time.min, tzinfo=RESTAURANT_TIMEZONE).astimezone(timezone.utc)
    local_end = datetime.combine(end_date + timedelta(days=1), time.min, tzinfo=RESTAURANT_TIMEZONE).astimezone(
        timezone.utc
    )
    order_rows = (
        db.query(
            FoodOrder.status,
            FoodOrder.created_at,
            Reservation.reservation_date,
        )
        .outerjoin(Reservation, Reservation.id == FoodOrder.reservation_id)
        .filter(
            FoodOrder.restaurant_id == restaurant.id,
            or_(
                Reservation.reservation_date.between(start_date, end_date),
                and_(Reservation.id.is_(None), FoodOrder.created_at >= local_start, FoodOrder.created_at < local_end),
            ),
        )
        .all()
    )
    for status_value, created_at, reservation_day in order_rows:
        created_at_utc = created_at.replace(tzinfo=timezone.utc) if created_at.tzinfo is None else created_at
        order_day = reservation_day or created_at_utc.astimezone(RESTAURANT_TIMEZONE).date()
        key = order_day.isoformat()
        day = days.setdefault(key, {"reservations_count": 0, "orders_count": 0, "guest_count": 0, "tones": []})
        day["orders_count"] += 1
        tone = order_tones.get(status_value, "pending")
        if tone not in day["tones"]:
            day["tones"].append(tone)

    tables = (
        db.query(DiningTable.id, DiningTable.table_number)
        .filter(
            DiningTable.restaurant_id == restaurant.id,
        )
        .order_by(DiningTable.table_number)
        .all()
    )
    return {
        "days": days,
        "tables": [{"id": str(table_id), "table_number": table_number} for table_id, table_number in tables],
    }


@manager_calendar_router.get("/activities")
def manager_calendar_activities(
    day: date,
    page: int = Query(default=1, ge=1),
    order_page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=50),
    search: str = Query(default="", max_length=120),
    status_filter: str | None = Query(default=None, alias="status"),
    table_id: uuid.UUID | None = None,
    guest_filter: str | None = None,
    sort: str = Query(default="time", pattern="^(time|guests)$"),
    manager: User = Depends(current_manager),
    db: Session = Depends(get_db),
) -> dict:
    from app.routers.commerce.orders import serialize as serialize_order

    restaurant = restaurant_for_staff(manager, db)
    search_value = search.strip()
    booking_reference = normalize_reference(search_value)
    if not reference_exists(db, booking_reference, restaurant_id=restaurant.id):
        booking_reference = None  # e.g. a 12-letter name, or another restaurant's booking
    normalized_id = None if booking_reference else reservation_code_prefix(search_value)
    is_reservation_id_lookup = normalized_id is not None or booking_reference is not None
    normalized_order_id = order_code_prefix(search_value)
    is_order_id_lookup = normalized_order_id is not None

    reservation_query = db.query(Reservation).filter(Reservation.restaurant_id == restaurant.id)
    if not (is_reservation_id_lookup or is_order_id_lookup):
        reservation_query = reservation_query.filter(Reservation.reservation_date == day)
    elif booking_reference is not None:
        # DineBook Booking Reference (DBR): scoped to this restaurant like every lookup.
        reservation_query = reservation_query.filter(
            Reservation.id.in_(
                db.query(BookingSession.reservation_id).filter(BookingSession.public_reference == booking_reference)
            )
        )
    elif is_reservation_id_lookup:
        reservation_query = reservation_query.filter(
            func.replace(cast(Reservation.id, String), "-", "").ilike(f"{normalized_id}%")
        )
    elif is_order_id_lookup:
        matching_order_reservations = db.query(FoodOrder.reservation_id).filter(
            FoodOrder.restaurant_id == restaurant.id,
            FoodOrder.reservation_id.is_not(None),
            func.replace(cast(FoodOrder.id, String), "-", "").ilike(f"{normalized_order_id}%"),
        )
        reservation_query = reservation_query.filter(Reservation.id.in_(matching_order_reservations))
    if status_filter:
        reservation_statuses = {
            ReservationStatus.CONFIRMED,
            ReservationStatus.PENDING_PAYMENT,
            ReservationStatus.CANCELLED,
            ReservationStatus.REJECTED,
            ReservationStatus.NO_SHOW,
            ReservationStatus.COMPLETED,
            ReservationStatus.SEATED,
        }
        order_statuses = {
            OrderStatus.PLACED,
            OrderStatus.ACCEPTED,
            OrderStatus.PREPARING,
            OrderStatus.READY,
            OrderStatus.SERVED,
            ReservationStatus.COMPLETED,
            ReservationStatus.CANCELLED,
            ReservationStatus.REJECTED,
        }
        matching_statuses = []
        if status_filter in reservation_statuses:
            matching_statuses.append(Reservation.status == status_filter)
        if status_filter in order_statuses:
            matching_statuses.append(
                Reservation.id.in_(
                    db.query(FoodOrder.reservation_id).filter(
                        FoodOrder.restaurant_id == restaurant.id,
                        FoodOrder.status == status_filter,
                        FoodOrder.reservation_id.is_not(None),
                    )
                )
            )
        reservation_query = (
            reservation_query.filter(or_(*matching_statuses)) if matching_statuses else reservation_query.filter(False)
        )
    if table_id:
        reservation_query = reservation_query.filter(Reservation.assignments.any(ReservationTable.table_id == table_id))
    if guest_filter:
        if guest_filter == "6+":
            reservation_query = reservation_query.filter(Reservation.number_of_guests >= 6)
        elif guest_filter.isdigit():
            reservation_query = reservation_query.filter(Reservation.number_of_guests == int(guest_filter))
    if search_value and not (is_reservation_id_lookup or is_order_id_lookup):
        reservation_query = reservation_query.outerjoin(User, User.id == Reservation.user_id).filter(
            or_(
                User.name.ilike(f"%{search_value}%"),
                User.email.ilike(f"%{search_value}%"),
                cast(Reservation.id, String).ilike(f"%{search_value}%"),
                cast(Reservation.preorder_items, String).ilike(f"%{search_value}%"),
                Reservation.id.in_(
                    db.query(ReservationTable.reservation_id)
                    .join(DiningTable, DiningTable.id == ReservationTable.table_id)
                    .filter(DiningTable.table_number.ilike(f"%{search_value}%"))
                ),
                Reservation.id.in_(
                    db.query(FoodOrder.reservation_id).filter(
                        FoodOrder.restaurant_id == restaurant.id,
                        FoodOrder.reservation_id.is_not(None),
                        or_(
                            cast(FoodOrder.items, String).ilike(f"%{search_value}%"),
                            cast(FoodOrder.id, String).ilike(f"%{search_value}%"),
                        ),
                    )
                ),
            )
        )
    reservation_total = reservation_query.count()
    if sort == "guests":
        reservation_query = reservation_query.order_by(Reservation.number_of_guests.asc(), Reservation.start_time.asc())
    else:
        reservation_query = reservation_query.order_by(Reservation.start_time.asc())
    reservation_rows = reservation_query.offset((page - 1) * page_size).limit(page_size).all()
    reservation_items = reservations_data(list(reservation_rows), db, include_orders=False)
    # reservation_date is a human-readable label (for example, "23 November
    # 2026"). The date strip and FastAPI's day query must receive ISO 8601.
    reservation_lookup_date = (
        reservation_rows[0].reservation_date.isoformat()
        if (is_reservation_id_lookup or is_order_id_lookup) and reservation_rows
        else None
    )

    local_start = datetime.combine(day, time.min, tzinfo=RESTAURANT_TIMEZONE).astimezone(timezone.utc)
    local_end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=RESTAURANT_TIMEZONE).astimezone(timezone.utc)
    order_query = (
        db.query(FoodOrder)
        .outerjoin(User, User.id == FoodOrder.customer_id)
        .filter(
            FoodOrder.restaurant_id == restaurant.id,
            FoodOrder.reservation_id.is_(None),
        )
    )
    if is_order_id_lookup:
        order_query = order_query.filter(
            func.replace(cast(FoodOrder.id, String), "-", "").ilike(f"{normalized_order_id}%")
        )
    else:
        order_query = order_query.filter(
            FoodOrder.created_at >= local_start,
            FoodOrder.created_at < local_end,
        )
    if status_filter:
        order_query = order_query.filter(FoodOrder.status == status_filter)
    if table_id:
        order_query = order_query.filter(FoodOrder.table_id == table_id)
    if search_value and not is_order_id_lookup:
        order_query = order_query.filter(
            or_(
                User.name.ilike(f"%{search_value}%"),
                User.email.ilike(f"%{search_value}%"),
                FoodOrder.guest_name.ilike(f"%{search_value}%"),
                cast(FoodOrder.items, String).ilike(f"%{search_value}%"),
                cast(FoodOrder.id, String).ilike(f"%{search_value}%"),
            )
        )
    orders_total = order_query.count()
    order_rows = (
        order_query.order_by(FoodOrder.created_at.asc()).offset((order_page - 1) * page_size).limit(page_size).all()
    )
    order_lookup_date = None
    if is_order_id_lookup and order_rows:
        created_at = order_rows[0].created_at
        created_at_utc = created_at.replace(tzinfo=timezone.utc) if created_at.tzinfo is None else created_at
        order_lookup_date = created_at_utc.astimezone(RESTAURANT_TIMEZONE).date().isoformat()

    return {
        "date": day.strftime("%d %B %Y"),
        "reservation_id_lookup": is_reservation_id_lookup,
        "reservation_lookup_date": reservation_lookup_date,
        "order_lookup_date": order_lookup_date,
        "reservations": {
            "items": reservation_items,
            "total": reservation_total,
            "guest_count": int(
                reservation_query.order_by(None)
                .offset(None)
                .limit(None)
                .with_entities(func.coalesce(func.sum(Reservation.number_of_guests), 0))
                .scalar()
                or 0
            ),
            "page": page,
            "page_size": page_size,
        },
        "orders": {
            "items": [serialize_order(order, db) for order in order_rows],
            "total": orders_total,
            "page": order_page,
            "page_size": page_size,
        },
    }


@manager_router.get("")
def manager_reservations(
    day: date | None = None, manager: User = Depends(current_manager), db: Session = Depends(get_db)
) -> list[dict]:
    restaurant = restaurant_for_staff(manager, db)
    query = db.query(Reservation).filter(Reservation.restaurant_id == restaurant.id)
    if day:
        query = query.filter(Reservation.reservation_date == day)
    items = query.order_by(Reservation.reservation_date, Reservation.start_time).all()
    return reservations_data(items, db)


@manager_router.get("/{reservation_id}")
def manager_reservation_detail(
    reservation_id: uuid.UUID, manager: User = Depends(current_manager), db: Session = Depends(get_db)
) -> dict:
    restaurant = restaurant_for_staff(manager, db)
    item = (
        db.query(Reservation)
        .filter(Reservation.id == reservation_id, Reservation.restaurant_id == restaurant.id)
        .first()
    )
    if item is None:
        raise HTTPException(status_code=404, detail="Reservation not found for this restaurant.")
    return reservation_data(item, db)


@manager_router.patch("/{reservation_id}/status")
def manager_update_reservation_status(
    reservation_id: uuid.UUID,
    payload: ManagerReservationStatus,
    background_tasks: BackgroundTasks,
    manager: User = Depends(current_manager),
    db: Session = Depends(get_db),
) -> dict:
    restaurant = restaurant_for_staff(manager, db)
    item = (
        db.query(Reservation)
        .filter(Reservation.id == reservation_id, Reservation.restaurant_id == restaurant.id)
        .with_for_update()
        .first()
    )
    if item is None:
        raise HTTPException(status_code=404, detail="Reservation not found for this restaurant.")
    already_seated = item.status == payload.status == ReservationStatus.SEATED
    if not already_seated and not can_transition(item.status, payload.status, MANAGER_STATUS_TRANSITIONS):
        raise HTTPException(status_code=409, detail=f"Reservation cannot move from {item.status} to {payload.status}.")
    if payload.status == ReservationStatus.COMPLETED:
        pending_orders = (
            db.query(FoodOrder.id)
            .filter(
                FoodOrder.reservation_id == item.id,
                FoodOrder.status.notin_((ReservationStatus.CANCELLED, ReservationStatus.REJECTED)),
                ((FoodOrder.status != ReservationStatus.COMPLETED) | (FoodOrder.payment_status != PaymentStatus.PAID)),
            )
            .first()
        )
        if pending_orders:
            raise HTTPException(
                status_code=409, detail="Complete and pay all orders before completing this reservation."
            )
    previous_status = item.status
    refund_amount = (
        refund_wallet_reservation(db, item) if payload.status == ReservationStatus.REJECTED else Decimal("0.00")
    )
    item.status = payload.status
    if payload.status == ReservationStatus.SEATED:
        if not already_seated:
            item.checked_in_at = datetime.now(timezone.utc)
        try:
            placed_orders = (
                db.query(FoodOrder)
                .filter(
                    FoodOrder.reservation_id == item.id,
                    FoodOrder.restaurant_id == item.restaurant_id,
                    FoodOrder.status == OrderStatus.PLACED,
                )
                .with_for_update()
                .all()
            )
            for order in placed_orders:
                send_placed_order_to_kitchen(db, order, manager)
            if (
                item.fulfillment_type == ReservationFulfillmentType.PREORDER
                and item.preorder_items
                and item.preorder_payment_status not in {PaymentStatus.REFUNDED, ReservationStatus.CANCELLED}
            ):
                queue_reservation_preorder(db, item, manager)
        except Exception:
            db.rollback()
            raise
    if payload.status == ReservationStatus.COMPLETED:
        item.completed_at = datetime.now(timezone.utc)
    if payload.status == ReservationStatus.NO_SHOW:
        item.no_show_at = datetime.now(timezone.utc)
    if payload.status in {ReservationStatus.NO_SHOW, ReservationStatus.REJECTED}:
        item.status_reason = payload.reason
    if not already_seated:
        record_reservation_event(db, item, previous_status, manager, payload.reason)
    db.commit()
    background_tasks.add_task(process_released_capacity)
    db.refresh(item)
    result = reservation_data(item, db)
    result["wallet_refund"] = float(refund_amount)
    return result


@manager_router.post("/{reservation_id}/preorder-items")
def manager_add_preorder_items(
    reservation_id: uuid.UUID,
    payload: ManagerPreorderItem,
    manager: User = Depends(current_manager),
    db: Session = Depends(get_db),
) -> dict:
    restaurant = restaurant_for_staff(manager, db)
    item = (
        db.query(Reservation)
        .filter(Reservation.id == reservation_id, Reservation.restaurant_id == restaurant.id)
        .first()
    )
    if item is None:
        raise HTTPException(status_code=404, detail="Reservation not found for this restaurant.")
    if item.status != ReservationStatus.PENDING_PAYMENT:
        raise HTTPException(status_code=409, detail="Food can only be added before this reservation is confirmed.")
    variant = (
        db.query(FoodVariant)
        .join(Food, FoodVariant.food_id == Food.id)
        .join(Category, Food.category_id == Category.id)
        .filter(
            FoodVariant.id == payload.variant_id,
            Food.restaurant_id == restaurant.id,
            Food.is_available.is_(True),
            Food.deleted_at.is_(None),
            FoodVariant.is_available.is_(True),
            FoodVariant.deleted_at.is_(None),
            Category.is_active.is_(True),
            Category.deleted_at.is_(None),
        )
        .first()
    )
    if variant is None:
        raise HTTPException(status_code=409, detail="This menu option is no longer available.")
    preorder_items = list(item.preorder_items or [])
    existing = next((entry for entry in preorder_items if entry.get("variant_id") == str(variant.id)), None)
    if sum(entry["quantity"] for entry in preorder_items) + payload.quantity > 99:
        raise HTTPException(status_code=422, detail="A reservation can include up to 99 preorder portions.")
    if existing:
        existing["quantity"] += payload.quantity
        existing["line_total"] = float(Decimal(variant.price) * existing["quantity"])
        existing.setdefault("image_url", variant.food.image.image_url if variant.food.image else None)
        existing.setdefault("description", variant.food.description)
    else:
        preorder_items.append(
            {
                "variant_id": str(variant.id),
                "food_name": variant.food.name,
                "description": variant.food.description,
                "image_url": variant.food.image.image_url if variant.food.image else None,
                "variant_name": variant.name,
                "quantity": payload.quantity,
                "unit_price": float(variant.price),
                "line_total": float(Decimal(variant.price) * payload.quantity),
            }
        )
    item.preorder_items = preorder_items
    item.preorder_total = sum((Decimal(str(entry["line_total"])) for entry in preorder_items), Decimal("0.00"))
    item.fulfillment_type = ReservationFulfillmentType.PREORDER
    db.commit()
    db.refresh(item)
    return reservation_data(item, db)


@manager_router.post("/{reservation_id}/confirm-payment")
def manager_confirm_payment(
    reservation_id: uuid.UUID,
    manager: User = Depends(current_manager),
    db: Session = Depends(get_db),
    background_tasks: BackgroundTasks = None,
) -> dict:
    restaurant = restaurant_for_staff(manager, db)
    item = (
        db.query(Reservation)
        .filter(Reservation.id == reservation_id, Reservation.restaurant_id == restaurant.id)
        .with_for_update()
        .first()
    )
    if item is None:
        raise HTTPException(status_code=404, detail="Reservation not found.")
    if item.status != ReservationStatus.PENDING_PAYMENT:
        raise HTTPException(status_code=409, detail="Only reservations awaiting payment can be confirmed.")
    if hold_expired(item) and not tables_still_free(db, item):
        raise HTTPException(
            status_code=409, detail="This booking's payment hold expired and its table has since been booked."
        )
    # This is a manager attestation of payment received outside DineBook.
    confirm_desk_payment(db, item, manager)
    db.commit()
    db.refresh(item)
    send_reservation_confirmation(db, item.id)
    db.refresh(item)
    return reservation_data(item, db)


@manager_router.post("/{reservation_id}/confirm-preorder-payment")
def manager_confirm_preorder_payment(
    reservation_id: uuid.UUID, manager: User = Depends(current_manager), db: Session = Depends(get_db)
) -> dict:
    restaurant = restaurant_for_staff(manager, db)
    item = (
        db.query(Reservation)
        .filter(Reservation.id == reservation_id, Reservation.restaurant_id == restaurant.id)
        .with_for_update()
        .first()
    )
    if item is None:
        raise HTTPException(status_code=404, detail="Reservation not found for this restaurant.")
    if (
        item.fulfillment_type != ReservationFulfillmentType.PREORDER
        or item.preorder_payment_method != PaymentMethod.PAY_AT_DESK
        or item.preorder_payment_status != PaymentStatus.PENDING
    ):
        raise HTTPException(status_code=409, detail="This preorder is not awaiting desk payment.")
    if item.status not in (ReservationStatus.CONFIRMED, ReservationStatus.SEATED):
        raise HTTPException(
            status_code=409, detail="Only an active reservation can have its preorder payment recorded."
        )
    item.preorder_payment_status = PaymentStatus.PAID
    item.preorder_paid_at = datetime.now(timezone.utc)

    record_restaurant_payment(
        db,
        item.restaurant_id,
        Decimal(item.preorder_total or 0),
        f"Preorder {reservation_code(item)} · Desk",
        f"customer-payment:reservation:{item.id}:preorder",
        credit_gross=False,
    )
    preorder_order = (
        db.query(FoodOrder)
        .filter(
            FoodOrder.reservation_id == item.id,
            FoodOrder.idempotency_key == uuid.uuid5(PREORDER_ORDER_NAMESPACE, str(item.id)),
        )
        .with_for_update()
        .first()
    )
    if preorder_order is not None and preorder_order.status not in {
        ReservationStatus.CANCELLED,
        ReservationStatus.REJECTED,
    }:
        preorder_order.payment_status = PaymentStatus.PAID
        preorder_order.paid_at = item.preorder_paid_at
        db.add(
            RealtimeEvent(
                user_id=preorder_order.customer_id,
                restaurant_id=preorder_order.restaurant_id,
                event_type="order.status_changed",
                resource_id=str(preorder_order.id),
                data={
                    "status": preorder_order.status,
                    "payment_status": preorder_order.payment_status,
                    "actor_id": str(manager.id),
                    "occurred_at": datetime.now(timezone.utc).strftime("%d %B %Y"),
                },
            )
        )
    record_reservation_event(db, item, actor=manager)
    db.commit()
    db.refresh(item)
    return reservation_data(item, db)


@manager_router.post("/{reservation_id}/cancel")
def manager_cancel_reservation(
    reservation_id: uuid.UUID,
    background_tasks: BackgroundTasks,
    payload: ManagerReservationCancellation | None = None,
    manager: User = Depends(current_manager),
    db: Session = Depends(get_db),
) -> dict:
    restaurant = restaurant_for_staff(manager, db)
    item = (
        db.query(Reservation)
        .filter(Reservation.id == reservation_id, Reservation.restaurant_id == restaurant.id)
        .with_for_update()
        .first()
    )
    if item is None:
        raise HTTPException(status_code=404, detail="Reservation not found.")
    if item.status in (
        ReservationStatus.SEATED,
        ReservationStatus.CANCELLED,
        ReservationStatus.COMPLETED,
        ReservationStatus.NO_SHOW,
        ReservationStatus.REJECTED,
    ):
        raise HTTPException(status_code=409, detail="This reservation can no longer be cancelled.")
    active_orders = (
        db.query(FoodOrder.id)
        .filter(
            FoodOrder.reservation_id == item.id,
            FoodOrder.status.notin_((ReservationStatus.CANCELLED, ReservationStatus.REJECTED)),
        )
        .first()
    )
    if active_orders:
        raise HTTPException(
            status_code=409, detail="Cancel or complete the linked food orders before cancelling this reservation."
        )
    reason = payload.reason.strip() if payload and payload.reason else None
    refund_amount = cancel_reservation_record(db, item, manager, reason, full_refund=True)
    db.commit()
    background_tasks.add_task(process_released_capacity)
    return {"message": "Reservation cancelled.", "wallet_refund": float(refund_amount)}


STATUS_TIMELINE_LABELS = {
    ReservationStatus.PENDING_PAYMENT.value: "Table held — awaiting payment",
    ReservationStatus.CONFIRMED.value: "Confirmed",
    ReservationStatus.SEATED.value: "Seated",
    ReservationStatus.COMPLETED.value: "Completed",
    ReservationStatus.CANCELLED.value: "Cancelled",
    ReservationStatus.REJECTED.value: "Declined by the restaurant",
    ReservationStatus.NO_SHOW.value: "Marked as no-show",
    ReservationStatus.EXPIRED.value: "Hold expired",
}
TRIGGER_TIMELINE_LABELS = {
    "queue_promotion": "Table offered from the Table Queue",
    "queue_offer_accepted": "Table Queue offer accepted",
    "seating_assigned": "Table assigned by the restaurant",
}


def reservation_timeline(db: Session, item: Reservation, *, for_staff: bool) -> list[dict]:
    """Status history of a booking, oldest first (falls back to timestamps for older bookings)."""
    rows = (
        db.query(ReservationStatusEvent)
        .filter(ReservationStatusEvent.reservation_id == item.id)
        .order_by(ReservationStatusEvent.id)
        .all()
    )
    events: list[dict] = []
    for row in rows:
        label = TRIGGER_TIMELINE_LABELS.get(row.trigger) or STATUS_TIMELINE_LABELS.get(row.new_status, row.new_status)
        if row.trigger == "created" and item.allocation_type == AllocationType.FLEXI.value:
            label = f"Flexi Seating booked · {label.lower()}"
        event: dict[str, object] = {
            "status": row.new_status,
            "previous_status": row.previous_status,
            "label": label,
            "trigger": row.trigger,
            "reason": row.reason,
            "at": row.created_at.isoformat() if row.created_at else None,
        }
        metadata = row.metadata_json or {}
        if metadata.get("refund_amount") not in (None, "0", "0.00"):
            event["refund_amount"] = metadata["refund_amount"]
            event["refund_destination"] = metadata.get("refund_destination")
        if for_staff:
            event["actor_role"] = row.actor_role
            event["metadata"] = metadata
        events.append(event)
    if not events:  # bookings created before the status history existed
        created = item.created_at.isoformat() if item.created_at else None
        events.append({"status": "CREATED", "label": "Reservation created", "trigger": "created", "at": created})
        if item.paid_at:
            events.append(
                {"status": "CONFIRMED", "label": "Confirmed", "trigger": "payment", "at": item.paid_at.isoformat()}
            )
        if item.checked_in_at:
            events.append(
                {
                    "status": "SEATED",
                    "label": "Seated",
                    "trigger": "status_change",
                    "at": item.checked_in_at.isoformat(),
                }
            )
        if item.completed_at:
            events.append(
                {
                    "status": "COMPLETED",
                    "label": "Completed",
                    "trigger": "status_change",
                    "at": item.completed_at.isoformat(),
                }
            )
        if item.status in (
            ReservationStatus.CANCELLED,
            ReservationStatus.EXPIRED,
            ReservationStatus.REJECTED,
            ReservationStatus.NO_SHOW,
        ):
            events.append(
                {
                    "status": item.status,
                    "label": STATUS_TIMELINE_LABELS.get(item.status, item.status),
                    "trigger": "status_change",
                    "reason": item.status_reason,
                    "at": item.updated_at.isoformat() if item.updated_at else None,
                }
            )
    return events


@customer_router.get("/{reservation_id}/timeline")
def my_reservation_timeline(
    reservation_id: uuid.UUID, customer: User = Depends(current_customer), db: Session = Depends(get_db)
) -> dict:
    item = db.query(Reservation).filter(Reservation.id == reservation_id, Reservation.user_id == customer.id).first()
    if item is None:
        raise HTTPException(status_code=404, detail="Reservation not found.")
    return {
        "reservation_id": str(item.id),
        **allocation_fields(item),
        "events": reservation_timeline(db, item, for_staff=False),
    }


@manager_router.get("/{reservation_id}/timeline")
def manager_reservation_timeline(
    reservation_id: uuid.UUID, manager: User = Depends(current_manager), db: Session = Depends(get_db)
) -> dict:
    restaurant = restaurant_for_staff(manager, db)
    item = (
        db.query(Reservation)
        .filter(Reservation.id == reservation_id, Reservation.restaurant_id == restaurant.id)
        .first()
    )
    if item is None:
        raise HTTPException(status_code=404, detail="Reservation not found for this restaurant.")
    return {
        "reservation_id": str(item.id),
        **allocation_fields(item),
        "events": reservation_timeline(db, item, for_staff=True),
    }


class ManagerSeatingAssignment(BaseModel):
    table_ids: list[uuid.UUID] = Field(min_length=1, max_length=6)

    @model_validator(mode="after")
    def unique_tables(self):
        if len(set(self.table_ids)) != len(self.table_ids):
            raise ValueError("Select each table only once.")
        return self


@manager_router.post("/{reservation_id}/seating")
def manager_assign_seating(
    reservation_id: uuid.UUID,
    payload: ManagerSeatingAssignment,
    background_tasks: BackgroundTasks,
    manager: User = Depends(current_manager),
    db: Session = Depends(get_db),
) -> dict:
    """Assign (or move) the tables of an upcoming booking; finalises Flexi Seating.

    Lock order: reservation row → table rows. The new tables are re-validated
    after the lock and the exclusion constraint guards the swap; the fee the
    customer paid does not change. Released tables feed the Table Queue.
    """
    restaurant = restaurant_for_staff(manager, db)
    item = (
        db.query(Reservation)
        .filter(Reservation.id == reservation_id, Reservation.restaurant_id == restaurant.id)
        .populate_existing()
        .with_for_update()
        .first()
    )
    if item is None:
        raise HTTPException(status_code=404, detail="Reservation not found for this restaurant.")
    if item.status not in (ReservationStatus.CONFIRMED, ReservationStatus.PENDING_PAYMENT) or hold_expired(item):
        raise HTTPException(status_code=409, detail="Tables can only be assigned to an upcoming active booking.")
    previous_ids = reservation_table_ids(db, item)
    tables = lock_tables(db, restaurant.id, payload.table_ids)
    if set(tables) != set(payload.table_ids):
        raise HTTPException(status_code=409, detail="A selected table is not bookable.")
    release_lapsed_holds(db, tables.keys())
    if unavailable_table_ids(db, item, tables, payload.table_ids):
        raise HTTPException(status_code=409, detail=TABLE_TAKEN_DETAIL)
    seats = sum(int(table.capacity) for table in tables.values())
    if seats < item.number_of_guests:
        raise HTTPException(
            status_code=422,
            detail=f"The selected tables seat {seats}; this party needs {item.number_of_guests} seats.",
        )
    try:
        db.query(ReservationTable).filter(ReservationTable.reservation_id == item.id).delete(synchronize_session=False)
        db.flush()
        db.add_all([ReservationTable(reservation_id=item.id, table_id=table_id) for table_id in payload.table_ids])
        item.seating_assigned_at = datetime.now(timezone.utc)
        item.seating_assigned_by = manager.id
        table_numbers = ", ".join(tables[table_id].table_number for table_id in payload.table_ids)
        db.add(
            ReservationStatusEvent(
                reservation_id=item.id,
                previous_status=item.status,
                new_status=item.status,
                trigger="seating_assigned",
                actor_id=manager.id,
                actor_role="MANAGER",
                reason=f"Table {table_numbers}",
                metadata_json={
                    "allocation_type": item.allocation_type,
                    "previous_table_ids": [str(table_id) for table_id in previous_ids],
                    "table_ids": [str(table_id) for table_id in payload.table_ids],
                },
            )
        )
        db.add(
            RealtimeEvent(
                user_id=item.user_id,
                restaurant_id=item.restaurant_id,
                event_type="booking.updated",
                resource_id=str(item.id),
                data={"status": item.status, "seating_status": "ASSIGNED"},
            )
        )
        customer = db.get(User, item.user_id)
        if customer is not None:
            create_notification(
                db,
                customer,
                notification_type="reservation.seating_assigned",
                category=NotificationCategory.RESERVATION,
                title="Your table is assigned",
                message=f"{restaurant.name} assigned table {table_numbers} to your reservation.",
                restaurant_id=item.restaurant_id,
                entity_type="reservation",
                entity_id=item.id,
                action_url=f"/customer/profile/reservations/{item.id}",
                dedupe_key=f"reservation:{item.id}:seating:{','.join(sorted(str(t) for t in payload.table_ids))}",
            )
        released = set(previous_ids) - set(payload.table_ids)
        if released:
            enqueue_capacity_event(
                db, item.restaurant_id, item.reservation_date, "seating.reassigned", source_reservation_id=item.id
            )
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        if is_table_overlap_violation(exc):
            raise HTTPException(status_code=409, detail=TABLE_TAKEN_DETAIL) from exc
        raise
    if released:
        background_tasks.add_task(process_released_capacity)
    db.refresh(item)
    return reservation_data(item, db)


@chef_router.get("/upcoming")
def chef_upcoming(chef: User = Depends(current_chef), db: Session = Depends(get_db)) -> list[dict]:
    restaurant = restaurant_for_staff(chef, db)
    today = datetime.now(RESTAURANT_TIMEZONE).date()
    items = (
        db.query(Reservation)
        .filter(
            Reservation.restaurant_id == restaurant.id,
            Reservation.reservation_date >= today,
            Reservation.status.in_((ReservationStatus.CONFIRMED, ReservationStatus.SEATED)),
        )
        .order_by(Reservation.reservation_date, Reservation.start_time)
        .all()
    )
    return reservations_data(items, db)
