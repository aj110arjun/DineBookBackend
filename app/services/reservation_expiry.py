
"""Expire reservation payment holds that were not paid in time."""

from datetime import datetime, timezone

from app.db.database import SessionLocal
from app.models.reservation import Reservation, ReservationStatus
from app.models.payment_values import PaymentStatus


def expire_pending_reservations(batch_size: int = 100) -> int:
    """Expire overdue unpaid reservations and return the number changed."""
    now = datetime.now(timezone.utc)
    db = SessionLocal()

    try:
        reservations = (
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

        for reservation in reservations:
            # Recheck after the row lock is acquired.
            if (
                reservation.status == ReservationStatus.PENDING_PAYMENT
                and reservation.payment_status != PaymentStatus.PAID
                and reservation.hold_expires_at is not None
                and reservation.hold_expires_at <= now
            ):
                reservation.status = ReservationStatus.EXPIRED
                reservation.status_reason = "Payment hold expired."

        count = len(reservations)
        db.commit()
        return count

    except Exception:
        db.rollback()
        raise

    finally:
        db.close()
