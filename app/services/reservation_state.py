"""The reservation lifecycle as one explicit, validated state machine.

``ReservationStatus`` (``app/models/reservation.py``) already models the
BookMyShow-style lifecycle; this module only makes the allowed moves explicit
so every writer validates against the same table instead of re-declaring it.

How the booking-engine vocabulary maps onto the existing statuses (no new
statuses are introduced, so stored data, the frontend and reports keep working)::

    AVAILABLE        no blocking reservation row for the table and slot
    HELD             PENDING_PAYMENT, hold_expires_at in the future
    PAYMENT_PENDING  the same row: the Razorpay order is created when the hold
                     is acquired, so "held" and "awaiting payment" are one state
    CONFIRMED        CONFIRMED (then SEATED → COMPLETED, or NO_SHOW)
    EXPIRED          PENDING_PAYMENT whose hold lapsed (stops blocking at once),
                     later stamped EXPIRED by the expiry worker
    RELEASED         CANCELLED by the customer while PENDING_PAYMENT
    PAYMENT_FAILED   CANCELLED with payment_status FAILED (Razorpay payment.failed)

Diagram (``*`` = terminal)::

    PENDING_PAYMENT ──paid──▶ CONFIRMED ──▶ SEATED ──▶ COMPLETED*
        │  │  │                  │  │
        │  │  └─lapsed─▶ EXPIRED ─┤  └──▶ NO_SHOW*
        │  │               │      │
        │  │   late payment, tables still free ─▶ CONFIRMED
        │  │   late payment, tables rebooked   ─▶ CANCELLED* (wallet refund)
        │  └──manager──▶ REJECTED*
        └──customer/manager/payment.failed──▶ CANCELLED*
"""

from __future__ import annotations

from collections.abc import Mapping

from app.models.reservation import Reservation, ReservationStatus

S = ReservationStatus

#: Every transition the system may perform, whoever performs it.
RESERVATION_TRANSITIONS: Mapping[ReservationStatus, frozenset[ReservationStatus]] = {
    S.PENDING_PAYMENT: frozenset({S.CONFIRMED, S.CANCELLED, S.EXPIRED, S.REJECTED}),
    # A payment captured after the hold lapsed revives or refunds the booking.
    S.EXPIRED: frozenset({S.CONFIRMED, S.CANCELLED}),
    S.CONFIRMED: frozenset({S.SEATED, S.NO_SHOW, S.CANCELLED}),
    S.SEATED: frozenset({S.COMPLETED}),
    S.COMPLETED: frozenset(),
    S.CANCELLED: frozenset(),
    S.REJECTED: frozenset(),
    S.NO_SHOW: frozenset(),
}

#: The subset a manager may request through ``PATCH /api/manager/reservations/{id}/status``.
#: (Cancellation and desk confirmation have their own endpoints.)
MANAGER_STATUS_TRANSITIONS: Mapping[ReservationStatus, frozenset[ReservationStatus]] = {
    S.PENDING_PAYMENT: frozenset({S.REJECTED}),
    S.CONFIRMED: frozenset({S.SEATED, S.NO_SHOW}),
    S.SEATED: frozenset({S.COMPLETED}),
}

#: Statuses that can still be cancelled (by the customer or the restaurant).
CANCELLABLE_STATUSES = frozenset({S.PENDING_PAYMENT, S.CONFIRMED})

TERMINAL_STATUSES = frozenset(status for status, targets in RESERVATION_TRANSITIONS.items() if not targets)


class InvalidReservationTransition(ValueError):
    """A status change that the lifecycle does not allow."""

    def __init__(self, current: str, target: str) -> None:
        self.current = current
        self.target = target
        super().__init__(f"Reservation cannot move from {current} to {target}.")


def _status(value: str | ReservationStatus) -> ReservationStatus:
    return value if isinstance(value, ReservationStatus) else ReservationStatus(value)


def can_transition(
    current: str | ReservationStatus,
    target: str | ReservationStatus,
    table: Mapping[ReservationStatus, frozenset[ReservationStatus]] = RESERVATION_TRANSITIONS,
) -> bool:
    """Return whether ``current → target`` is allowed by ``table`` (O(1) set lookup)."""
    try:
        return _status(target) in table.get(_status(current), frozenset())
    except ValueError:  # an unknown status string
        return False


def ensure_transition(
    current: str | ReservationStatus,
    target: str | ReservationStatus,
    table: Mapping[ReservationStatus, frozenset[ReservationStatus]] = RESERVATION_TRANSITIONS,
) -> None:
    """Raise :class:`InvalidReservationTransition` unless ``current → target`` is allowed."""
    if not can_transition(current, target, table):
        raise InvalidReservationTransition(str(_value(current)), str(_value(target)))


def transition(item: Reservation, target: ReservationStatus) -> str:
    """Validate and apply a status change on a (locked) reservation; return the previous status."""
    previous = item.status
    ensure_transition(previous, target)
    item.status = target
    return previous


def _value(status: str | ReservationStatus) -> str:
    return status.value if isinstance(status, ReservationStatus) else status
