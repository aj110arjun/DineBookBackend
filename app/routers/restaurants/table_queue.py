"""Table Queue, Flexi Seating policy and seating-capacity APIs.

Routers by audience (registered in ``app/main.py``):

* ``customer_router``  — ``/api/customer/table-queue``: join, list, leave, accept/decline offers.
* ``manager_router``   — ``/api/manager/table-queue``: queue dashboard, manual promotion, removal, priority,
  promotion history.
* ``policy_router``    — ``/api/manager/seating``: reservation policy (Flexi Seating / Table Queue) and
  capacity monitor.

Business rules live in ``app/services/table_queue.py`` and
``app/services/seating_allocation.py``; these handlers validate, scope to the
caller's restaurant and commit.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, time, timezone
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query, Response, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from app.db.database import get_db
from app.models.payment_values import PaymentMethod
from app.models.reservation import BLOCKING_RESERVATION_STATUSES, Reservation, ReservationStatus
from app.models.restaurant import Restaurant, RestaurantStatus
from app.models.seating import (
    ACTIVE_QUEUE_STATUSES,
    AllocationType,
    QueueEntryStatus,
    QueuePriorityMode,
    QueuePromotion,
    QueueSkipPolicy,
    RestaurantReservationPolicy,
    TableQueueEntry,
)
from app.models.user import User
from app.routers.auth.customer_auth import current_customer
from app.routers.auth.manager_auth import current_manager
from app.routers.restaurants.reservations import (
    IDEMPOTENCY_KEY_PATTERN,
    RESTAURANT_TIMEZONE,
    checkout_payload,
    online_payment_total,
    reservation_data,
    restaurant_for_staff,
    within_operating_hours,
)
from app.services import razorpay
from app.services.reservation_booking import cancel_reservation_record, hold_expired
from app.services.seating_allocation import (
    PolicyView,
    flexi_committed_guests,
    is_public,
    lock_policy,
    slot_window,
)
from app.services.table_queue import (
    JoinRequest,
    accept_offer_with_wallet,
    decline_offer,
    enqueue_restaurant_review,
    entry_payloads,
    join_queue,
    leave_queue,
    lock_customer_entry,
    move_entry,
    offered_reservation,
    promote_waiting_entries,
    promotion_payloads,
)
from app.services.table_recommendation import load_layout_tables, slot_statuses

customer_router = APIRouter(prefix="/api/customer/table-queue", tags=["table queue"])
manager_router = APIRouter(prefix="/api/manager/table-queue", tags=["manager table queue"])
policy_router = APIRouter(prefix="/api/manager/seating", tags=["manager seating"])


def process_released_capacity() -> None:
    """Run the reservation module's released-capacity processing (imported lazily to avoid a circular import)."""
    from app.routers.restaurants.reservations import process_released_capacity as run

    run()


def _reload_entry(db: Session, entry_id: uuid.UUID) -> TableQueueEntry:
    entry = db.get(TableQueueEntry, entry_id, populate_existing=True)
    if entry is None:
        raise HTTPException(status_code=404, detail="Table Queue entry not found.")
    return entry


# --------------------------------------------------------------------------- customer


class QueueJoin(BaseModel):
    """Request body for joining a restaurant's table queue for a slot."""

    restaurant_id: uuid.UUID
    reservation_date: date
    start_time: time
    duration_minutes: int = Field(default=90, ge=30, le=720)
    number_of_guests: int = Field(ge=1, le=16)
    notify_in_app: bool = True
    notify_email: bool = False

    @field_validator("start_time")
    @classmethod
    def local_slot(cls, value: time) -> time:
        if value.tzinfo is not None or value.second or value.microsecond:
            raise ValueError("Choose a local time with minute precision and no timezone offset.")
        return value


class QueueNotificationPreferences(BaseModel):
    """Request body for changing how a queued customer is notified."""

    notify_in_app: bool | None = None
    notify_email: bool | None = None


class OfferAcceptance(BaseModel):
    """Request body for accepting a table offered from the queue."""

    payment_method: str = Field(default=PaymentMethod.WALLET.value, pattern="^(WALLET|RAZORPAY)$")


@customer_router.post("", status_code=status.HTTP_201_CREATED)
def join_table_queue(
    payload: QueueJoin,
    response: Response,
    customer: User = Depends(current_customer),
    db: Session = Depends(get_db),
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", pattern=IDEMPOTENCY_KEY_PATTERN)] = None,
) -> dict:
    """Join the restaurant's Table Queue for a slot that has no table or Flexi Seating left."""
    now = datetime.now(RESTAURANT_TIMEZONE)
    if payload.reservation_date <= now.date():
        raise HTTPException(status_code=422, detail="Reservations must be made at least one day in advance.")
    restaurant = (
        db.query(Restaurant)
        .filter(Restaurant.id == payload.restaurant_id, Restaurant.status == RestaurantStatus.APPROVED)
        .first()
    )
    if restaurant is None:
        raise HTTPException(status_code=404, detail="Restaurant not found.")
    window = slot_window(payload.reservation_date, payload.start_time, payload.duration_minutes)
    if not within_operating_hours(db, restaurant.id, payload.reservation_date, payload.start_time, window.end):
        raise HTTPException(
            status_code=409, detail="The restaurant is closed or this time is outside its operating hours."
        )
    entry, replayed = join_queue(
        db,
        customer,
        JoinRequest(
            restaurant_id=restaurant.id,
            requested_date=payload.reservation_date,
            start_time=payload.start_time,
            duration_minutes=payload.duration_minutes,
            party_size=payload.number_of_guests,
            notify_in_app=payload.notify_in_app,
            notify_email=payload.notify_email,
            client_request_key=idempotency_key,
        ),
    )
    db.commit()
    if replayed:
        response.status_code = status.HTTP_200_OK
        response.headers["Idempotent-Replayed"] = "true"
    return entry_payloads(db, [entry])[0]


@customer_router.get("")
def my_table_queue(
    customer: User = Depends(current_customer),
    db: Session = Depends(get_db),
    scope: str = Query("active", pattern="^(active|all)$"),
) -> list[dict]:
    """List the customer's table-queue entries (active only, or all)."""
    query = db.query(TableQueueEntry).filter(TableQueueEntry.user_id == customer.id)
    if scope == "active":
        query = query.filter(TableQueueEntry.status.in_([s.value for s in ACTIVE_QUEUE_STATUSES]))
    entries = query.order_by(TableQueueEntry.created_at.desc()).limit(100).all()
    return entry_payloads(db, entries)


@customer_router.get("/{entry_id}")
def my_table_queue_entry(
    entry_id: uuid.UUID, customer: User = Depends(current_customer), db: Session = Depends(get_db)
) -> dict:
    """Return one of the customer's table-queue entries."""
    entry = (
        db.query(TableQueueEntry).filter(TableQueueEntry.id == entry_id, TableQueueEntry.user_id == customer.id).first()
    )
    if entry is None:
        raise HTTPException(status_code=404, detail="Table Queue entry not found.")
    return entry_payloads(db, [entry])[0]


@customer_router.patch("/{entry_id}/notifications")
def update_queue_notifications(
    entry_id: uuid.UUID,
    payload: QueueNotificationPreferences,
    customer: User = Depends(current_customer),
    db: Session = Depends(get_db),
) -> dict:
    """Change how the customer is notified about a queue entry."""
    entry = lock_customer_entry(db, customer, entry_id)
    changes = payload.model_dump(exclude_unset=True)
    for field, value in changes.items():
        if value is not None:
            setattr(entry, field, value)
    db.commit()
    return entry_payloads(db, [entry])[0]


@customer_router.post("/{entry_id}/leave")
def leave_table_queue(
    entry_id: uuid.UUID,
    background_tasks: BackgroundTasks,
    customer: User = Depends(current_customer),
    db: Session = Depends(get_db),
) -> dict:
    """Leave the table queue."""
    entry = leave_queue(db, customer, entry_id)
    db.commit()
    background_tasks.add_task(process_released_capacity)
    return entry_payloads(db, [entry])[0]


@customer_router.post("/{entry_id}/decline")
def decline_table_offer(
    entry_id: uuid.UUID,
    background_tasks: BackgroundTasks,
    customer: User = Depends(current_customer),
    db: Session = Depends(get_db),
) -> dict:
    """Decline a table offered from the queue."""
    entry = decline_offer(db, customer, entry_id)
    db.commit()
    background_tasks.add_task(process_released_capacity)
    return entry_payloads(db, [entry])[0]


@customer_router.post("/{entry_id}/accept")
def accept_table_offer(
    entry_id: uuid.UUID,
    payload: OfferAcceptance,
    customer: User = Depends(current_customer),
    db: Session = Depends(get_db),
) -> dict:
    """Accept an offered table: wallet confirms at once; Razorpay returns a checkout for the offer hold.

    Razorpay payments are then confirmed by the existing
    ``POST /api/customer/reservations/{id}/payment/verify`` (or the webhook).
    """
    if payload.payment_method == PaymentMethod.WALLET.value:
        item = accept_offer_with_wallet(db, customer, entry_id)
        db.commit()
        db.refresh(item)
        return {
            "entry": entry_payloads(db, [_reload_entry(db, entry_id)])[0],
            "reservation": reservation_data(item, db, audience="customer"),
        }

    offer = offered_reservation(db, entry_id, lock=True)
    entry = lock_customer_entry(db, customer, entry_id)
    if offer is None or entry.status != QueueEntryStatus.OFFERED.value:
        raise HTTPException(status_code=409, detail="This table offer is no longer open.")
    item = offer
    if hold_expired(item) or item.status != ReservationStatus.PENDING_PAYMENT:
        raise HTTPException(status_code=409, detail="This table offer has expired and the table was released.")
    restaurant = db.get(Restaurant, item.restaurant_id)
    amount = online_payment_total(item)
    if amount < 1:
        raise HTTPException(
            status_code=422, detail="This booking has no online fee. Accept it with the DineBook wallet."
        )
    minor_units = razorpay.to_minor_units(amount)
    if item.razorpay_order_id:
        result = {
            "entry": entry_payloads(db, [entry])[0],
            "reservation": reservation_data(item, db, audience="customer"),
        }
        result["payment_checkout"] = checkout_payload(item, restaurant, item.razorpay_order_id, minor_units)
        db.commit()
        return result
    item.payment_method = PaymentMethod.RAZORPAY
    reservation_id = item.id
    db.commit()  # no lock is held during the provider call
    provider_order = razorpay.api_request(
        "POST",
        "orders",
        {
            "amount": minor_units,
            "currency": "INR",
            "receipt": f"reservation_{reservation_id.hex[:32]}",
            "notes": {"reservation_id": str(reservation_id), "customer_id": str(customer.id)},
        },
    )
    if provider_order.get("currency") != "INR" or int(provider_order.get("amount", -1)) != minor_units:
        raise HTTPException(status_code=502, detail="The provider returned an unexpected payment amount.")
    locked = db.query(Reservation).filter(Reservation.id == reservation_id).populate_existing().with_for_update().one()
    if locked.razorpay_order_id is None:
        locked.razorpay_order_id = provider_order["id"]
    order_id = locked.razorpay_order_id
    db.commit()
    db.refresh(locked)
    entry = _reload_entry(db, entry_id)
    return {
        "entry": entry_payloads(db, [entry])[0],
        "reservation": reservation_data(locked, db, audience="customer"),
        "payment_checkout": checkout_payload(locked, restaurant, order_id, minor_units),
    }


# --------------------------------------------------------------------------- manager queue


class QueuePriorityUpdate(BaseModel):
    """Request body for changing a queue entry's priority."""

    priority: int = Field(ge=-100, le=100)


class QueueRemoval(BaseModel):
    """Request body for removing a party from the queue, with a reason."""

    reason: str | None = Field(default=None, max_length=300)


def _manager_entry(db: Session, restaurant: Restaurant, entry_id: uuid.UUID, *, lock: bool) -> TableQueueEntry:
    query = db.query(TableQueueEntry).filter(
        TableQueueEntry.id == entry_id, TableQueueEntry.restaurant_id == restaurant.id
    )
    entry = (query.populate_existing().with_for_update() if lock else query).first()
    if entry is None:
        raise HTTPException(status_code=404, detail="Table Queue entry not found for this restaurant.")
    return entry


@manager_router.get("")
def manager_table_queue(
    manager: User = Depends(current_manager),
    db: Session = Depends(get_db),
    service_date: date | None = Query(default=None, alias="date"),
    scope: str = Query("active", pattern="^(active|all)$"),
) -> dict:
    """Return the manager's table queue for a service date, with the seating policy."""
    restaurant = restaurant_for_staff(manager, db)
    policy = PolicyView.of(db.get(RestaurantReservationPolicy, restaurant.id))
    query = db.query(TableQueueEntry).filter(TableQueueEntry.restaurant_id == restaurant.id)
    if service_date is not None:
        query = query.filter(TableQueueEntry.requested_date == service_date)
    else:
        query = query.filter(TableQueueEntry.requested_date >= datetime.now(RESTAURANT_TIMEZONE).date())
    if scope == "active":
        query = query.filter(TableQueueEntry.status.in_([s.value for s in ACTIVE_QUEUE_STATUSES]))
    entries = query.order_by(TableQueueEntry.requested_date, TableQueueEntry.sequence).limit(500).all()
    payloads = entry_payloads(db, entries, for_staff=True)
    payloads.sort(
        key=lambda item: (item["requested_date"], item["position"] is None, item["position"] or 0, item["reference"])
    )
    return {"policy": policy.as_dict(), "entries": payloads}


@manager_router.get("/promotions")
def manager_promotion_history(
    manager: User = Depends(current_manager),
    db: Session = Depends(get_db),
    entry_id: uuid.UUID | None = None,
    limit: int = Query(100, ge=1, le=500),
) -> list[dict]:
    """Return the history of queue promotions at the manager's restaurant."""
    restaurant = restaurant_for_staff(manager, db)
    query = db.query(QueuePromotion).filter(QueuePromotion.restaurant_id == restaurant.id)
    if entry_id is not None:
        query = query.filter(QueuePromotion.queue_entry_id == entry_id)
    return promotion_payloads(db, query.order_by(QueuePromotion.created_at.desc()).limit(limit).all())


@manager_router.post("/{entry_id}/promote")
def manager_promote_entry(
    entry_id: uuid.UUID, manager: User = Depends(current_manager), db: Session = Depends(get_db)
) -> dict:
    """Offer capacity to one waiting entry now (bypassing queue order is recorded on the earlier entries)."""
    restaurant = restaurant_for_staff(manager, db)
    entry = _manager_entry(db, restaurant, entry_id, lock=False)
    if entry.status != QueueEntryStatus.WAITING.value:
        raise HTTPException(status_code=409, detail="Only waiting entries can be offered a table.")
    result = promote_waiting_entries(db, restaurant.id, entry.requested_date, actor=manager, only_entry_id=entry.id)
    if not result.offered:
        db.rollback()
        raise HTTPException(
            status_code=409, detail="No table or Flexi Seating capacity can seat this party at the requested time."
        )
    db.commit()
    return entry_payloads(db, [_reload_entry(db, entry_id)], for_staff=True)[0]


@manager_router.post("/{entry_id}/remove")
def manager_remove_entry(
    entry_id: uuid.UUID,
    background_tasks: BackgroundTasks,
    payload: QueueRemoval | None = None,
    manager: User = Depends(current_manager),
    db: Session = Depends(get_db),
) -> dict:
    """Remove a party from the queue as a manager."""
    restaurant = restaurant_for_staff(manager, db)
    reason = (payload.reason.strip() if payload and payload.reason else None) or "Removed by the restaurant."
    item = offered_reservation(db, entry_id, lock=True)  # lock order: reservation before entry
    entry = _manager_entry(db, restaurant, entry_id, lock=True)
    if entry.status == QueueEntryStatus.WAITING.value:
        move_entry(entry, QueueEntryStatus.REMOVED, reason)
    elif entry.status == QueueEntryStatus.OFFERED.value and item is not None:
        cancel_reservation_record(db, item, manager, reason, full_refund=True)
    elif entry.status != QueueEntryStatus.REMOVED.value:
        raise HTTPException(status_code=409, detail="This queue entry is already closed.")
    db.commit()
    background_tasks.add_task(process_released_capacity)
    return entry_payloads(db, [entry], for_staff=True)[0]


@manager_router.patch("/{entry_id}/priority")
def manager_set_priority(
    entry_id: uuid.UUID,
    payload: QueuePriorityUpdate,
    manager: User = Depends(current_manager),
    db: Session = Depends(get_db),
) -> dict:
    """Change a queue entry's priority as a manager."""
    restaurant = restaurant_for_staff(manager, db)
    policy = PolicyView.of(db.get(RestaurantReservationPolicy, restaurant.id))
    if policy.queue_priority_mode != QueuePriorityMode.PRIORITY.value:
        raise HTTPException(status_code=409, detail="Switch the queue to priority ordering before setting priorities.")
    entry = _manager_entry(db, restaurant, entry_id, lock=True)
    if entry.status != QueueEntryStatus.WAITING.value:
        raise HTTPException(status_code=409, detail="Only waiting entries can be re-prioritised.")
    entry.priority = payload.priority
    db.commit()
    return entry_payloads(db, [entry], for_staff=True)[0]


# --------------------------------------------------------------------------- policy & capacity


class ReservationPolicyUpdate(BaseModel):
    """Request body for updating the restaurant's flexi-seating and table-queue policy."""

    flexi_enabled: bool | None = None
    flexi_max_guests: int | None = Field(default=None, ge=0, le=1000)
    queue_enabled: bool | None = None
    queue_max_entries: int | None = Field(default=None, ge=1, le=500)
    promotion_window_minutes: int | None = Field(default=None, ge=5, le=1440)
    queue_cutoff_minutes: int | None = Field(default=None, ge=0, le=1440)
    queue_priority_mode: str | None = Field(default=None, pattern="^(FIFO|PRIORITY)$")
    queue_skip_policy: str | None = Field(default=None, pattern="^(SKIP_UNFIT|STRICT)$")


def _policy_response(db: Session, restaurant: Restaurant, policy: PolicyView) -> dict:
    tables = load_layout_tables(db, restaurant.id)
    held = [table for table in tables if table.reserved_for_flexi]
    return {
        **policy.as_dict(),
        "total_seats": sum(int(table.capacity) for table in tables if table.status != "maintenance"),
        "flexi_held_tables": [
            {"id": str(table.id), "table_number": table.table_number, "capacity": table.capacity} for table in held
        ],
        "flexi_held_seats": sum(int(table.capacity) for table in held),
        "priority_modes": [mode.value for mode in QueuePriorityMode],
        "skip_policies": [policy.value for policy in QueueSkipPolicy],
    }


@policy_router.get("/policy")
def get_reservation_policy(manager: User = Depends(current_manager), db: Session = Depends(get_db)) -> dict:
    """Return the restaurant's flexi-seating and table-queue policy."""
    restaurant = restaurant_for_staff(manager, db)
    return _policy_response(db, restaurant, PolicyView.of(db.get(RestaurantReservationPolicy, restaurant.id)))


@policy_router.put("/policy")
@policy_router.patch("/policy", include_in_schema=False)
def update_reservation_policy(
    payload: ReservationPolicyUpdate,
    background_tasks: BackgroundTasks,
    manager: User = Depends(current_manager),
    db: Session = Depends(get_db),
) -> dict:
    """Update Flexi Seating / Table Queue rules.

    Turning a feature off never cancels anything: confirmed Flexi Seating
    bookings keep their seats, and customers already waiting stay in the queue
    (new entries are refused). Changes that may add capacity trigger a queue review.
    """
    restaurant = restaurant_for_staff(manager, db)
    row = lock_policy(db, restaurant.id)
    changes = {key: value for key, value in payload.model_dump(exclude_unset=True).items() if value is not None}
    for field, value in changes.items():
        setattr(row, field, value)
    row.updated_at = datetime.now(timezone.utc)
    policy = PolicyView.of(row)
    if policy.flexi_enabled and policy.flexi_max_guests == 0 and "flexi_enabled" in changes:
        raise HTTPException(status_code=422, detail="Set how many guests Flexi Seating may cover before enabling it.")
    enqueue_restaurant_review(db, restaurant.id, "policy.updated")
    db.commit()
    background_tasks.add_task(process_released_capacity)
    return _policy_response(db, restaurant, policy)


@policy_router.get("/capacity")
def seating_capacity(
    service_date: date = Query(alias="date"),
    duration_minutes: int = Query(90, ge=30, le=720),
    manager: User = Depends(current_manager),
    db: Session = Depends(get_db),
) -> dict:
    """Per-slot seat inventory: confirmed, held, Flexi Seating commitments and queue demand."""
    from app.routers.restaurants.reservations import candidate_start_times

    restaurant = restaurant_for_staff(manager, db)
    policy = PolicyView.of(db.get(RestaurantReservationPolicy, restaurant.id))
    tables = load_layout_tables(db, restaurant.id)
    bookable = [table for table in tables if table.status != "maintenance"]
    total_seats = sum(int(table.capacity) for table in bookable)
    waiting = (
        db.query(TableQueueEntry)
        .filter(
            TableQueueEntry.restaurant_id == restaurant.id,
            TableQueueEntry.requested_date == service_date,
            TableQueueEntry.status.in_([s.value for s in ACTIVE_QUEUE_STATUSES]),
        )
        .all()
    )
    slots = []
    for start in candidate_start_times(db, restaurant.id, service_date, duration_minutes):
        window = slot_window(service_date, start, duration_minutes)
        statuses = slot_statuses(db, bookable, service_date, start, duration_minutes)
        free_public = sum(
            int(t.capacity) for t in bookable if statuses.get(t.id) == "available" and is_public(t, policy)
        )
        free_held = sum(
            int(t.capacity) for t in bookable if statuses.get(t.id) == "available" and not is_public(t, policy)
        )
        occupied = sum(int(t.capacity) for t in bookable if statuses.get(t.id) != "available")
        committed = flexi_committed_guests(db, restaurant.id, window) if policy.flexi_enabled else 0
        demand = [
            entry
            for entry in waiting
            if slot_window(entry.requested_date, entry.start_time, entry.duration_minutes).begins < window.finishes
            and window.begins < slot_window(entry.requested_date, entry.start_time, entry.duration_minutes).finishes
        ]
        slots.append(
            {
                "start_time": start.strftime("%H:%M"),
                "end_time": window.end.strftime("%H:%M"),
                "total_seats": total_seats,
                "booked_seats": occupied,
                "free_public_seats": free_public,
                "free_flexi_held_seats": free_held,
                "flexi_committed_guests": committed,
                "flexi_limit": policy.flexi_max_guests if policy.flexi_enabled else 0,
                "flexi_remaining_guests": max(0, policy.flexi_max_guests - committed) if policy.flexi_enabled else 0,
                "queue_waiting_parties": len(demand),
                "queue_waiting_guests": sum(entry.party_size for entry in demand),
            }
        )
    flexi_rows = (
        db.query(Reservation)
        .filter(
            Reservation.restaurant_id == restaurant.id,
            Reservation.reservation_date == service_date,
            Reservation.allocation_type == AllocationType.FLEXI.value,
            Reservation.status.in_(BLOCKING_RESERVATION_STATUSES),
        )
        .order_by(Reservation.start_time)
        .all()
    )
    flexi_rows = [item for item in flexi_rows if not hold_expired(item)]
    return {
        "date": service_date.isoformat(),
        "policy": policy.as_dict(),
        "slots": slots,
        "flexi_reservations": [reservation_data(item, db, include_orders=False) for item in flexi_rows],
    }


__all__ = ["customer_router", "manager_router", "policy_router"]
