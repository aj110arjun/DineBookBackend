"""Smart seating allocation: reservation policies, Table Queue, promotion history, event log, outbox.

Vocabulary (customer-facing names in brackets, never railway terms):

* ``AllocationType.TABLE`` [Table Confirmed] — specific tables are allocated to the booking.
* ``AllocationType.FLEXI`` [Flexi Seating] — a confirmed booking whose seating is guaranteed by a
  provisional table assignment that the restaurant may change until it finalises the seating.
* ``TableQueueEntry`` [Table Queue] — a customer waiting for capacity; never a reservation by itself.
* Fully Booked — an availability decision only; nothing is stored.

Lifecycles are kept apart on purpose: ``reservations.status`` (booking lifecycle, unchanged),
``reservations.allocation_type`` (how seating was secured), ``table_queue_entries.status``
(queue lifecycle) and ``reservations.payment_status`` (payment lifecycle, unchanged).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, time, timezone
from enum import Enum

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Time,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.database import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class AllocationType(str, Enum):
    """How a reservation was seated: a specific table, flexi seating or the queue."""

    TABLE = "TABLE"
    FLEXI = "FLEXI"


class QueuePriorityMode(str, Enum):
    """How a restaurant orders its table queue."""

    FIFO = "FIFO"
    PRIORITY = "PRIORITY"


class QueueSkipPolicy(str, Enum):
    # A party that cannot fit the released capacity is passed over (with a recorded reason)
    # so a smaller party behind it can be offered the table.
    """What happens to a queued party that cannot be seated when its turn comes."""

    SKIP_UNFIT = "SKIP_UNFIT"
    # Nobody behind an unfit party for an overlapping time is offered capacity first.
    STRICT = "STRICT"


class QueueEntryStatus(str, Enum):
    """Lifecycle status of a table-queue entry."""

    WAITING = "WAITING"
    OFFERED = "OFFERED"  # capacity secured with a hold; awaiting the customer's acceptance
    ACCEPTED = "ACCEPTED"  # the offered booking was paid and confirmed (terminal)
    DECLINED = "DECLINED"  # the customer declined the offer (terminal)
    EXPIRED = "EXPIRED"  # offer deadline passed, or the requested time passed while waiting (terminal)
    WITHDRAWN = "WITHDRAWN"  # the customer left the queue (terminal)
    REMOVED = "REMOVED"  # removed by the restaurant (terminal)


ACTIVE_QUEUE_STATUSES = (QueueEntryStatus.WAITING, QueueEntryStatus.OFFERED)


class PromotionOutcome(str, Enum):
    """Result of trying to promote a queued party to a table."""

    OFFERED = "OFFERED"
    ACCEPTED = "ACCEPTED"
    DECLINED = "DECLINED"
    EXPIRED = "EXPIRED"
    SKIPPED = "SKIPPED"  # passed over in favour of a lower-ranked entry; reason recorded


class CapacityEventStatus(str, Enum):
    """Processing status of a capacity change that may free tables for the queue."""

    PENDING = "PENDING"
    PROCESSED = "PROCESSED"
    FAILED = "FAILED"


class RestaurantReservationPolicy(Base):
    """Per-restaurant seating rules. A missing row means the defaults (both features off)."""

    __tablename__ = "restaurant_reservation_policies"
    __table_args__ = (
        CheckConstraint("flexi_max_guests >= 0 AND flexi_max_guests <= 1000", name="ck_reservation_policy_flexi"),
        CheckConstraint("queue_max_entries >= 1 AND queue_max_entries <= 500", name="ck_reservation_policy_queue_max"),
        CheckConstraint(
            "promotion_window_minutes >= 5 AND promotion_window_minutes <= 1440",
            name="ck_reservation_policy_promotion_window",
        ),
        CheckConstraint(
            "queue_cutoff_minutes >= 0 AND queue_cutoff_minutes <= 1440", name="ck_reservation_policy_cutoff"
        ),
        CheckConstraint("queue_priority_mode IN ('FIFO','PRIORITY')", name="ck_reservation_policy_priority_mode"),
        CheckConstraint("queue_skip_policy IN ('SKIP_UNFIT','STRICT')", name="ck_reservation_policy_skip_policy"),
    )

    restaurant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("restaurants.id", ondelete="CASCADE"), primary_key=True
    )
    flexi_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    # Most guests that may hold Flexi Seating bookings overlapping any one time.
    flexi_max_guests: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    queue_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    # Most active (waiting or offered) entries per restaurant and date.
    queue_max_entries: Mapped[int] = mapped_column(Integer, nullable=False, default=20, server_default="20")
    # How long a customer has to accept an offered table.
    promotion_window_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=30, server_default="30")
    # The queue closes this many minutes before the requested start time.
    queue_cutoff_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=60, server_default="60")
    queue_priority_mode: Mapped[str] = mapped_column(
        String(20), nullable=False, default=QueuePriorityMode.FIFO.value, server_default=QueuePriorityMode.FIFO.value
    )
    queue_skip_policy: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=QueueSkipPolicy.SKIP_UNFIT.value,
        server_default=QueueSkipPolicy.SKIP_UNFIT.value,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow
    )


class TableQueueEntry(Base):
    """A customer waiting for a table, in restaurant order by ``sequence``."""

    __tablename__ = "table_queue_entries"
    __table_args__ = (
        # One active entry per customer, restaurant and date (duplicate protection under races).
        Index(
            "uq_table_queue_active_customer_day",
            "restaurant_id",
            "user_id",
            "requested_date",
            unique=True,
            postgresql_where=text("status IN ('WAITING','OFFERED')"),
        ),
        # Promotion scan: waiting entries of one restaurant and date in queue order.
        Index(
            "ix_table_queue_waiting",
            "restaurant_id",
            "requested_date",
            "priority",
            "sequence",
            postgresql_where=text("status = 'WAITING'"),
        ),
        Index("ix_table_queue_user_created", "user_id", "created_at"),
        CheckConstraint(
            "status IN ('WAITING','OFFERED','ACCEPTED','DECLINED','EXPIRED','WITHDRAWN','REMOVED')",
            name="ck_table_queue_status",
        ),
        CheckConstraint("party_size >= 1 AND party_size <= 16", name="ck_table_queue_party_size"),
        CheckConstraint("duration_minutes >= 30 AND duration_minutes <= 720", name="ck_table_queue_duration"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # Monotonic arrival order (FIFO tie-break, also the customer-facing queue reference).
    sequence: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text("nextval('table_queue_sequence')")
    )
    restaurant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("restaurants.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    party_size: Mapped[int] = mapped_column(Integer, nullable=False)
    requested_date: Mapped[date] = mapped_column(Date, nullable=False)
    start_time: Mapped[time] = mapped_column(Time, nullable=False)
    duration_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=90)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default=QueueEntryStatus.WAITING.value)
    status_reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
    notify_in_app: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    notify_email: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    client_request_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow
    )
    offered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    offer_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class QueuePromotion(Base):
    """One promotion attempt (offer) or a recorded skip for a queue entry."""

    __tablename__ = "table_queue_promotions"
    __table_args__ = (
        Index("ix_table_queue_promotions_entry", "queue_entry_id", "created_at"),
        Index("ix_table_queue_promotions_restaurant", "restaurant_id", "created_at"),
        CheckConstraint(
            "outcome IN ('OFFERED','ACCEPTED','DECLINED','EXPIRED','SKIPPED')", name="ck_table_queue_promotion_outcome"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    queue_entry_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("table_queue_entries.id", ondelete="CASCADE"), nullable=False
    )
    restaurant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("restaurants.id", ondelete="CASCADE"), nullable=False
    )
    reservation_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("reservations.id", ondelete="SET NULL"), nullable=True
    )
    capacity_event_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("capacity_events.id", ondelete="SET NULL"), nullable=True
    )
    outcome: Mapped[str] = mapped_column(String(20), nullable=False)
    allocation_type: Mapped[str | None] = mapped_column(String(20), nullable=True)
    offered_table_ids: Mapped[list | None] = mapped_column(JSON, nullable=True)
    offered_capacity: Mapped[int | None] = mapped_column(Integer, nullable=True)
    offer_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ReservationStatusEvent(Base):
    """Append-only history of every reservation status change (timeline, audits, cancellations)."""

    __tablename__ = "reservation_status_events"
    __table_args__ = (Index("ix_reservation_status_events_reservation", "reservation_id", "id"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    reservation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("reservations.id", ondelete="CASCADE"), nullable=False
    )
    previous_status: Mapped[str | None] = mapped_column(String(30), nullable=True)
    new_status: Mapped[str] = mapped_column(String(30), nullable=False)
    trigger: Mapped[str] = mapped_column(String(40), nullable=False)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    actor_role: Mapped[str | None] = mapped_column(String(20), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    metadata_json: Mapped[dict] = mapped_column("metadata", JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)


class CapacityEvent(Base):
    """Transactional outbox: capacity was released for a restaurant and date.

    Written in the same transaction as the cancellation / expiry / table move that
    freed capacity, so a committed release always leads to a queue evaluation and a
    rolled-back one never does. ``dedupe_key`` makes repeated writes of the same
    fact harmless; workers claim rows with ``FOR UPDATE SKIP LOCKED``.
    """

    __tablename__ = "capacity_events"
    __table_args__ = (
        Index("uq_capacity_events_dedupe", "dedupe_key", unique=True),
        Index(
            "ix_capacity_events_pending",
            "available_at",
            "id",
            postgresql_where=text("status = 'PENDING'"),
        ),
        CheckConstraint("status IN ('PENDING','PROCESSED','FAILED')", name="ck_capacity_events_status"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    restaurant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("restaurants.id", ondelete="CASCADE"), nullable=False
    )
    service_date: Mapped[date] = mapped_column(Date, nullable=False)
    reason: Mapped[str] = mapped_column(String(60), nullable=False)
    source_reservation_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    dedupe_key: Mapped[str] = mapped_column(String(160), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default=CapacityEventStatus.PENDING.value)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    last_error: Mapped[str | None] = mapped_column(String(300), nullable=True)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
