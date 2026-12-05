"""Table Queue: database-backed admission, ordering, automatic promotion and offers.

Nothing here lives in process memory: entries are rows in ``table_queue_entries``
and released capacity is a row in ``capacity_events`` (transactional outbox),
so any number of API workers can admit, promote and expire concurrently.

Lock order (extends the one in ``reservation_booking``)::

    reservation row → queue entry row → restaurant policy row → table rows → wallet rows → restaurant row

* Admission and promotion serialise per restaurant on the policy row
  (``seating_allocation.lock_policy``).
* Promotion secures capacity by inserting a real ``PENDING_PAYMENT`` booking
  with ``hold_expires_at`` = offer deadline, so the offered tables are blocked
  by the same row locks and exclusion constraint as any booking, and the
  existing hold-expiry worker releases them when the offer lapses.
* ``uq_reservations_queue_entry`` makes promotion idempotent: one entry can be
  offered capacity at most once, however many workers race.

Queue order: ``(-priority, sequence)`` in PRIORITY mode, ``sequence`` in FIFO
mode (``sequence`` is a database sequence, so arrival order is global and
gap-tolerant). Positions are derived on read — O(q log q) for the q active
entries of one restaurant and date (q ≤ ``queue_max_entries``).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.notifications import NotificationCategory, NotificationPriority
from app.models.payment_values import PaymentMethod, PaymentStatus
from app.models.reservation import Reservation, ReservationFulfillmentType, ReservationStatus, ReservationTable
from app.models.restaurant import Restaurant
from app.models.seating import (
    ACTIVE_QUEUE_STATUSES,
    CapacityEvent,
    CapacityEventStatus,
    PromotionOutcome,
    QueueEntryStatus,
    QueuePriorityMode,
    QueuePromotion,
    QueueSkipPolicy,
    RestaurantReservationPolicy,
    TableQueueEntry,
)
from app.models.user import User, UserRole
from app.models.wallet import WalletAccount, WalletTransaction, WalletTransactionType
from app.services.notifications import create_notification, notify_wallet_transaction
from app.services.reservation_pricing import reservation_fee_quote
from app.services.seating_allocation import (
    FLEXI_SEATING,
    TABLE_CONFIRMED,
    PolicyView,
    SlotWindow,
    allocate_tables_locked,
    lock_policy,
    queue_admission,
    queue_closes_at,
    slot_plan,
    slot_window,
)

logger = logging.getLogger(__name__)

QUEUE_ACTION_URL = "/customer/profile/table-queue"
STATUS_LABELS = {
    QueueEntryStatus.WAITING.value: "Waiting in Table Queue",
    QueueEntryStatus.OFFERED.value: "Table offered — respond before the deadline",
    QueueEntryStatus.ACCEPTED.value: "Booked from Table Queue",
    QueueEntryStatus.DECLINED.value: "Offer declined",
    QueueEntryStatus.EXPIRED.value: "Expired",
    QueueEntryStatus.WITHDRAWN.value: "Left the queue",
    QueueEntryStatus.REMOVED.value: "Removed by the restaurant",
}
TERMINAL_QUEUE_STATUSES = frozenset(
    status.value for status in QueueEntryStatus if status not in (QueueEntryStatus.WAITING, QueueEntryStatus.OFFERED)
)
# Allowed queue-entry transitions (validated by ``_move``).
QUEUE_TRANSITIONS: dict[str, frozenset[str]] = {
    QueueEntryStatus.WAITING.value: frozenset(
        {
            QueueEntryStatus.OFFERED.value,
            QueueEntryStatus.WITHDRAWN.value,
            QueueEntryStatus.EXPIRED.value,
            QueueEntryStatus.REMOVED.value,
        }
    ),
    QueueEntryStatus.OFFERED.value: frozenset(
        {
            QueueEntryStatus.ACCEPTED.value,
            QueueEntryStatus.DECLINED.value,
            QueueEntryStatus.EXPIRED.value,
            QueueEntryStatus.REMOVED.value,
        }
    ),
    # A payment captured after an offer lapsed still confirms the booking if its tables are free.
    QueueEntryStatus.EXPIRED.value: frozenset({QueueEntryStatus.ACCEPTED.value}),
}
MIN_OFFER_SECONDS = 120
RELEASING_TARGETS = frozenset(
    {
        ReservationStatus.CANCELLED.value,
        ReservationStatus.EXPIRED.value,
        ReservationStatus.REJECTED.value,
        ReservationStatus.NO_SHOW.value,
        ReservationStatus.COMPLETED.value,
    }
)
HOLDING_SOURCES = frozenset(
    {ReservationStatus.PENDING_PAYMENT.value, ReservationStatus.CONFIRMED.value, ReservationStatus.SEATED.value}
)


class InvalidQueueTransition(ValueError):
    """Raised when a queue entry cannot move to the requested status."""

    pass


def utcnow() -> datetime:
    """Return the current time as a timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


def _aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _iso(value: datetime | None) -> str | None:
    aware = _aware(value)
    return aware.isoformat() if aware else None


def queue_reference(entry: TableQueueEntry) -> str:
    """Return the customer-facing reference of a queue entry."""
    return f"TQ-{entry.sequence}"


def can_move(current: str, target: str) -> bool:
    """Return whether a queue entry may move from ``current`` to ``target``."""
    return target in QUEUE_TRANSITIONS.get(current, frozenset())


def _move(entry: TableQueueEntry, target: QueueEntryStatus, reason: str | None = None) -> None:
    if not can_move(entry.status, target.value):
        raise InvalidQueueTransition(f"Queue entry cannot move from {entry.status} to {target.value}.")
    entry.status = target.value
    entry.status_reason = reason[:300] if reason else None
    if target.value in TERMINAL_QUEUE_STATUSES:
        entry.resolved_at = utcnow()


move_entry = _move


def entry_window(entry: TableQueueEntry) -> SlotWindow:
    """Return the slot window a queue entry is waiting for."""
    return slot_window(entry.requested_date, entry.start_time, entry.duration_minutes)


def windows_overlap(first: SlotWindow, second: SlotWindow) -> bool:
    """Return whether two slot windows overlap."""
    return first.begins < second.finishes and second.begins < first.finishes


def order_key(entry: TableQueueEntry, priority_mode: str) -> tuple[int, int]:
    """Queue order: arrival (FIFO), or priority first then arrival (PRIORITY)."""
    priority = -int(entry.priority or 0) if priority_mode == QueuePriorityMode.PRIORITY.value else 0
    return (priority, int(entry.sequence))


def waiting_positions(entries: Iterable[TableQueueEntry], priority_mode: str) -> dict[uuid.UUID, int]:
    """1-based positions of WAITING entries (one restaurant and date). O(q log q)."""
    waiting = sorted(
        (entry for entry in entries if entry.status == QueueEntryStatus.WAITING.value),
        key=lambda entry: order_key(entry, priority_mode),
    )
    return {entry.id: index + 1 for index, entry in enumerate(waiting)}


# --------------------------------------------------------------------------- notifications


def _notify(
    db: Session,
    entry: TableQueueEntry,
    notification_type: str,
    title: str,
    message: str,
    *,
    dedupe: str,
    priority: str = NotificationPriority.NORMAL.value,
    metadata: dict | None = None,
) -> None:
    if not entry.notify_in_app and notification_type not in {"table_queue.offer", "table_queue.offer_expired"}:
        return  # offers and their expiry are always shown: they need a response
    customer = db.get(User, entry.user_id)
    if customer is None:
        return
    create_notification(
        db,
        customer,
        notification_type=notification_type,
        category=NotificationCategory.RESERVATION,
        title=title,
        message=message,
        restaurant_id=entry.restaurant_id,
        entity_type="table_queue_entry",
        entity_id=entry.id,
        action_url=QUEUE_ACTION_URL,
        priority=priority,
        dedupe_key=f"table-queue:{entry.id}:{dedupe}",
        metadata={"queue_reference": queue_reference(entry), **(metadata or {})},
    )


def _restaurant_name(db: Session, restaurant_id: uuid.UUID) -> str:
    restaurant = db.get(Restaurant, restaurant_id)
    return restaurant.name if restaurant else "the restaurant"


def _slot_label(entry: TableQueueEntry) -> str:
    return f"{entry.requested_date.strftime('%d %b')} at {entry.start_time.strftime('%I:%M %p').lstrip('0')}"


# --------------------------------------------------------------------------- capacity outbox


def enqueue_capacity_event(
    db: Session,
    restaurant_id: uuid.UUID,
    service_date: date,
    reason: str,
    *,
    dedupe_key: str | None = None,
    source_reservation_id: uuid.UUID | None = None,
) -> None:
    """Record (in the caller's transaction) that capacity may have opened up. Idempotent per ``dedupe_key``."""
    db.execute(
        pg_insert(CapacityEvent)
        .values(
            restaurant_id=restaurant_id,
            service_date=service_date,
            reason=reason[:60],
            source_reservation_id=source_reservation_id,
            dedupe_key=(dedupe_key or f"{reason}:{uuid.uuid4()}")[:160],
            status=CapacityEventStatus.PENDING.value,
            available_at=utcnow(),
            created_at=utcnow(),
        )
        .on_conflict_do_nothing(index_elements=["dedupe_key"])
    )


def enqueue_restaurant_review(db: Session, restaurant_id: uuid.UUID, reason: str) -> int:
    """Queue a capacity review for every date that has waiting entries (policy/table changes)."""
    days = [
        day
        for (day,) in db.query(TableQueueEntry.requested_date)
        .filter(
            TableQueueEntry.restaurant_id == restaurant_id,
            TableQueueEntry.status == QueueEntryStatus.WAITING.value,
        )
        .distinct()
    ]
    for day in days:
        enqueue_capacity_event(db, restaurant_id, day, reason)
    return len(days)


def on_reservation_status_change(
    db: Session, item: Reservation, previous_status: str | None, actor: User | None, reason: str | None
) -> None:
    """Outbox + queue-entry sync for every reservation status change (same transaction)."""
    new_status = str(getattr(item.status, "value", item.status))
    previous = str(getattr(previous_status, "value", previous_status)) if previous_status else None
    if previous in HOLDING_SOURCES and new_status in RELEASING_TARGETS:
        enqueue_capacity_event(
            db,
            item.restaurant_id,
            item.reservation_date,
            f"reservation.{new_status.lower()}",
            dedupe_key=f"reservation:{item.id}:{new_status}",
            source_reservation_id=item.id,
        )
    if item.queue_entry_id is None or previous is None:
        return
    entry = (
        db.query(TableQueueEntry)
        .filter(TableQueueEntry.id == item.queue_entry_id)
        .populate_existing()
        .with_for_update()
        .one_or_none()
    )
    if entry is None:
        return
    target: QueueEntryStatus | None = None
    outcome: PromotionOutcome | None = None
    message = None
    if new_status == ReservationStatus.CONFIRMED.value:
        target, outcome = QueueEntryStatus.ACCEPTED, PromotionOutcome.ACCEPTED
    elif new_status == ReservationStatus.EXPIRED.value:
        target, outcome = QueueEntryStatus.EXPIRED, PromotionOutcome.EXPIRED
        message = "The table offer was not accepted in time."
    elif new_status in (ReservationStatus.CANCELLED.value, ReservationStatus.REJECTED.value):
        by_staff = actor is not None and actor.role in (UserRole.MANAGER, UserRole.CHEF, UserRole.ADMIN)
        if by_staff:
            target, outcome = QueueEntryStatus.REMOVED, PromotionOutcome.DECLINED
            message = reason or "The restaurant withdrew the table offer."
        else:
            target, outcome = QueueEntryStatus.DECLINED, PromotionOutcome.DECLINED
            message = reason or "The table offer was declined."
    if target is None or outcome is None or not can_move(entry.status, target.value):
        return
    _move(entry, target, message)
    db.execute(
        update(QueuePromotion)
        .where(
            QueuePromotion.queue_entry_id == entry.id,
            QueuePromotion.reservation_id == item.id,
            QueuePromotion.outcome.in_([PromotionOutcome.OFFERED.value, PromotionOutcome.EXPIRED.value]),
        )
        .values(outcome=outcome.value, resolved_at=utcnow(), reason=message)
    )
    if target == QueueEntryStatus.ACCEPTED:
        _notify(
            db,
            entry,
            "table_queue.accepted",
            "Your Table Queue booking is confirmed",
            f"Your table at {_restaurant_name(db, entry.restaurant_id)} for {_slot_label(entry)} is confirmed.",
            dedupe="accepted",
        )
    elif target == QueueEntryStatus.EXPIRED:
        _notify(
            db,
            entry,
            "table_queue.offer_expired",
            "Your table offer expired",
            "The offered table was released because the offer was not accepted in time.",
            dedupe="offer-expired",
        )


# --------------------------------------------------------------------------- admission


@dataclass
class JoinRequest:
    """A validated request to join the table queue."""

    restaurant_id: uuid.UUID
    requested_date: date
    start_time: time
    duration_minutes: int
    party_size: int
    notify_in_app: bool = True
    notify_email: bool = False
    client_request_key: str | None = None


def _existing_for_key(db: Session, customer: User, key: str | None) -> TableQueueEntry | None:
    if not key:
        return None
    return (
        db.query(TableQueueEntry)
        .filter(TableQueueEntry.user_id == customer.id, TableQueueEntry.client_request_key == key)
        .populate_existing()
        .first()
    )


def join_queue(db: Session, customer: User, request: JoinRequest) -> tuple[TableQueueEntry, bool]:
    """Admit the customer to the Table Queue. Returns (entry, replayed).

    Rejected (409) when the queue is off/closed/full, when the customer already
    waits for this restaurant and date, or when a table or Flexi Seating is
    actually available (the customer should book it instead).
    """
    replay = _existing_for_key(db, customer, request.client_request_key)
    if replay is not None:
        return replay, True
    window = slot_window(request.requested_date, request.start_time, request.duration_minutes)
    policy = PolicyView.of(lock_policy(db, request.restaurant_id))  # per-restaurant admission mutex
    allowed, reason = queue_admission(db, request.restaurant_id, window, policy)
    if not allowed:
        db.rollback()
        raise HTTPException(status_code=409, detail=reason)
    duplicate = (
        db.query(TableQueueEntry.id)
        .filter(
            TableQueueEntry.restaurant_id == request.restaurant_id,
            TableQueueEntry.user_id == customer.id,
            TableQueueEntry.requested_date == request.requested_date,
            TableQueueEntry.status.in_([status.value for status in ACTIVE_QUEUE_STATUSES]),
        )
        .first()
    )
    if duplicate is not None:
        db.rollback()
        raise HTTPException(status_code=409, detail="You are already in this restaurant's Table Queue for this date.")
    plan, _, _ = slot_plan(db, request.restaurant_id, window, request.duration_minutes, request.party_size, policy)
    if plan.outcome in (TABLE_CONFIRMED, FLEXI_SEATING):
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="A table is available for this time, so there is no need to queue. Book it directly.",
        )
    entry = TableQueueEntry(
        restaurant_id=request.restaurant_id,
        user_id=customer.id,
        party_size=request.party_size,
        requested_date=request.requested_date,
        start_time=request.start_time,
        duration_minutes=request.duration_minutes,
        status=QueueEntryStatus.WAITING.value,
        notify_in_app=request.notify_in_app,
        notify_email=request.notify_email,
        client_request_key=request.client_request_key,
    )
    db.add(entry)
    try:
        db.flush()
    except IntegrityError as exc:  # concurrent duplicate join for the same customer/day
        db.rollback()
        replay = _existing_for_key(db, customer, request.client_request_key)
        if replay is not None:
            return replay, True
        raise HTTPException(
            status_code=409, detail="You are already in this restaurant's Table Queue for this date."
        ) from exc
    db.refresh(entry)
    position = waiting_positions(
        day_entries(db, request.restaurant_id, request.requested_date), policy.queue_priority_mode
    )
    _notify(
        db,
        entry,
        "table_queue.joined",
        "You joined the Table Queue",
        f"You are number {position.get(entry.id, '?')} in the Table Queue at "
        f"{_restaurant_name(db, entry.restaurant_id)} for {_slot_label(entry)}. "
        "We will offer you a table if one opens up.",
        dedupe="joined",
    )
    return entry, False


def day_entries(db: Session, restaurant_id: uuid.UUID, day: date) -> list[TableQueueEntry]:
    """Return a restaurant's queue entries for a day, in queue order."""
    return (
        db.query(TableQueueEntry)
        .filter(
            TableQueueEntry.restaurant_id == restaurant_id,
            TableQueueEntry.requested_date == day,
            TableQueueEntry.status.in_([status.value for status in ACTIVE_QUEUE_STATUSES]),
        )
        .all()
    )


def lock_customer_entry(db: Session, customer: User, entry_id: uuid.UUID) -> TableQueueEntry:
    """Lock and return one of the customer's queue entries, or raise 404."""
    entry = (
        db.query(TableQueueEntry)
        .filter(TableQueueEntry.id == entry_id, TableQueueEntry.user_id == customer.id)
        .populate_existing()
        .with_for_update()
        .one_or_none()
    )
    if entry is None:
        raise HTTPException(status_code=404, detail="Table Queue entry not found.")
    return entry


def offered_reservation(db: Session, entry_id: uuid.UUID, *, lock: bool) -> Reservation | None:
    """Return the held reservation offered to a queue entry, if any."""
    query = db.query(Reservation).filter(Reservation.queue_entry_id == entry_id).populate_existing()
    return (query.with_for_update() if lock else query).one_or_none()


def leave_queue(db: Session, customer: User, entry_id: uuid.UUID) -> TableQueueEntry:
    """Leave the queue (idempotent). An open offer is declined and its tables released."""
    from app.services.reservation_booking import cancel_reservation_record

    # Lock order: reservation row before the entry row.
    item = offered_reservation(db, entry_id, lock=True)
    entry = lock_customer_entry(db, customer, entry_id)
    if entry.status == QueueEntryStatus.WAITING.value:
        _move(entry, QueueEntryStatus.WITHDRAWN, "You left the Table Queue.")
        _notify_positions(db, entry.restaurant_id, entry.requested_date)
    elif entry.status == QueueEntryStatus.OFFERED.value and item is not None:
        cancel_reservation_record(db, item, customer, "You declined the table offer.")
    return entry


def decline_offer(db: Session, customer: User, entry_id: uuid.UUID) -> TableQueueEntry:
    """Decline a queue offer: release the held reservation and move the entry on."""
    from app.services.reservation_booking import cancel_reservation_record

    item = offered_reservation(db, entry_id, lock=True)
    entry = lock_customer_entry(db, customer, entry_id)
    if entry.status != QueueEntryStatus.OFFERED.value or item is None:
        if entry.status == QueueEntryStatus.DECLINED.value:
            return entry  # duplicate request
        raise HTTPException(status_code=409, detail="There is no open table offer for this queue entry.")
    cancel_reservation_record(db, item, customer, "You declined the table offer.")
    return entry


def accept_offer_with_wallet(db: Session, customer: User, entry_id: uuid.UUID) -> Reservation:
    """Confirm an offered booking by paying its fee from the DineBook wallet (idempotent)."""
    from app.services.reservation_booking import (
        _mark_paid,
        expire_hold,
        hold_expired,
        record_reservation_event,
        reservation_code,
    )
    from app.services.reservation_state import transition

    item = offered_reservation(db, entry_id, lock=True)
    entry = lock_customer_entry(db, customer, entry_id)
    if item is None:
        raise HTTPException(status_code=409, detail="There is no open table offer for this queue entry.")
    if entry.status == QueueEntryStatus.ACCEPTED.value and item.status == ReservationStatus.CONFIRMED:
        return item  # duplicate accept
    if entry.status != QueueEntryStatus.OFFERED.value or item.status != ReservationStatus.PENDING_PAYMENT:
        raise HTTPException(status_code=409, detail="This table offer is no longer open.")
    if hold_expired(item):
        expire_hold(db, item)
        db.commit()
        raise HTTPException(status_code=409, detail="This table offer has expired and the table was released.")
    fee = Decimal(item.fee_amount)
    if fee > 0:
        wallet = db.query(WalletAccount).filter(WalletAccount.user_id == customer.id).with_for_update().first()
        if wallet is None or Decimal(wallet.balance) < fee:
            db.rollback()
            raise HTTPException(status_code=409, detail="Your wallet balance must cover the reservation fee.")
        wallet.balance = Decimal(wallet.balance) - fee
        transaction = WalletTransaction(
            user_id=customer.id,
            reservation_id=item.id,
            amount=-fee,
            transaction_type=WalletTransactionType.DEBIT,
            description=f"Reservation at {_restaurant_name(db, item.restaurant_id)} (Table Queue)",
        )
        db.add(transaction)
        db.flush()
        notify_wallet_transaction(db, transaction)
    previous = item.status
    item.payment_method = PaymentMethod.WALLET
    if fee > 0:
        _mark_paid(db, item, payment_id=None, label="DineBook wallet", include_preorder=False)
    else:
        item.payment_status = PaymentStatus.PAID
        item.paid_at = utcnow()
    transition(item, ReservationStatus.CONFIRMED)
    record_reservation_event(db, item, previous, customer, trigger="queue_offer_accepted")
    logger.info("Queue offer %s accepted for reservation %s", entry.id, reservation_code(item))
    return item


# --------------------------------------------------------------------------- promotion


@dataclass
class PromotionResult:
    """Counts of queue entries offered, skipped and expired in one promotion run."""

    offered: list[TableQueueEntry]
    skipped: int = 0
    expired: int = 0


def _record_skip(
    db: Session, entry: TableQueueEntry, reason: str, capacity_event_id: int | None, actor: User | None
) -> None:
    db.add(
        QueuePromotion(
            queue_entry_id=entry.id,
            restaurant_id=entry.restaurant_id,
            capacity_event_id=capacity_event_id,
            outcome=PromotionOutcome.SKIPPED.value,
            reason=reason[:300],
            actor_id=actor.id if actor else None,
        )
    )


def _offer(
    db: Session,
    entry: TableQueueEntry,
    policy: PolicyView,
    allocation,
    *,
    deadline: datetime,
    capacity_event_id: int | None,
    actor: User | None,
    reason: str | None = None,
) -> Reservation:
    from app.services.reservation_booking import record_reservation_event

    window = entry_window(entry)
    quote = reservation_fee_quote(allocation.tables, entry.duration_minutes)
    item = Reservation(
        user_id=entry.user_id,
        restaurant_id=entry.restaurant_id,
        reservation_date=entry.requested_date,
        start_time=entry.start_time,
        end_time=window.end,
        number_of_guests=entry.party_size,
        status=ReservationStatus.PENDING_PAYMENT,
        payment_status=PaymentStatus.PENDING,
        payment_method=PaymentMethod.RAZORPAY,
        hold_expires_at=deadline,
        fulfillment_type=ReservationFulfillmentType.TABLE_ONLY,
        allocation_type=allocation.allocation_type,
        queue_entry_id=entry.id,
        **quote,
    )
    db.add(item)
    db.flush()
    record_reservation_event(
        db,
        item,
        actor=actor,
        trigger="queue_promotion",
        notify=False,
        metadata={"queue_entry_id": str(entry.id), "queue_reference": queue_reference(entry)},
    )
    db.add_all([ReservationTable(reservation_id=item.id, table_id=table.id) for table in allocation.tables])
    db.flush()  # the exclusion constraint is the final guard against handing out taken tables
    _move(entry, QueueEntryStatus.OFFERED, reason)
    entry.offered_at = utcnow()
    entry.offer_expires_at = deadline
    db.add(
        QueuePromotion(
            queue_entry_id=entry.id,
            restaurant_id=entry.restaurant_id,
            reservation_id=item.id,
            capacity_event_id=capacity_event_id,
            outcome=PromotionOutcome.OFFERED.value,
            allocation_type=allocation.allocation_type,
            offered_table_ids=[str(table.id) for table in allocation.tables],
            offered_capacity=sum(int(table.capacity) for table in allocation.tables),
            offer_expires_at=deadline,
            reason=reason,
            actor_id=actor.id if actor else None,
        )
    )
    seating = "Flexi Seating" if allocation.allocation_type == "FLEXI" else "a table"
    local_deadline = deadline.astimezone(settings.restaurant_tz).strftime("%I:%M %p").lstrip("0")
    _notify(
        db,
        entry,
        "table_queue.offer",
        "A table is available for you",
        f"{_restaurant_name(db, entry.restaurant_id)} can now seat your party of {entry.party_size} "
        f"({seating}) on {_slot_label(entry)}. Accept and pay the reservation fee before {local_deadline} "
        "to confirm it.",
        dedupe="offer",
        priority=NotificationPriority.HIGH.value,
        metadata={"reservation_id": str(item.id), "offer_expires_at": deadline.isoformat()},
    )
    return item


def _notify_positions(db: Session, restaurant_id: uuid.UUID, day: date) -> None:
    policy = PolicyView.of(db.get(RestaurantReservationPolicy, restaurant_id))
    entries = day_entries(db, restaurant_id, day)
    positions = waiting_positions(entries, policy.queue_priority_mode)
    for entry in entries:
        position = positions.get(entry.id)
        if position is None:
            continue
        _notify(
            db,
            entry,
            "table_queue.position_changed",
            "Your Table Queue position changed",
            f"You are now number {position} in the Table Queue for {_slot_label(entry)}.",
            dedupe=f"position:{position}",
            priority=NotificationPriority.LOW.value,
            metadata={"position": position},
        )


def offer_deadline(entry: TableQueueEntry, policy: PolicyView, now: datetime) -> datetime | None:
    """Offer deadline: the promotion window, but never past the requested start time."""
    local_start = entry_window(entry).begins.replace(tzinfo=settings.restaurant_tz).astimezone(timezone.utc)
    deadline = min(now + timedelta(minutes=policy.promotion_window_minutes), local_start)
    return deadline if (deadline - now).total_seconds() >= MIN_OFFER_SECONDS else None


def promote_waiting_entries(
    db: Session,
    restaurant_id: uuid.UUID,
    day: date,
    *,
    capacity_event_id: int | None = None,
    actor: User | None = None,
    only_entry_id: uuid.UUID | None = None,
    now: datetime | None = None,
) -> PromotionResult:
    """Offer released capacity to waiting entries in queue order (caller commits).

    * Takes the restaurant policy lock first, so promotions of one restaurant
      never run concurrently (no two entries can be handed the same tables).
    * Each candidate gets tables through ``allocate_tables_locked`` (table row
      locks + re-validation), and the offer is a real booking hold, so the
      inventory is secured *before* the customer is told.
    * SKIP_UNFIT: an entry that cannot be seated is passed over; when a later
      entry with an overlapping time is offered capacity, a SKIPPED row records
      why each earlier entry was bypassed. STRICT: nobody is served ahead of an
      earlier unfit entry for an overlapping time.
    * ``only_entry_id`` (manual promotion by a manager): only that entry is
      considered; earlier waiting entries for an overlapping time get a SKIPPED
      row naming the manager's decision.
    """
    now = now or utcnow()
    policy_row = lock_policy(db, restaurant_id)
    policy = PolicyView.of(policy_row)
    order = (
        [TableQueueEntry.priority.desc(), TableQueueEntry.sequence]
        if policy.queue_priority_mode == QueuePriorityMode.PRIORITY.value
        else [TableQueueEntry.sequence]
    )
    entries = (
        db.query(TableQueueEntry)
        .filter(
            TableQueueEntry.restaurant_id == restaurant_id,
            TableQueueEntry.requested_date == day,
            TableQueueEntry.status == QueueEntryStatus.WAITING.value,
        )
        .order_by(*order)
        .limit(settings.table_queue_scan_limit)
        .populate_existing()
        .with_for_update()
        .all()
    )
    result = PromotionResult(offered=[])
    unfit: list[tuple[TableQueueEntry, SlotWindow]] = []
    passed_over: list[tuple[TableQueueEntry, SlotWindow]] = []
    for entry in entries:
        window = entry_window(entry)
        if now >= queue_closes_at(window, policy):
            _move(entry, QueueEntryStatus.EXPIRED, "The Table Queue for this time closed before a table opened up.")
            _notify(
                db,
                entry,
                "table_queue.expired",
                "Your Table Queue entry expired",
                f"No table opened up for {_slot_label(entry)}. Please try another time.",
                dedupe="expired",
            )
            result.expired += 1
            continue
        if only_entry_id is not None and entry.id != only_entry_id:
            passed_over.append((entry, window))
            continue
        if policy.queue_skip_policy == QueueSkipPolicy.STRICT.value and any(
            windows_overlap(window, other) for _, other in unfit
        ):
            continue  # strict fairness: wait behind the earlier party for an overlapping time
        deadline = offer_deadline(entry, policy, now)
        if deadline is None:
            _move(entry, QueueEntryStatus.EXPIRED, "Too little time remained to offer a table.")
            result.expired += 1
            continue
        allocation = allocate_tables_locked(
            db, restaurant_id, window, entry.duration_minutes, entry.party_size, policy, allow_flexi=True
        )
        if allocation is None:
            unfit.append((entry, window))
            continue
        for earlier, earlier_window in unfit:
            if windows_overlap(earlier_window, window):
                _record_skip(
                    db,
                    earlier,
                    f"No suitable table for a party of {earlier.party_size} with the capacity released; "
                    f"a later entry for a party of {entry.party_size} could be seated.",
                    capacity_event_id,
                    actor,
                )
                result.skipped += 1
        unfit = [(e, w) for e, w in unfit if not windows_overlap(w, window)]
        if only_entry_id is not None:
            for earlier, earlier_window in passed_over:
                if windows_overlap(earlier_window, window):
                    _record_skip(db, earlier, "The restaurant manually offered a table to a later entry.", None, actor)
                    result.skipped += 1
        _offer(
            db,
            entry,
            policy,
            allocation,
            deadline=deadline,
            capacity_event_id=capacity_event_id,
            actor=actor,
            reason="Offered manually by the restaurant." if only_entry_id else None,
        )
        result.offered.append(entry)
        if only_entry_id is not None:
            break
    if result.offered or result.expired:
        _notify_positions(db, restaurant_id, day)
    return result


# --------------------------------------------------------------------------- workers


def _claim_events(db: Session, batch: int) -> list[CapacityEvent]:
    return (
        db.query(CapacityEvent)
        .filter(CapacityEvent.status == CapacityEventStatus.PENDING.value, CapacityEvent.available_at <= utcnow())
        .order_by(CapacityEvent.available_at, CapacityEvent.id)
        .limit(batch)
        .with_for_update(skip_locked=True)
        .all()
    )


def process_capacity_events(session_factory, *, batch: int | None = None) -> int:
    """Process pending capacity events, one transaction per event; returns how many were processed.

    Safe with many workers: rows are claimed ``FOR UPDATE SKIP LOCKED`` and the
    event is marked PROCESSED in the same transaction as the promotions it made,
    so a crash before commit simply leaves it PENDING for the next run.
    """
    batch = batch or settings.table_queue_event_batch
    processed = 0
    for _ in range(batch):
        db: Session = session_factory()
        try:
            claimed = _claim_events(db, 1)
            if not claimed:
                db.rollback()
                break
            event = claimed[0]
            event_id = event.id
            try:
                today = datetime.now(settings.restaurant_tz).date()
                if event.service_date >= today:
                    promote_waiting_entries(db, event.restaurant_id, event.service_date, capacity_event_id=event.id)
                event.status = CapacityEventStatus.PROCESSED.value
                event.processed_at = utcnow()
                event.attempts += 1
                db.commit()
                processed += 1
            except Exception as exc:  # retried with back-off, then parked as FAILED
                db.rollback()
                logger.exception("Capacity event %s failed", event_id)
                retry = db.query(CapacityEvent).filter(CapacityEvent.id == event_id).with_for_update().one()
                retry.attempts += 1
                retry.last_error = type(exc).__name__[:300]
                if retry.attempts >= 5:
                    retry.status = CapacityEventStatus.FAILED.value
                else:
                    retry.available_at = utcnow() + timedelta(seconds=30 * retry.attempts)
                db.commit()
        finally:
            db.close()
    return processed


def expire_stale_entries(db: Session, *, now: datetime | None = None, batch: int = 200) -> int:
    """Expire waiting entries whose queue closed (requested time too close or past)."""
    now = now or utcnow()
    horizon = (now.astimezone(settings.restaurant_tz) + timedelta(days=1)).date()
    rows = (
        db.query(TableQueueEntry)
        .filter(
            TableQueueEntry.status == QueueEntryStatus.WAITING.value,
            TableQueueEntry.requested_date <= horizon,
        )
        .order_by(TableQueueEntry.requested_date, TableQueueEntry.start_time)
        .limit(batch)
        .with_for_update(skip_locked=True)
        .all()
    )
    policies: dict[uuid.UUID, PolicyView] = {}
    expired = 0
    for entry in rows:
        policy = policies.setdefault(
            entry.restaurant_id, PolicyView.of(db.get(RestaurantReservationPolicy, entry.restaurant_id))
        )
        if now >= queue_closes_at(entry_window(entry), policy):
            _move(entry, QueueEntryStatus.EXPIRED, "The Table Queue for this time closed before a table opened up.")
            _notify(
                db,
                entry,
                "table_queue.expired",
                "Your Table Queue entry expired",
                f"No table opened up for {_slot_label(entry)}. Please try another time.",
                dedupe="expired",
            )
            expired += 1
    return expired


# --------------------------------------------------------------------------- serialization


def entry_payloads(db: Session, entries: list[TableQueueEntry], *, for_staff: bool = False) -> list[dict]:
    """Serialize entries with positions and offers using a fixed number of queries."""
    if not entries:
        return []
    now = utcnow()
    groups = {(entry.restaurant_id, entry.requested_date) for entry in entries}
    positions: dict[uuid.UUID, int] = {}
    waiting_totals: dict[tuple, int] = {}
    restaurant_ids = {restaurant_id for restaurant_id, _ in groups}
    policies = {
        row.restaurant_id: PolicyView.of(row)
        for row in db.query(RestaurantReservationPolicy).filter(
            RestaurantReservationPolicy.restaurant_id.in_(restaurant_ids)
        )
    }
    for restaurant_id, day in groups:
        peers = day_entries(db, restaurant_id, day)
        mode = policies.get(restaurant_id, PolicyView()).queue_priority_mode
        group_positions = waiting_positions(peers, mode)
        positions.update(group_positions)
        waiting_totals[(restaurant_id, day)] = len(group_positions)
    restaurants = {row.id: row for row in db.query(Restaurant).filter(Restaurant.id.in_(restaurant_ids))}
    offers = {
        row.queue_entry_id: row
        for row in db.query(Reservation).filter(Reservation.queue_entry_id.in_([entry.id for entry in entries]))
    }
    customers = (
        {row.id: row for row in db.query(User).filter(User.id.in_({entry.user_id for entry in entries}))}
        if for_staff
        else {}
    )
    payloads = []
    for entry in entries:
        window = entry_window(entry)
        restaurant = restaurants.get(entry.restaurant_id)
        offer = offers.get(entry.id)
        expires = _aware(entry.offer_expires_at)
        payload = {
            "id": str(entry.id),
            "reference": queue_reference(entry),
            "restaurant_id": str(entry.restaurant_id),
            "restaurant_name": restaurant.name if restaurant else "Restaurant",
            "party_size": entry.party_size,
            "requested_date": entry.requested_date.isoformat(),
            "start_time": entry.start_time.strftime("%H:%M"),
            "end_time": window.end.strftime("%H:%M"),
            "duration_minutes": entry.duration_minutes,
            "status": entry.status,
            "status_label": STATUS_LABELS.get(entry.status, entry.status),
            "status_reason": entry.status_reason,
            "position": positions.get(entry.id),
            "waiting_total": waiting_totals.get((entry.restaurant_id, entry.requested_date), 0),
            "priority": entry.priority,
            # No reliable historical data yet: never promise a waiting time.
            "estimated_wait_minutes": None,
            "notify_in_app": entry.notify_in_app,
            "notify_email": entry.notify_email,
            "created_at": _iso(entry.created_at),
            "offered_at": _iso(entry.offered_at),
            "offer_expires_at": expires.isoformat() if expires else None,
            "offer_seconds_remaining": max(0, int((expires - now).total_seconds()))
            if expires and entry.status == QueueEntryStatus.OFFERED.value
            else 0,
            "resolved_at": _iso(entry.resolved_at),
            "reservation_id": str(offer.id) if offer else None,
            "offer": {
                "reservation_id": str(offer.id),
                "allocation_type": offer.allocation_type,
                "allocation_label": "Flexi Seating" if offer.allocation_type == "FLEXI" else "Table Confirmed",
                "fee_amount": float(offer.fee_amount),
                "reservation_status": offer.status,
                "payment_status": offer.payment_status,
            }
            if offer
            else None,
            "server_now": now.isoformat(),
        }
        if for_staff:
            customer = customers.get(entry.user_id)
            payload["customer_name"] = customer.name if customer else "Customer"
            payload["customer_email"] = customer.email if customer else None
        payloads.append(payload)
    return payloads


def promotion_payloads(db: Session, rows: list[QueuePromotion]) -> list[dict]:
    """Build realtime payloads for queue promotions."""
    entries = {
        row.id: row
        for row in db.query(TableQueueEntry).filter(TableQueueEntry.id.in_({item.queue_entry_id for item in rows}))
    }
    return [
        {
            "id": str(row.id),
            "queue_entry_id": str(row.queue_entry_id),
            "queue_reference": queue_reference(entries[row.queue_entry_id]) if row.queue_entry_id in entries else None,
            "party_size": entries[row.queue_entry_id].party_size if row.queue_entry_id in entries else None,
            "reservation_id": str(row.reservation_id) if row.reservation_id else None,
            "outcome": row.outcome,
            "allocation_type": row.allocation_type,
            "offered_table_ids": row.offered_table_ids or [],
            "offered_capacity": row.offered_capacity,
            "offer_expires_at": _iso(row.offer_expires_at),
            "reason": row.reason,
            "created_at": _iso(row.created_at),
            "resolved_at": _iso(row.resolved_at),
        }
        for row in rows
    ]


__all__ = [
    "JoinRequest",
    "accept_offer_with_wallet",
    "decline_offer",
    "enqueue_capacity_event",
    "enqueue_restaurant_review",
    "entry_payloads",
    "expire_stale_entries",
    "join_queue",
    "leave_queue",
    "on_reservation_status_change",
    "process_capacity_events",
    "promote_waiting_entries",
    "promotion_payloads",
    "waiting_positions",
]
