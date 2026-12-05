"""Reservation and reservation-table models."""

import uuid
from datetime import date, datetime, time, timezone
from decimal import Decimal
from enum import Enum
from typing import TYPE_CHECKING

from sqlalchemy import (
    UniqueConstraint,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    FetchedValue,
    ForeignKey,
    Index,
    Integer,
    JSON,
    Numeric,
    String,
    Text,
    Time,
    text,
)
from sqlalchemy.dialects.postgresql import TSRANGE, UUID, ExcludeConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.database import Base
from app.models.payment_values import PaymentMethod, PaymentStatus

if TYPE_CHECKING:
    from app.models.orders import FoodOrder


class ReservationStatus(str, Enum):
    """Lifecycle status of a reservation (see ``services/reservation_state.py`` for allowed transitions)."""

    PENDING_PAYMENT = "PENDING_PAYMENT"
    CONFIRMED = "CONFIRMED"
    SEATED = "SEATED"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"
    REJECTED = "REJECTED"
    NO_SHOW = "NO_SHOW"
    EXPIRED = "EXPIRED"


class ReservationFulfillmentType(str, Enum):
    """How a reservation is seated (a specific table, flexi seating, or the queue)."""

    TABLE_ONLY = "TABLE_ONLY"
    PREORDER = "PREORDER"


BLOCKING_RESERVATION_STATUSES = (
    ReservationStatus.PENDING_PAYMENT,
    ReservationStatus.CONFIRMED,
    ReservationStatus.SEATED,
)
PENDING_OR_CONFIRMED_RESERVATION_STATUSES = (
    ReservationStatus.PENDING_PAYMENT,
    ReservationStatus.CONFIRMED,
)


class Reservation(Base):
    """A table reservation with its time slot, guests, payment and pre-order snapshot."""

    __tablename__ = "reservations"
    __table_args__ = (
        Index("ix_reservations_restaurant_date_status", "restaurant_id", "reservation_date", "status"),
        Index("ix_reservations_restaurant_user_date", "restaurant_id", "user_id", "reservation_date"),
        Index("ix_reservations_user_date", "user_id", "reservation_date"),
        Index("ix_reservations_user_no_show_at", "user_id", "no_show_at"),
        # Campaign redemption counts (global and per customer) under the campaign row lock.
        Index(
            "ix_reservations_campaign_user",
            "campaign_id",
            "user_id",
            postgresql_where=text("campaign_id IS NOT NULL"),
        ),
        # Expiry worker and lapsed-hold release scan only open holds.
        Index(
            "ix_reservations_open_holds",
            "hold_expires_at",
            postgresql_where=text("status = 'PENDING_PAYMENT'"),
        ),
        # One booking per customer per client-generated Idempotency-Key.
        Index(
            "uq_reservations_user_client_request_key",
            "user_id",
            "client_request_key",
            unique=True,
            postgresql_where=text("client_request_key IS NOT NULL"),
        ),
        CheckConstraint(
            "status IN ('PENDING_PAYMENT','CONFIRMED','SEATED','COMPLETED','CANCELLED','REJECTED','NO_SHOW','EXPIRED')",
            name="ck_reservations_status",
        ),
        CheckConstraint("allocation_type IN ('TABLE','FLEXI')", name="ck_reservations_allocation_type"),
        # A queue entry is offered capacity at most once (idempotent promotion).
        Index(
            "uq_reservations_queue_entry",
            "queue_entry_id",
            unique=True,
            postgresql_where=text("queue_entry_id IS NOT NULL"),
        ),
        # Target of booking_sessions' composite owner foreign key (DBR integrity).
        UniqueConstraint("id", "user_id", "restaurant_id", name="uq_reservations_id_owner"),
        # Flexi capacity checks scan overlapping Flexi Seating bookings of one restaurant and date.
        Index(
            "ix_reservations_flexi_day",
            "restaurant_id",
            "reservation_date",
            postgresql_where=text("allocation_type = 'FLEXI'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    restaurant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("restaurants.id", ondelete="CASCADE"), nullable=False
    )
    reservation_date: Mapped[date] = mapped_column(Date, nullable=False)
    start_time: Mapped[time] = mapped_column(Time, nullable=False)
    end_time: Mapped[time] = mapped_column(Time, nullable=False)
    number_of_guests: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default=ReservationStatus.PENDING_PAYMENT.value)
    special_request: Mapped[str | None] = mapped_column(Text)
    hold_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=True)
    fee_amount: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    base_fee_amount: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)
    extra_hour_rate: Mapped[Decimal] = mapped_column(
        Numeric(10, 2), nullable=False, default=Decimal("0.00"), server_default="0.00"
    )
    extra_hours: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    extra_fee_amount: Mapped[Decimal] = mapped_column(
        Numeric(10, 2), nullable=False, default=Decimal("0.00"), server_default="0.00"
    )
    payment_status: Mapped[str] = mapped_column(String(20), nullable=False, default=PaymentStatus.PENDING.value)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    razorpay_order_id: Mapped[str | None] = mapped_column(String(80), nullable=True, unique=True)
    razorpay_payment_id: Mapped[str | None] = mapped_column(String(80), nullable=True, unique=True)
    preorder_payment_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    preorder_paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    preorder_payment_method: Mapped[str | None] = mapped_column(String(30), nullable=True)
    fulfillment_type: Mapped[str] = mapped_column(
        String(20), nullable=False, default=ReservationFulfillmentType.TABLE_ONLY.value
    )
    payment_method: Mapped[str] = mapped_column(String(30), nullable=False, default=PaymentMethod.PAY_AT_DESK.value)
    preorder_items: Mapped[list | None] = mapped_column(JSON, nullable=True)
    preorder_total: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False, default=Decimal("0.00"))
    preorder_discount: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False, default=Decimal("0.00"))
    preorder_tax_percent: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False, default=Decimal("0.00"))
    preorder_tax_amount: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False, default=Decimal("0.00"))
    preorder_offer_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("food_order_offers.id", ondelete="SET NULL"), nullable=True
    )
    preorder_offer_code: Mapped[str | None] = mapped_column(String(40), nullable=True)
    # Promotional campaign applied to the reservation fee. ``fee_amount`` is the
    # amount actually charged (after the discount), so payment verification,
    # refunds and the restaurant ledger keep using it unchanged;
    # ``fee_before_discount`` keeps the gross fee for invoices and receipts.
    campaign_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("promotional_campaigns.id", ondelete="SET NULL"), nullable=True
    )
    campaign_code: Mapped[str | None] = mapped_column(String(40), nullable=True)
    campaign_title: Mapped[str | None] = mapped_column(String(120), nullable=True)
    campaign_discount_amount: Mapped[Decimal] = mapped_column(
        Numeric(10, 2), nullable=False, default=Decimal("0.00"), server_default="0.00"
    )
    fee_before_discount: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)
    checked_in_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    no_show_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    confirmation_email_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # Client-generated Idempotency-Key of the booking request (double-submit protection).
    client_request_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # How seating was secured (app/models/seating.py): TABLE = Table Confirmed,
    # FLEXI = Flexi Seating (provisional tables, final assignment by the restaurant).
    allocation_type: Mapped[str] = mapped_column(String(20), nullable=False, default="TABLE", server_default="TABLE")
    # Set when the restaurant finalised the seating of a Flexi Seating booking.
    seating_assigned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    seating_assigned_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    # The Table Queue entry this booking was offered to (promotion), if any.
    queue_entry_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("table_queue_entries.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )
    assignments: Mapped[list["ReservationTable"]] = relationship(
        back_populates="reservation", cascade="all, delete-orphan"
    )
    orders: Mapped[list["FoodOrder"]] = relationship(back_populates="reservation")


class ReservationTable(Base):
    """A table assigned to a reservation.

    ``booked_during`` and ``blocks_table`` are maintained by database triggers
    (migration 0061) from the parent reservation: the slot as a local
    wall-clock ``tsrange`` ``[start, end)`` and whether the booking currently
    holds the table. The ``ex_reservation_tables_no_overlap`` exclusion
    constraint then makes two overlapping blocking bookings of one table
    impossible, even for code paths that skip ``lock_tables``. Application code
    never writes ``booked_during``; it only clears ``blocks_table`` for lapsed
    holds (``reservation_booking.release_lapsed_holds``).
    """

    __tablename__ = "reservation_tables"
    __table_args__ = (
        Index("ix_reservation_tables_table", "table_id"),
        Index("ix_reservation_tables_reservation", "reservation_id"),
        ExcludeConstraint(
            ("table_id", "="),
            ("booked_during", "&&"),
            name="ex_reservation_tables_no_overlap",
            using="gist",
            where=text("blocks_table"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    reservation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("reservations.id", ondelete="CASCADE"), nullable=False
    )
    table_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("dining_tables.id", ondelete="RESTRICT"), nullable=False
    )
    booked_during = mapped_column(TSRANGE, nullable=True, server_default=FetchedValue(), server_onupdate=FetchedValue())
    blocks_table: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false"), server_onupdate=FetchedValue()
    )
    reservation: Mapped[Reservation] = relationship(back_populates="assignments")
    table: Mapped["DiningTable"] = relationship()


from app.models.dining import DiningTable  # noqa: E402
