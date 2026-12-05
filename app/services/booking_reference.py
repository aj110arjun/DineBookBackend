"""DineBook Booking Reference (DBR) generation, lifecycle and lookup.

* Format: 12 characters, uppercase letters and digits only, e.g. ``7K92M4X8P6QR``
  (no prefix, hyphen, space or other symbol). New references are drawn with
  ``secrets`` from a 30-symbol subset of A–Z/0–9 that leaves out look-alikes
  (0/O, 1/I/L, U) so they are easy to read aloud: 30^12 ≈ 5.3 × 10^17
  (~59 bits), unrelated to any internal id, so they cannot be guessed or
  enumerated. The database accepts any ``[A-Z0-9]{10,16}`` value.
* Legacy references issued as ``DBR-XXXXX-XXXXX`` were converted by migration
  0064 to their 10 characters without prefix and dashes (a one-to-one mapping,
  checked for uniqueness before it ran). Typing the old form still finds them.
* Created by ``ensure_booking_session`` in the same transaction as the
  reservation (called from ``record_reservation_event`` when a reservation is
  first recorded). A collision on the unique reference is retried inside a
  savepoint; a concurrent creation for the same reservation (unique
  ``reservation_id``) returns the existing row, so retries and duplicate
  requests never produce two DBRs.
* A DBR is a *reference*, never a credential: every lookup also checks the
  caller (owner customer, the restaurant's staff, or a platform admin) and
  answers 404 for anyone else, so a valid-looking DBR reveals nothing.
"""

from __future__ import annotations

import re
import secrets
import uuid

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, object_session
from sqlalchemy.orm.exc import UnmappedInstanceError

from app.models.booking import RESERVATION_TO_BOOKING_STATUS, BookingSession, BookingStatus
from app.models.reservation import Reservation

ALPHABET = "23456789ABCDEFGHJKMNPQRSTVWXYZ"  # 30 of A–Z/0–9; look-alike characters removed
REFERENCE_LENGTH = 12
LEGACY_LENGTH = 10  # converted ``DBR-XXXXX-XXXXX`` references (migration 0064)
STORED_PATTERN = re.compile(r"^[A-Z0-9]{10,16}$")  # mirrors ck_booking_sessions_reference
MAX_ATTEMPTS = 8


def generate_reference() -> str:
    """Generate a random booking reference from an unambiguous alphabet."""
    return "".join(secrets.choice(ALPHABET) for _ in range(REFERENCE_LENGTH))


def normalize_reference(value: str | None) -> str | None:
    """Stored form of a reference typed or pasted by a person, or None if it cannot be one.

    Case, spaces and hyphens are tolerated on input only (``7k92 m4x8 p6qr``);
    the old ``DBR-XXXXX-XXXXX`` form maps to its converted 10 characters.
    """
    if not value:
        return None
    compact = re.sub(r"[\s_-]", "", value.strip().upper())
    if len(compact) == LEGACY_LENGTH + 3 and compact.startswith("DBR"):
        compact = compact[3:]
    if len(compact) not in (REFERENCE_LENGTH, LEGACY_LENGTH):
        return None
    return compact if STORED_PATTERN.match(compact) else None


def reference_exists(db: Session, reference: str | None, **scope) -> bool:
    """Whether a DBR exists inside the given scope (e.g. ``restaurant_id=...``).

    Searches use this so a 12-letter name is not mistaken for a reference.
    """
    if not reference:
        return False
    query = db.query(BookingSession.id).filter(BookingSession.public_reference == reference)
    for column, value in scope.items():
        query = query.filter(getattr(BookingSession, column) == value)
    return db.query(query.exists()).scalar()


def booking_status_for(reservation: Reservation) -> str:
    """Return the booking status that matches a reservation's status."""
    status = str(getattr(reservation.status, "value", reservation.status))
    return RESERVATION_TO_BOOKING_STATUS.get(status, BookingStatus.BOOKED).value


def session_for_reservation(db: Session, reservation_id: uuid.UUID) -> BookingSession | None:
    """Return the booking session for a reservation, or ``None``."""
    return db.query(BookingSession).filter(BookingSession.reservation_id == reservation_id).one_or_none()


def ensure_booking_session(db: Session, reservation: Reservation) -> BookingSession:
    """Return the reservation's booking session, creating it (with a fresh DBR) if needed."""
    existing = session_for_reservation(db, reservation.id)
    if existing is not None:
        return existing
    db.flush()  # the composite owner FK needs the reservation row
    for _ in range(MAX_ATTEMPTS):
        session = BookingSession(
            public_reference=generate_reference(),
            customer_id=reservation.user_id,
            restaurant_id=reservation.restaurant_id,
            reservation_id=reservation.id,
            status=booking_status_for(reservation),
        )
        savepoint = db.begin_nested()
        try:
            db.add(session)
            db.flush()
            savepoint.commit()
            return session
        except IntegrityError as exc:
            savepoint.rollback()
            constraint = getattr(getattr(exc.orig, "diag", None), "constraint_name", "") or str(exc.orig)
            if "uq_booking_sessions_reservation" in constraint:
                concurrent = session_for_reservation(db, reservation.id)
                if concurrent is not None:
                    return concurrent
            if "uq_booking_sessions_reference" not in constraint:
                raise
    raise RuntimeError("Could not allocate a unique booking reference.")


def sync_booking_session(db: Session, reservation: Reservation, *, created: bool) -> BookingSession | None:
    """Keep the booking status in step with the reservation (same transaction).

    A DBR is issued only for reservations created from now on (``created``);
    reservations that predate the DBR feature are never given one later.
    """
    session = ensure_booking_session(db, reservation) if created else session_for_reservation(db, reservation.id)
    if session is not None:
        status = booking_status_for(reservation)
        if session.status != status:
            session.status = status
    return session


def reference_for_reservation(db: Session, reservation_id: uuid.UUID | None) -> str | None:
    """The reservation's DBR, or None for walk-ins and reservations made before DBRs existed."""
    if reservation_id is None:
        return None
    return db.query(BookingSession.public_reference).filter(BookingSession.reservation_id == reservation_id).scalar()


def _session_of(instance, db: Session | None) -> Session | None:
    if db is not None:
        return db
    try:
        return object_session(instance)
    except UnmappedInstanceError:
        return None


def customer_reference(reservation: Reservation, db: Session | None = None) -> str:
    """The one reference a customer sees for a reservation journey.

    The DBR; only reservations made before DBRs existed fall back to their
    legacy ``RES-…`` code so historical records stay identifiable.
    """
    db = _session_of(reservation, db)
    reference = reference_for_reservation(db, reservation.id) if db is not None else None
    return reference or f"RES-{reservation.id.hex[:8].upper()}"


def order_code(order, db: Session | None = None) -> str:
    """How an order is named in messages and ledger text.

    An order that belongs to a reservation journey is named by the journey's
    DBR (``booking 7K92M4X8P6QR``), never by a separate code; walk-in and spot
    orders keep their own ``ORD-…`` number.
    """
    db = _session_of(order, db)
    reservation_id = getattr(order, "reservation_id", None)
    reference = reference_for_reservation(db, reservation_id) if db is not None else None
    return f"booking {reference}" if reference else f"ORD-{order.id.hex[:8].upper()}"


def booking_references(db: Session, reservation_ids) -> dict[uuid.UUID, str]:
    """{reservation_id: DBR} for many reservations in one query (used by list payloads)."""
    ids = {rid for rid in reservation_ids if rid}
    if not ids:
        return {}
    rows = db.query(BookingSession.reservation_id, BookingSession.public_reference).filter(
        BookingSession.reservation_id.in_(ids)
    )
    return {reservation_id: reference for reservation_id, reference in rows}
