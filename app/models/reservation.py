import uuid
from datetime import date, datetime, time, timezone
from decimal import Decimal
from enum import Enum
from typing import TYPE_CHECKING

from sqlalchemy import Date, DateTime, ForeignKey, Index, Integer, JSON, Numeric, String, Text, Time
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.database import Base
from app.models.payment_values import PaymentMethod, PaymentStatus

if TYPE_CHECKING:
    from app.models.orders import FoodOrder


class ReservationStatus(str, Enum):
    PENDING_PAYMENT = "PENDING_PAYMENT"
    CONFIRMED = "CONFIRMED"
    SEATED = "SEATED"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"
    REJECTED = "REJECTED"
    NO_SHOW = "NO_SHOW"
    EXPIRED = "EXPIRED"


class ReservationFulfillmentType(str, Enum):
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
    __tablename__ = "reservations"
    __table_args__ = (
        Index("ix_reservations_restaurant_date_status", "restaurant_id", "reservation_date", "status"),
        Index("ix_reservations_restaurant_user_date", "restaurant_id", "user_id", "reservation_date"),
        Index("ix_reservations_user_date", "user_id", "reservation_date"),
        Index("ix_reservations_user_no_show_at", "user_id", "no_show_at"),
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
    checked_in_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    no_show_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    confirmation_email_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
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
    __tablename__ = "reservation_tables"
    __table_args__ = (Index("ix_reservation_tables_table", "table_id"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    reservation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("reservations.id", ondelete="CASCADE"), nullable=False
    )
    table_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("dining_tables.id", ondelete="RESTRICT"), nullable=False
    )
    reservation: Mapped[Reservation] = relationship(back_populates="assignments")
    table: Mapped["DiningTable"] = relationship()


from app.models.dining import DiningTable  # noqa: E402
