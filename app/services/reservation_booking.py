"""Reservation lifecycle rules shared by the customer, manager and webhook paths.

Concurrency model
-----------------
A booking may only be written while its tables' ``dining_tables`` rows are
locked (``SELECT … FOR UPDATE``, ordered by id so concurrent bookings cannot
deadlock). Availability is re-read *after* the lock is granted; under READ
COMMITTED that read sees every booking committed by the previous lock holder.
Lock order across the codebase: reservation row → offer rows → table rows →
wallet rows → restaurant row (ledger). No network call may happen while these
locks are held.

Holds
-----
Razorpay bookings start as ``PENDING_PAYMENT`` with ``hold_expires_at``. A
lapsed hold stops blocking its tables immediately (see
``table_statuses``); :func:`expire_hold` later moves the row to ``EXPIRED``
and releases its offer claims. A payment that arrives after the hold lapsed
is accepted only if the tables are still free; otherwise the money is
refunded to the customer's DineBook wallet (:func:`apply_captured_payment`).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Literal

from sqlalchemy import update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.models.dining import DiningTable, RestaurantFloor
from app.models.offers import FoodOrderOffer
from app.models.orders import FoodOrder
from app.models.payment_values import PaymentMethod, PaymentStatus
from app.models.realtime import RealtimeEvent
from app.models.reservation import (
    Reservation,
    ReservationFulfillmentType,
    ReservationStatus,
    ReservationTable,
)
from app.models.seating import ReservationStatusEvent
from app.models.user import User
from app.models.wallet import WalletAccount, WalletTransaction, WalletTransactionType
from app.services.notifications import notify_reservation_status, notify_wallet_transaction
from app.services.reservation_state import CANCELLABLE_STATUSES, transition
from app.services.restaurant_wallet import record_restaurant_payment, reverse_restaurant_payment
from app.services.table_availability import table_statuses

logger = logging.getLogger(__name__)

PREORDER_ORDER_NAMESPACE = uuid.UUID("89dd0385-bbad-4aeb-b600-bf4377641e10")
BOOKABLE_TABLE_STATUSES = ("available", "occupied", "reserved")
LATE_PAYMENT_REFUND_REASON = (
    "Payment arrived after the booking hold expired and the table was no longer available. "
    "The amount was refunded to your DineBook wallet."
)
HOLD_EXPIRED_REASON = "Payment hold expired."

PaymentOutcome = Literal["confirmed", "refunded"]


def utcnow() -> datetime:
    """Return the current time as a timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


def _aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def reservation_code(item: Reservation) -> str:
    """Customer-facing reference: the DBR (legacy ``RES-…`` only for pre-DBR reservations)."""
    from app.services.booking_reference import customer_reference

    return customer_reference(item)


def preorder_order_key(reservation_id: uuid.UUID) -> uuid.UUID:
    """Return the deterministic idempotency key for a reservation's pre-order food order."""
    return uuid.uuid5(PREORDER_ORDER_NAMESPACE, str(reservation_id))


# --------------------------------------------------------------------------- holds


def hold_expired(item: Reservation, now: datetime | None = None) -> bool:
    """True when an unpaid Razorpay hold has lapsed (whether or not it was marked EXPIRED)."""
    if item.status == ReservationStatus.EXPIRED:
        return True
    expires_at = _aware(item.hold_expires_at)
    return (
        item.status == ReservationStatus.PENDING_PAYMENT and expires_at is not None and expires_at <= (now or utcnow())
    )


def lock_tables(db: Session, restaurant_id: uuid.UUID, table_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, DiningTable]:
    """Lock the given bookable tables of one restaurant in id order and return them by id.

    Tables that are inactive, under maintenance, on an inactive floor or owned by
    another restaurant are simply absent from the result.
    """
    ids = sorted(set(table_ids))
    if not ids:
        return {}
    rows = (
        db.query(DiningTable)
        .join(RestaurantFloor, DiningTable.floor_id == RestaurantFloor.id)
        .filter(
            DiningTable.id.in_(ids),
            DiningTable.restaurant_id == restaurant_id,
            DiningTable.status.in_(BOOKABLE_TABLE_STATUSES),
            RestaurantFloor.is_active.is_(True),
        )
        .order_by(DiningTable.id)
        .with_for_update(of=DiningTable)
        .all()
    )
    return {table.id: table for table in rows}


def unavailable_table_ids(
    db: Session, item: Reservation, tables: dict[uuid.UUID, DiningTable], requested: Iterable[uuid.UUID]
) -> set[uuid.UUID]:
    """Requested tables that are missing from ``tables`` or blocked for the booking's slot."""
    requested = set(requested)
    missing = requested - tables.keys()
    present = [tables[table_id] for table_id in requested if table_id in tables]
    statuses = table_statuses(
        db, present, item.reservation_date, item.start_time, item.end_time, exclude_reservation_id=item.id
    )
    return missing | {table_id for table_id, status in statuses.items() if status != "available"}


def release_lapsed_holds(db: Session, table_ids: Iterable[uuid.UUID], now: datetime | None = None) -> int:
    """Stop lapsed, unpaid holds on these tables from blocking them in the database.

    ``table_statuses`` already ignores a lapsed hold, but the
    ``ex_reservation_tables_no_overlap`` exclusion constraint only sees the
    ``reservation_tables.blocks_table`` flag. The caller holds the table row
    locks (``lock_tables``), so no other booking can claim these tables while
    the flag is cleared. The reservation row itself is left alone (the expiry
    worker still stamps it EXPIRED and releases offer claims); if its payment
    arrives late and the tables are still free, the status change back to
    CONFIRMED re-activates the flag through the database trigger.
    """
    ids = sorted(set(table_ids))
    if not ids:
        return 0
    now = now or utcnow()
    lapsed = (
        db.query(Reservation.id)
        .filter(
            Reservation.status == ReservationStatus.PENDING_PAYMENT,
            Reservation.payment_status != PaymentStatus.PAID,
            Reservation.hold_expires_at.is_not(None),
            Reservation.hold_expires_at <= now,
        )
        .scalar_subquery()
    )
    result = db.execute(
        update(ReservationTable)
        .where(
            ReservationTable.table_id.in_(ids),
            ReservationTable.blocks_table.is_(True),
            ReservationTable.reservation_id.in_(lapsed),
        )
        .values(blocks_table=False)
        .execution_options(synchronize_session=False)
    )
    return int(getattr(result, "rowcount", 0) or 0)


def reservation_table_ids(db: Session, item: Reservation) -> list[uuid.UUID]:
    """Return the ids of the tables held by a reservation."""
    return [row for (row,) in db.query(ReservationTable.table_id).filter(ReservationTable.reservation_id == item.id)]


# --------------------------------------------------------------------------- offers


def _preorder_offer_ids(item: Reservation) -> list[uuid.UUID]:
    offer_ids: set[uuid.UUID] = set()
    if item.preorder_offer_id:
        offer_ids.add(item.preorder_offer_id)
    for entry in item.preorder_items or []:
        applied_offer = entry.get("applied_offer")
        if applied_offer and applied_offer.get("id"):
            offer_ids.add(uuid.UUID(str(applied_offer["id"])))
    return sorted(offer_ids)


def _locked_offers(db: Session, item: Reservation) -> list[FoodOrderOffer]:
    ids = _preorder_offer_ids(item)
    if not ids:
        return []
    return (
        db.query(FoodOrderOffer).filter(FoodOrderOffer.id.in_(ids)).order_by(FoodOrderOffer.id).with_for_update().all()
    )


def release_offer_claims(db: Session, item: Reservation) -> None:
    """Give back the offer uses a booking claimed, unless its preorder already became an order."""
    if db.query(FoodOrder.id).filter(FoodOrder.idempotency_key == preorder_order_key(item.id)).first():
        return
    for offer in _locked_offers(db, item):
        offer.uses = max(0, offer.uses - 1)


def reclaim_offer_claims(db: Session, item: Reservation) -> None:
    """Re-count offer uses for a booking revived after its hold had been expired."""
    for offer in _locked_offers(db, item):
        offer.uses += 1


# --------------------------------------------------------------------------- events


def record_reservation_event(
    db: Session,
    item: Reservation,
    previous_status: str | None = None,
    actor: User | None = None,
    reason: str | None = None,
    *,
    trigger: str | None = None,
    notify: bool = True,
    metadata: dict | None = None,
) -> None:
    """Record a status change in the caller's transaction.

    Writes the ``booking.updated`` realtime event, the status notifications,
    the append-only ``reservation_status_events`` history row, and — through
    ``table_queue.on_reservation_status_change`` — the capacity outbox event
    (when tables are released) and the linked Table Queue entry's status.
    """
    from app.services.booking_reference import sync_booking_session
    from app.services.table_queue import on_reservation_status_change

    status_value = str(getattr(item.status, "value", item.status))
    previous_value = str(getattr(previous_status, "value", previous_status)) if previous_status else None
    db.add(
        ReservationStatusEvent(
            reservation_id=item.id,
            previous_status=previous_value,
            new_status=status_value,
            trigger=(trigger or ("created" if previous_value is None else "status_change"))[:40],
            actor_id=actor.id if actor else None,
            actor_role=str(getattr(actor.role, "value", actor.role)) if actor else None,
            reason=reason[:500] if reason else None,
            metadata_json={
                "allocation_type": item.allocation_type,
                "payment_status": item.payment_status,
                **(metadata or {}),
            },
        )
    )
    # DineBook Booking Reference: issued with the reservation, status kept in step.
    sync_booking_session(db, item, created=previous_value is None)
    on_reservation_status_change(db, item, previous_status, actor, reason)
    data = {
        "status": item.status,
        "payment_status": item.payment_status,
        "preorder_payment_status": item.preorder_payment_status,
        "actor_id": str(actor.id) if actor else None,
        "occurred_at": utcnow().strftime("%d %B %Y"),
    }
    if previous_status is not None:
        data.update({"previous_status": previous_status, "reason": reason})
    db.add(
        RealtimeEvent(
            user_id=item.user_id,
            restaurant_id=item.restaurant_id,
            event_type="booking.updated",
            resource_id=str(item.id),
            data=data,
        )
    )
    if notify:
        notify_reservation_status(db, item)


# --------------------------------------------------------------------------- refunds / cancel


def refund_wallet_reservation(
    db: Session, item: Reservation, *, full_refund: bool = False, release_offers: bool = True
) -> Decimal:
    """Refund what the customer paid for a booking to their wallet (idempotent).

    The reservation fee is refundable within 24 hours of booking, or always when
    ``full_refund`` is set (restaurant-initiated cancellation, late payment).
    """
    existing_refund = (
        db.query(WalletTransaction.id)
        .filter(
            WalletTransaction.reservation_id == item.id,
            WalletTransaction.transaction_type == WalletTransactionType.REFUND,
            ((WalletTransaction.reference == f"reservation:{item.id}") | (WalletTransaction.reference.is_(None))),
        )
        .first()
    )
    if existing_refund:
        return Decimal("0.00")
    if release_offers:
        release_offer_claims(db, item)
    booking_time = _aware(item.created_at)
    within_refund_window = booking_time is not None and utcnow() <= booking_time + timedelta(days=1)
    refundable_methods = {PaymentMethod.WALLET, PaymentMethod.RAZORPAY, PaymentMethod.PAY_AT_DESK}
    fee_refundable = (
        item.payment_method in refundable_methods
        and item.payment_status == PaymentStatus.PAID
        and (full_refund or within_refund_window)
    )
    preorder_paid = (
        item.preorder_payment_status == PaymentStatus.PAID and item.preorder_payment_method in refundable_methods
    )
    # Legacy preorder records used the reservation payment fields for both charges.
    legacy_preorder_paid = (
        item.preorder_payment_status is None
        and item.fulfillment_type == ReservationFulfillmentType.PREORDER
        and item.payment_method == PaymentMethod.WALLET
        and item.payment_status == PaymentStatus.PAID
    )
    preorder_refundable = preorder_paid or legacy_preorder_paid
    refund_amount = Decimal(item.fee_amount) if fee_refundable else Decimal("0.00")
    if preorder_refundable:
        refund_amount += Decimal(item.preorder_total or 0)
    if refund_amount <= 0:
        return Decimal("0.00")
    wallet = db.query(WalletAccount).filter(WalletAccount.user_id == item.user_id).populate_existing().with_for_update()
    account = wallet.first()
    if account is None:
        insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
        db.execute(
            insert(WalletAccount)
            .values(user_id=item.user_id, balance=Decimal("0.00"))
            .on_conflict_do_nothing(index_elements=["user_id"])
        )
        account = wallet.one()
    account.balance = Decimal(account.balance) + refund_amount
    if fee_refundable:
        item.payment_status = PaymentStatus.REFUNDED
    if preorder_refundable:
        if legacy_preorder_paid:
            item.preorder_payment_method = PaymentMethod.WALLET
        item.preorder_payment_status = PaymentStatus.REFUNDED
    wallet_transaction = WalletTransaction(
        user_id=item.user_id,
        reservation_id=item.id,
        amount=refund_amount,
        transaction_type=WalletTransactionType.REFUND,
        description="Wallet refund for cancelled reservation",
        reference=f"reservation:{item.id}",
    )
    db.add(wallet_transaction)
    notify_wallet_transaction(db, wallet_transaction)
    if fee_refundable:
        reverse_restaurant_payment(
            db,
            item.restaurant_id,
            Decimal(item.fee_amount),
            f"Reservation fee refund · {reservation_code(item)}",
            f"customer-refund:reservation:{item.id}:fee",
        )
    if preorder_refundable:
        reverse_restaurant_payment(
            db,
            item.restaurant_id,
            Decimal(item.preorder_total or 0),
            f"Preorder refund · {reservation_code(item)}",
            f"customer-refund:reservation:{item.id}:preorder",
        )
    return refund_amount


def cancel_reservation_record(
    db: Session, item: Reservation, actor: User | None, reason: str | None, *, full_refund: bool = False
) -> Decimal:
    """Cancel the booking and settle its eligible refund in the same transaction."""
    if item.status not in CANCELLABLE_STATUSES:
        return Decimal("0.00")
    previous_status = item.status
    refund_amount = refund_wallet_reservation(db, item, full_refund=full_refund)
    transition(item, ReservationStatus.CANCELLED)
    item.status_reason = reason[:500] if reason is not None else None
    if item.payment_status == PaymentStatus.PENDING:
        item.payment_status = PaymentStatus.FAILED
    if item.preorder_payment_status == PaymentStatus.PENDING:
        item.preorder_payment_status = ReservationStatus.CANCELLED
    record_reservation_event(
        db,
        item,
        previous_status,
        actor,
        reason,
        trigger="cancellation",
        metadata={
            "refund_amount": str(refund_amount),
            "refund_destination": "DINEBOOK_WALLET" if refund_amount > 0 else None,
            "full_refund": full_refund,
        },
    )
    return refund_amount


# --------------------------------------------------------------------------- expiry


def expire_hold(db: Session, item: Reservation, now: datetime | None = None) -> bool:
    """Move a lapsed, unpaid hold to EXPIRED and release its offer claims. Caller holds the row lock."""
    if not (
        item.status == ReservationStatus.PENDING_PAYMENT
        and item.payment_status != PaymentStatus.PAID
        and hold_expired(item, now)
    ):
        return False
    release_offer_claims(db, item)
    transition(item, ReservationStatus.EXPIRED)
    item.status_reason = HOLD_EXPIRED_REASON
    if item.preorder_payment_status == PaymentStatus.PENDING and item.preorder_payment_method == PaymentMethod.RAZORPAY:
        item.preorder_payment_status = PaymentStatus.FAILED
    record_reservation_event(db, item, ReservationStatus.PENDING_PAYMENT, None, HOLD_EXPIRED_REASON)
    return True


def expire_overdue_holds(db: Session, *, batch_size: int = 100, now: datetime | None = None) -> int:
    """Expire up to ``batch_size`` lapsed holds; safe to run from several workers at once."""
    now = now or utcnow()
    rows = (
        db.query(Reservation)
        .filter(
            Reservation.status == ReservationStatus.PENDING_PAYMENT,
            Reservation.payment_status != PaymentStatus.PAID,
            Reservation.hold_expires_at.is_not(None),
            Reservation.hold_expires_at <= now,
        )
        .order_by(Reservation.hold_expires_at)
        .with_for_update(skip_locked=True)
        .limit(batch_size)
        .all()
    )
    return sum(1 for item in rows if expire_hold(db, item, now))


# --------------------------------------------------------------------------- payments


def _mark_paid(
    db: Session,
    item: Reservation,
    *,
    payment_id: str | None,
    label: str,
    credit_gross: bool = True,
    include_preorder: bool,
) -> None:
    item.payment_status = PaymentStatus.PAID
    item.paid_at = utcnow()
    if payment_id is not None:
        item.razorpay_payment_id = payment_id
    record_restaurant_payment(
        db,
        item.restaurant_id,
        Decimal(item.fee_amount),
        f"Reservation {reservation_code(item)} · {label}",
        f"customer-payment:reservation:{item.id}:fee",
        credit_gross=credit_gross,
    )
    if include_preorder:
        item.preorder_payment_status = PaymentStatus.PAID
        item.preorder_paid_at = item.paid_at
        record_restaurant_payment(
            db,
            item.restaurant_id,
            Decimal(item.preorder_total or 0),
            f"Preorder {reservation_code(item)} · {label}",
            f"customer-payment:reservation:{item.id}:preorder",
            credit_gross=credit_gross,
        )


def tables_still_free(db: Session, item: Reservation) -> bool:
    """Lock this booking's tables and report whether no other booking took them meanwhile."""
    table_ids = reservation_table_ids(db, item)
    tables = lock_tables(db, item.restaurant_id, table_ids)
    # Lapsed holds (possibly this one) must not trip the exclusion constraint
    # when the booking is re-activated below.
    release_lapsed_holds(db, tables.keys())
    return bool(table_ids) and not unavailable_table_ids(db, item, tables, table_ids)


def apply_captured_payment(db: Session, item: Reservation, payment_id: str, *, actor: User | None) -> PaymentOutcome:
    """Apply a verified, captured Razorpay payment to a PENDING_PAYMENT or EXPIRED booking.

    The caller has locked ``item``. Within the hold the booking is confirmed.
    After the hold lapsed it is confirmed only if its tables are still free;
    otherwise the captured amount is refunded to the customer's wallet and the
    booking is cancelled. Returns which of the two happened.
    """
    previous_status = item.status
    was_expired = item.status == ReservationStatus.EXPIRED
    late = hold_expired(item)
    if was_expired:
        # Offer uses were released at expiry; take them back before locking tables.
        reclaim_offer_claims(db, item)
    include_preorder = item.preorder_payment_method == PaymentMethod.RAZORPAY
    if late and not tables_still_free(db, item):
        _mark_paid(db, item, payment_id=payment_id, label="Razorpay", include_preorder=include_preorder)
        refund_wallet_reservation(db, item, full_refund=True)
        transition(item, ReservationStatus.CANCELLED)
        item.status_reason = LATE_PAYMENT_REFUND_REASON
        record_reservation_event(db, item, previous_status, actor, LATE_PAYMENT_REFUND_REASON)
        logger.info("Late payment for reservation %s refunded to wallet: tables were rebooked", item.id)
        return "refunded"
    _mark_paid(db, item, payment_id=payment_id, label="Razorpay", include_preorder=include_preorder)
    transition(item, ReservationStatus.CONFIRMED)
    item.status_reason = None if was_expired else item.status_reason
    record_reservation_event(db, item, previous_status, actor)
    return "confirmed"


def confirm_desk_payment(db: Session, item: Reservation, manager: User) -> None:
    """Record a manager's attestation that a PENDING_PAYMENT booking was paid at the desk."""
    previous_status = item.status
    item.payment_method = PaymentMethod.PAY_AT_DESK
    include_preorder = item.fulfillment_type == ReservationFulfillmentType.PREORDER
    if include_preorder:
        item.preorder_payment_method = PaymentMethod.PAY_AT_DESK
    _mark_paid(db, item, payment_id=None, label="Desk", credit_gross=False, include_preorder=include_preorder)
    transition(item, ReservationStatus.CONFIRMED)
    record_reservation_event(db, item, previous_status, manager)
