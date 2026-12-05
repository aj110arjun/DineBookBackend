"""Reservation allocation engine: the single source of truth for seating eligibility.

Outcomes, in strict preference order (customer-facing names, never railway terms):

1. ``TABLE_CONFIRMED`` — free public tables can seat the party.
2. ``FLEXI_SEATING`` — only when the restaurant enabled Flexi Seating: the party
   is guaranteed a seat by a *provisional* table assignment (tables held back
   for Flexi Seating may be used) and the committed Flexi Seating guests for
   the overlapping time stay within the restaurant's limit.
3. ``TABLE_QUEUE`` — only when the restaurant enabled the Table Queue and it
   still admits entries: the customer may wait; nothing is reserved.
4. ``FULLY_BOOKED`` — none of the above. Nothing is created or charged.

The order is a preference, never permission to overbook: every allocation is
backed by real ``reservation_tables`` rows, so the row-lock protocol in
``reservation_booking`` and the ``ex_reservation_tables_no_overlap`` exclusion
constraint guard Flexi Seating exactly as they guard any other booking.

Evaluation steps (``evaluate_slot``) follow the specification order: restaurant
→ date → time slot (operating hours) → guest count → floor/table layout →
existing reservations (blocking statuses, active holds, turnover buffer; one
query via ``table_statuses``) → table combinations (``seating_layout``) →
capacity → outcome.

Complexity (n tables, k = max tables joined, d = matrix degree, r = bookings in
the date window, q = queue entries for the day):

* statuses: one indexed query, O(r + n) to build the per-table dict.
* public/flexi partition and seat sums: O(n) set/dict operations.
* combination search: O(n · S) knapsack bound + O(n · d^(k-1)) bounded search
  (see ``seating_layout``), returning the top candidate with a heap.
* flexi commitment: one indexed query over the day's FLEXI bookings, O(f).
* queue admission count: one indexed count.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone

from sqlalchemy import func, or_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.dining import DiningTable
from app.models.reservation import BLOCKING_RESERVATION_STATUSES, Reservation, ReservationStatus
from app.models.seating import (
    ACTIVE_QUEUE_STATUSES,
    AllocationType,
    QueuePriorityMode,
    QueueSkipPolicy,
    RestaurantReservationPolicy,
    TableQueueEntry,
)
from app.services.seating_layout import AVAILABLE, CombinationPolicy, recommend_table_combinations
from app.services.table_availability import table_statuses
from app.services.table_recommendation import combination_policy, load_layout_tables, seating_table, slot_statuses

TABLE_CONFIRMED = "TABLE_CONFIRMED"
FLEXI_SEATING = "FLEXI_SEATING"
TABLE_QUEUE = "TABLE_QUEUE"
FULLY_BOOKED = "FULLY_BOOKED"

OUTCOME_LABELS = {
    TABLE_CONFIRMED: "Table Confirmed",
    FLEXI_SEATING: "Flexi Seating",
    TABLE_QUEUE: "Table Queue",
    FULLY_BOOKED: "Fully Booked",
}
FULLY_BOOKED_MESSAGE = "Sorry! This restaurant is fully booked for your selected time. Please try another time slot."
FLEXI_MESSAGE = (
    "Your seating is guaranteed for this time. The restaurant assigns your exact table before or when you arrive."
)
QUEUE_MESSAGE = (
    "No table is free for this time yet. Join the Table Queue and we will offer you a table if one opens up. "
    "Joining the queue does not guarantee a reservation."
)
FLEXI_HELD_STATUS = "flexi"  # customer floor plan status of a table held back for Flexi Seating


def utcnow() -> datetime:
    """Return the current time as a timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------- policy


@dataclass(frozen=True)
class PolicyView:
    """Immutable snapshot of a restaurant's seating policy (defaults when no row exists)."""

    flexi_enabled: bool = False
    flexi_max_guests: int = 0
    queue_enabled: bool = False
    queue_max_entries: int = 20
    promotion_window_minutes: int = 30
    queue_cutoff_minutes: int = 60
    queue_priority_mode: str = QueuePriorityMode.FIFO.value
    queue_skip_policy: str = QueueSkipPolicy.SKIP_UNFIT.value

    @classmethod
    def of(cls, row: RestaurantReservationPolicy | None) -> "PolicyView":
        """Build a policy view from a stored row, using defaults when there is none."""
        if row is None:
            return cls()
        return cls(
            flexi_enabled=bool(row.flexi_enabled),
            flexi_max_guests=int(row.flexi_max_guests or 0),
            queue_enabled=bool(row.queue_enabled),
            queue_max_entries=int(row.queue_max_entries),
            promotion_window_minutes=int(row.promotion_window_minutes),
            queue_cutoff_minutes=int(row.queue_cutoff_minutes),
            queue_priority_mode=row.queue_priority_mode,
            queue_skip_policy=row.queue_skip_policy,
        )

    def as_dict(self) -> dict:
        """Return the policy as a plain dictionary."""
        return {
            "flexi_enabled": self.flexi_enabled,
            "flexi_max_guests": self.flexi_max_guests,
            "queue_enabled": self.queue_enabled,
            "queue_max_entries": self.queue_max_entries,
            "promotion_window_minutes": self.promotion_window_minutes,
            "queue_cutoff_minutes": self.queue_cutoff_minutes,
            "queue_priority_mode": self.queue_priority_mode,
            "queue_skip_policy": self.queue_skip_policy,
        }


def load_policy(db: Session, restaurant_id: uuid.UUID) -> PolicyView:
    """Return the restaurant's seating policy, using defaults when none is stored."""
    return PolicyView.of(db.get(RestaurantReservationPolicy, restaurant_id))


def lock_policy(db: Session, restaurant_id: uuid.UUID) -> RestaurantReservationPolicy:
    """Return the restaurant's policy row locked ``FOR UPDATE`` (created with defaults if missing).

    This row is the per-restaurant mutex for Flexi Seating commitments, queue
    admission and queue promotion. Lock order: policy row → table rows → wallet
    rows → restaurant row (it is never taken while holding table locks).
    """
    db.execute(
        pg_insert(RestaurantReservationPolicy)
        .values(restaurant_id=restaurant_id)
        .on_conflict_do_nothing(index_elements=["restaurant_id"])
    )
    return (
        db.query(RestaurantReservationPolicy)
        .filter(RestaurantReservationPolicy.restaurant_id == restaurant_id)
        .populate_existing()
        .with_for_update()
        .one()
    )


# --------------------------------------------------------------------------- pure planning


@dataclass(frozen=True)
class SlotWindow:
    """A reservation time window on one day."""

    day: date
    start: time
    end: time

    @property
    def begins(self) -> datetime:
        """Return the window's start as a datetime."""
        return datetime.combine(self.day, self.start)

    @property
    def finishes(self) -> datetime:
        """Return the window's end as a datetime, rolling past midnight when needed."""
        finish = datetime.combine(self.day, self.end)
        return finish + timedelta(days=1) if finish <= self.begins else finish


def slot_window(day: date, start: time, duration_minutes: int) -> SlotWindow:
    """Return the time window of a reservation slot."""
    return SlotWindow(day, start, (datetime.combine(day, start) + timedelta(minutes=duration_minutes)).time())


def is_public(table: DiningTable, policy: PolicyView) -> bool:
    """Whether customers may pick this table themselves."""
    return not (policy.flexi_enabled and bool(getattr(table, "reserved_for_flexi", False)))


@dataclass
class Plan:
    """Result of the pure allocation planner for one slot."""

    outcome: str  # TABLE_CONFIRMED / FLEXI_SEATING / FULLY_BOOKED (queue is decided by the caller)
    table_ids: tuple = ()
    allocation_type: str | None = None
    capacity: int = 0
    manual_selection_possible: bool = False
    public_free_seats: int = 0
    flexi_free_seats: int = 0
    flexi_committed_guests: int = 0
    flexi_remaining_guests: int = 0
    reasons: list[str] = field(default_factory=list)


def best_combination(
    tables: Iterable[DiningTable], statuses: dict, guests: int, policy: CombinationPolicy
) -> tuple | None:
    """Best policy-respecting free table set (fewest tables, least waste, lowest fee) or None."""
    seating = [seating_table(table, statuses.get(table.id, table.status)) for table in tables]
    ranked = recommend_table_combinations(seating, guests, policy, limit=1)
    return ranked[0].table_ids if ranked else None


def plan_allocation(
    tables: list[DiningTable],
    statuses: dict,
    guests: int,
    policy: PolicyView,
    *,
    flexi_committed_guests: int = 0,
    combination: CombinationPolicy | None = None,
    for_allocation: bool = False,
) -> Plan:
    """Decide TABLE_CONFIRMED vs FLEXI_SEATING vs no capacity, without touching the database.

    * Public tables (not held for Flexi Seating) are always preferred.
    * Flexi Seating may use any free table, held-back ones included, but only
      if the party fits under ``flexi_max_guests`` together with the Flexi
      Seating guests already committed for an overlapping time.
    """
    combination = combination or combination_policy()
    by_id = {table.id: table for table in tables}
    free = {table.id for table in tables if statuses.get(table.id) == AVAILABLE and table.capacity > 0}
    public = {table_id for table_id in free if is_public(by_id[table_id], policy)}
    plan = Plan(outcome=FULLY_BOOKED)
    plan.public_free_seats = sum(by_id[t].capacity for t in public)
    plan.flexi_free_seats = sum(by_id[t].capacity for t in free - public)
    plan.flexi_committed_guests = flexi_committed_guests
    plan.flexi_remaining_guests = max(0, policy.flexi_max_guests - flexi_committed_guests)
    plan.manual_selection_possible = plan.public_free_seats >= guests

    public_statuses = {t.id: (statuses.get(t.id) if t.id in public else "unavailable") for t in tables}
    chosen = best_combination(tables, public_statuses, guests, combination)
    if chosen is not None:
        plan.outcome = TABLE_CONFIRMED
        plan.table_ids = chosen
        plan.allocation_type = AllocationType.TABLE.value
        plan.capacity = sum(by_id[t].capacity for t in chosen)
        return plan
    if plan.manual_selection_possible and not for_allocation:
        # Enough free public seats, but not as one joinable group: the customer can
        # still pick separate tables themselves (existing multi-table contract).
        # The engine itself never splits a party across tables that may not be joined.
        plan.outcome = TABLE_CONFIRMED
        plan.reasons.append("Choose tables on the floor plan to seat your party.")
        return plan
    if not policy.flexi_enabled:
        plan.reasons.append("Flexi Seating is not offered by this restaurant.")
        return plan
    if guests > plan.flexi_remaining_guests:
        plan.reasons.append("Flexi Seating capacity for this time is fully committed.")
        return plan
    chosen = best_combination(tables, statuses, guests, combination)
    if chosen is None:
        plan.reasons.append("No table combination can seat this party at this time.")
        return plan
    plan.outcome = FLEXI_SEATING
    plan.table_ids = chosen
    plan.allocation_type = AllocationType.FLEXI.value
    plan.capacity = sum(by_id[t].capacity for t in chosen)
    return plan


# --------------------------------------------------------------------------- database reads


def flexi_committed_guests(
    db: Session,
    restaurant_id: uuid.UUID,
    window: SlotWindow,
    *,
    exclude_reservation_id: uuid.UUID | None = None,
    now: datetime | None = None,
) -> int:
    """Guests of blocking Flexi Seating bookings overlapping the window (turnover buffer included).

    Summing every overlapping booking is a safe upper bound of the peak
    concurrent commitment inside the window, so the limit can never be exceeded.
    """
    now = now or utcnow()
    buffer = timedelta(minutes=settings.reservation_turnover_buffer_minutes)
    rows = (
        db.query(Reservation)
        .filter(
            Reservation.restaurant_id == restaurant_id,
            Reservation.allocation_type == AllocationType.FLEXI.value,
            Reservation.status.in_(BLOCKING_RESERVATION_STATUSES),
            Reservation.reservation_date >= window.day - timedelta(days=1),
            Reservation.reservation_date <= (window.finishes + buffer).date(),
            or_(
                Reservation.status != ReservationStatus.PENDING_PAYMENT,
                Reservation.hold_expires_at.is_(None),
                Reservation.hold_expires_at > now,
            ),
            *([Reservation.id != exclude_reservation_id] if exclude_reservation_id else []),
        )
        .all()
    )
    total = 0
    for item in rows:
        other = SlotWindow(item.reservation_date, item.start_time, item.end_time)
        if other.begins < window.finishes + buffer and other.finishes + buffer > window.begins:
            total += int(item.number_of_guests)
    return total


def active_queue_count(db: Session, restaurant_id: uuid.UUID, day: date) -> int:
    """Return how many parties are actively queued at a restaurant on a day."""
    return int(
        db.query(func.count(TableQueueEntry.id))
        .filter(
            TableQueueEntry.restaurant_id == restaurant_id,
            TableQueueEntry.requested_date == day,
            TableQueueEntry.status.in_([status.value for status in ACTIVE_QUEUE_STATUSES]),
        )
        .scalar()
        or 0
    )


def queue_closes_at(window: SlotWindow, policy: PolicyView) -> datetime:
    """UTC instant after which the queue stops admitting/serving this slot."""
    local_start = window.begins.replace(tzinfo=settings.restaurant_tz)
    return (local_start - timedelta(minutes=policy.queue_cutoff_minutes)).astimezone(timezone.utc)


def queue_admission(db: Session, restaurant_id: uuid.UUID, window: SlotWindow, policy: PolicyView) -> tuple[bool, str]:
    """Whether the Table Queue admits a new entry for this slot, and why not."""
    if not policy.queue_enabled:
        return False, "This restaurant does not run a Table Queue."
    if utcnow() >= queue_closes_at(window, policy):
        return False, "The Table Queue for this time has closed."
    if active_queue_count(db, restaurant_id, window.day) >= policy.queue_max_entries:
        return False, "The Table Queue for this date is full."
    return True, ""


def slot_plan(
    db: Session,
    restaurant_id: uuid.UUID,
    window: SlotWindow,
    duration_minutes: int,
    guests: int,
    policy: PolicyView,
    *,
    tables: list[DiningTable] | None = None,
    statuses: dict | None = None,
) -> tuple[Plan, list[DiningTable], dict]:
    """Decide how a party can be seated for a slot: a table, flexi seating, the queue or fully booked."""
    tables = tables if tables is not None else load_layout_tables(db, restaurant_id)
    if statuses is None:
        statuses = slot_statuses(db, tables, window.day, window.start, duration_minutes)
    committed = flexi_committed_guests(db, restaurant_id, window) if policy.flexi_enabled else 0
    return plan_allocation(tables, statuses, guests, policy, flexi_committed_guests=committed), tables, statuses


def nearby_suggestions(
    db: Session,
    restaurant_id: uuid.UUID,
    day: date,
    start: time,
    duration_minutes: int,
    guests: int,
    policy: PolicyView,
    tables: list[DiningTable],
    candidate_starts: Iterable[time],
    limit: int,
) -> list[dict]:
    """Closest other start times (same day) whose outcome is Table Confirmed or Flexi Seating."""
    if limit <= 0 or not tables:
        return []
    origin = start.hour * 60 + start.minute
    ordered = sorted(
        (candidate for candidate in candidate_starts if candidate != start),
        key=lambda value: (abs(value.hour * 60 + value.minute - origin), value),
    )
    found: list[dict] = []
    for candidate in ordered[:24]:  # bounded: at most 24 slot evaluations (one query each)
        window = slot_window(day, candidate, duration_minutes)
        plan, _, _ = slot_plan(db, restaurant_id, window, duration_minutes, guests, policy, tables=tables)
        if plan.outcome in (TABLE_CONFIRMED, FLEXI_SEATING):
            found.append(
                {
                    "start_time": candidate.strftime("%H:%M"),
                    "end_time": window.end.strftime("%H:%M"),
                    "outcome": plan.outcome,
                    "label": OUTCOME_LABELS[plan.outcome],
                }
            )
            if len(found) >= limit:
                break
    return sorted(found, key=lambda item: item["start_time"])


def allocation_summary(
    db: Session,
    restaurant_id: uuid.UUID,
    window: SlotWindow,
    duration_minutes: int,
    guests: int,
    *,
    tables: list[DiningTable],
    statuses: dict,
    candidate_starts: Iterable[time] = (),
    policy: PolicyView | None = None,
) -> dict:
    """Customer-facing outcome for a slot (read-only; booking re-validates under locks)."""
    policy = policy or load_policy(db, restaurant_id)
    plan, tables, statuses = slot_plan(
        db, restaurant_id, window, duration_minutes, guests, policy, tables=tables, statuses=statuses
    )
    outcome = plan.outcome
    queue_open, queue_reason = (False, "")
    if outcome == FULLY_BOOKED:
        queue_open, queue_reason = queue_admission(db, restaurant_id, window, policy)
        if queue_open:
            outcome = TABLE_QUEUE
    by_id = {table.id: table for table in tables}
    result: dict = {
        "outcome": outcome,
        "label": OUTCOME_LABELS[outcome],
        "message": {
            TABLE_CONFIRMED: "A table is available for your party.",
            FLEXI_SEATING: FLEXI_MESSAGE,
            TABLE_QUEUE: QUEUE_MESSAGE,
            FULLY_BOOKED: FULLY_BOOKED_MESSAGE,
        }[outcome],
        "requested_guests": guests,
        "flexi_enabled": policy.flexi_enabled,
        "queue_enabled": policy.queue_enabled,
        "flexi": None,
        "queue": None,
        "suggestions": [],
        "reasons": list(plan.reasons) + ([queue_reason] if queue_reason else []),
    }
    if outcome == FLEXI_SEATING:
        from app.services.reservation_pricing import reservation_fee_quote

        group = [by_id[table_id] for table_id in plan.table_ids]
        quote = reservation_fee_quote(group, duration_minutes)
        result["flexi"] = {
            "guaranteed_guests": guests,
            "remaining_guests": plan.flexi_remaining_guests,
            # The fee is priced from the provisional tables; it does not change when the
            # restaurant later assigns different tables.
            **{key: float(value) if not isinstance(value, int) else value for key, value in quote.items()},
            "policy": "Seating is guaranteed. The restaurant confirms your exact table before or on arrival.",
        }
    if outcome == TABLE_QUEUE:
        result["queue"] = {
            "waiting": active_queue_count(db, restaurant_id, window.day),
            "max_entries": policy.queue_max_entries,
            "closes_at": queue_closes_at(window, policy).isoformat(),
            "promotion_window_minutes": policy.promotion_window_minutes,
            # No reliable history exists yet, so no waiting-time estimate is promised.
            "estimated_wait_minutes": None,
        }
    if outcome in (TABLE_QUEUE, FULLY_BOOKED):
        result["suggestions"] = nearby_suggestions(
            db,
            restaurant_id,
            window.day,
            window.start,
            duration_minutes,
            guests,
            policy,
            tables,
            candidate_starts,
            settings.fully_booked_suggestion_limit,
        )
    return result


# --------------------------------------------------------------------------- locked allocation


@dataclass
class Allocation:
    """The tables chosen for a reservation and how they were allocated."""

    tables: tuple[DiningTable, ...]
    allocation_type: str


def allocate_tables_locked(
    db: Session,
    restaurant_id: uuid.UUID,
    window: SlotWindow,
    duration_minutes: int,
    guests: int,
    policy: PolicyView,
    *,
    allow_flexi: bool = True,
    exclude_reservation_id: uuid.UUID | None = None,
    attempts: int = 3,
) -> Allocation | None:
    """Choose and *lock* tables for a party; return None when no capacity can be secured.

    The caller must hold the restaurant policy lock (``lock_policy``) whenever
    Flexi Seating may be used, so concurrent Flexi Seating commitments are
    serialized and the guest limit holds. The chosen tables are locked
    ``FOR UPDATE`` in id order and re-validated after the lock; a table lost
    to a concurrent booking simply triggers a re-plan.
    """
    from app.services.reservation_booking import lock_tables, release_lapsed_holds, unavailable_table_ids

    effective = policy if allow_flexi else PolicyView(**{**policy.as_dict(), "flexi_enabled": False})
    probe = Reservation(
        id=exclude_reservation_id or uuid.uuid4(),
        reservation_date=window.day,
        start_time=window.start,
        end_time=window.end,
    )
    for _ in range(max(1, attempts)):
        tables = load_layout_tables(db, restaurant_id)
        statuses = table_statuses(
            db, tables, window.day, window.start, window.end, exclude_reservation_id=exclude_reservation_id
        )
        committed = (
            flexi_committed_guests(db, restaurant_id, window, exclude_reservation_id=exclude_reservation_id)
            if effective.flexi_enabled
            else 0
        )
        plan = plan_allocation(
            tables, statuses, guests, effective, flexi_committed_guests=committed, for_allocation=True
        )
        if not plan.table_ids:
            return None
        locked = lock_tables(db, restaurant_id, plan.table_ids)
        release_lapsed_holds(db, locked.keys())
        if not unavailable_table_ids(db, probe, locked, plan.table_ids):
            return Allocation(tuple(locked[t] for t in plan.table_ids), plan.allocation_type or "TABLE")
    return None
