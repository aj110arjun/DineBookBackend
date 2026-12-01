"""Date-scoped seating availability shared by booking and floor previews."""

from datetime import datetime, timedelta, timezone

from sqlalchemy import or_

from app.core.config import settings

from app.models.reservation import (
    BLOCKING_RESERVATION_STATUSES,
    Reservation,
    ReservationStatus,
    ReservationTable,
)

RESTAURANT_TIMEZONE = settings.restaurant_tz
RESERVATION_DURATION = timedelta(minutes=90)


def table_statuses(db, tables, day, start, end, *, exclude_reservation_id=None):
    """Return computed statuses without changing a table's operational state.

    Blocking reservations are CONFIRMED/SEATED bookings and PENDING_PAYMENT
    bookings whose payment hold has not lapsed. ``exclude_reservation_id``
    ignores one booking (used when re-checking a booking's own tables).
    """
    begins = datetime.combine(day, start)
    finishes = datetime.combine(day, end)
    if finishes <= begins:
        finishes += timedelta(days=1)
    table_ids = [table.id for table in tables]
    blocked = {}
    if table_ids:
        now = datetime.now(timezone.utc)
        bookings = (
            db.query(ReservationTable.table_id, Reservation)
            .join(Reservation, Reservation.id == ReservationTable.reservation_id)
            .filter(
                ReservationTable.table_id.in_(table_ids),
                Reservation.status.in_(BLOCKING_RESERVATION_STATUSES),
                Reservation.reservation_date >= day - timedelta(days=1),
                Reservation.reservation_date <= finishes.date(),
                or_(
                    Reservation.status != ReservationStatus.PENDING_PAYMENT,
                    Reservation.hold_expires_at.is_(None),
                    Reservation.hold_expires_at > now,
                ),
                *([Reservation.id != exclude_reservation_id] if exclude_reservation_id is not None else []),
            )
            .all()
        )
        for table_id, booking in bookings:
            booking_start = datetime.combine(booking.reservation_date, booking.start_time)
            booking_end = datetime.combine(booking.reservation_date, booking.end_time)
            if booking_end <= booking_start:
                booking_end += timedelta(days=1)
            if booking_start < finishes and booking_end > begins:
                status = "occupied" if booking.status == ReservationStatus.SEATED else "reserved"
                if blocked.get(table_id) != "occupied":
                    blocked[table_id] = status
    result = {}
    for table in tables:
        status = table.status
        # Manual occupancy/reservation applies to the local date it was set.
        # Future bookings are represented by Reservation rows, never this flag.
        if status in ("occupied", "reserved"):
            changed = table.updated_at
            if changed is not None:
                if changed.tzinfo is None:
                    changed = changed.replace(tzinfo=timezone.utc)
                changed_day = changed.astimezone(RESTAURANT_TIMEZONE).date()
            else:
                changed_day = datetime.now(RESTAURANT_TIMEZONE).date()
            if day != changed_day:
                status = "available"
        result[table.id] = blocked.get(table.id, status) if status == "available" else status
    return result
