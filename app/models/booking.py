"""DineBook Booking Reference (DBR): one customer-facing reference per reservation journey.

A ``BookingSession`` is created in the same transaction as its reservation and
is 1:1 with it. Orders belong to the journey through the existing
``food_orders.reservation_id`` link (pre-orders and orders placed during the
visit); walk-in and spot orders have no reservation and therefore no DBR.
No column is duplicated on ``food_orders``: the reservation link is already
indexed, foreign-keyed and validated by the order endpoints.

The composite foreign key ``(reservation_id, customer_id, restaurant_id)``
makes it impossible at the database level for a booking to point at another
customer's or restaurant's reservation.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from enum import Enum

from sqlalchemy import CheckConstraint, DateTime, ForeignKeyConstraint, Index, String
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.database import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class BookingStatus(str, Enum):
    """Journey status, derived from the reservation in the same transaction."""

    AWAITING_PAYMENT = "AWAITING_PAYMENT"
    BOOKED = "BOOKED"
    CHECKED_IN = "CHECKED_IN"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"
    NO_SHOW = "NO_SHOW"
    EXPIRED = "EXPIRED"


# Reservation status -> booking status (reservation, order and payment statuses stay independent).
RESERVATION_TO_BOOKING_STATUS = {
    "PENDING_PAYMENT": BookingStatus.AWAITING_PAYMENT,
    "CONFIRMED": BookingStatus.BOOKED,
    "SEATED": BookingStatus.CHECKED_IN,
    "COMPLETED": BookingStatus.COMPLETED,
    "CANCELLED": BookingStatus.CANCELLED,
    "REJECTED": BookingStatus.CANCELLED,
    "NO_SHOW": BookingStatus.NO_SHOW,
    "EXPIRED": BookingStatus.EXPIRED,
}


class BookingSession(Base):
    """A customer's reservation journey, identified by one public DineBook Booking Reference."""

    __tablename__ = "booking_sessions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["reservation_id", "customer_id", "restaurant_id"],
            ["reservations.id", "reservations.user_id", "reservations.restaurant_id"],
            name="fk_booking_sessions_reservation_owner",
            ondelete="CASCADE",
        ),
        Index("uq_booking_sessions_reference", "public_reference", unique=True),
        Index("uq_booking_sessions_reservation", "reservation_id", unique=True),
        Index("ix_booking_sessions_customer_created", "customer_id", "created_at"),
        Index("ix_booking_sessions_restaurant_created", "restaurant_id", "created_at"),
        CheckConstraint(
            "status IN ('AWAITING_PAYMENT','BOOKED','CHECKED_IN','COMPLETED','CANCELLED','NO_SHOW','EXPIRED')",
            name="ck_booking_sessions_status",
        ),
        CheckConstraint("public_reference ~ '^[A-Z0-9]{10,16}$'", name="ck_booking_sessions_reference"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    public_reference: Mapped[str] = mapped_column(String(16), nullable=False)
    customer_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    restaurant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    reservation_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default=BookingStatus.BOOKED.value)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow
    )
