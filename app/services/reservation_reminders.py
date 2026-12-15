"""Upcoming-reservation reminders (in-app + e-mail), driven by Celery Beat.

Uses the existing ``RESERVATION_REMINDER`` notification type and the
customer's ``reservation_reminders`` / e-mail preferences. A reminder goes out
once per reservation, ``RESERVATION_REMINDER_LEAD_MINUTES`` before it starts,
for CONFIRMED bookings made before that window opened (a booking made 30
minutes ahead already has its confirmation e-mail).
"""

from __future__ import annotations

import logging
import uuid
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.email import send_branded_email
from app.models.notifications import NotificationCategory, NotificationChannel, NotificationType
from app.models.reservation import Reservation, ReservationStatus
from app.models.restaurant import Restaurant
from app.models.user import User
from app.services.booking_reference import customer_reference
from app.services.customer_settings import customer_notification_allowed
from app.services.notifications import create_notification

logger = logging.getLogger(__name__)

REMINDER_SCAN_LIMIT = 200


def reminder_dedupe_key(reservation_id: uuid.UUID | str) -> str:
    """Notification dedupe key (and Redis claim key) for one reservation's reminder."""
    return f"reservation:{reservation_id}:reminder"


def reservation_start(item: Reservation) -> datetime:
    """Start of the reservation as an aware datetime in the restaurant timezone."""
    return datetime.combine(item.reservation_date, item.start_time, tzinfo=settings.restaurant_tz)


def due_reminder_ids(db: Session, now: datetime | None = None, *, limit: int = REMINDER_SCAN_LIMIT) -> list[uuid.UUID]:
    """Confirmed reservations starting within the reminder lead time that were booked before it began."""
    lead = timedelta(minutes=settings.reservation_reminder_lead_minutes)
    if lead <= timedelta(0):
        return []
    local_now = (now or datetime.now(timezone.utc)).astimezone(settings.restaurant_tz)
    window_end = local_now + lead
    start_today, end_day = local_now.date(), window_end.date()
    if start_today == end_day:
        window = and_(
            Reservation.reservation_date == start_today,
            Reservation.start_time > local_now.time(),
            Reservation.start_time <= window_end.time(),
        )
    else:
        window = or_(
            and_(Reservation.reservation_date == start_today, Reservation.start_time > local_now.time()),
            and_(
                Reservation.reservation_date > start_today,
                Reservation.reservation_date < end_day,
            ),
            and_(Reservation.reservation_date == end_day, Reservation.start_time <= window_end.time()),
        )
    rows = (
        db.query(Reservation)
        .filter(Reservation.status == ReservationStatus.CONFIRMED, window)
        .order_by(Reservation.reservation_date, Reservation.start_time)
        .limit(limit)
        .all()
    )
    due: list[uuid.UUID] = []
    for item in rows:
        created = item.created_at if item.created_at.tzinfo else item.created_at.replace(tzinfo=timezone.utc)
        if created < reservation_start(item) - lead:
            due.append(item.id)
    return due


def _when(item: Reservation, today: date) -> str:
    when = item.start_time.strftime("%I:%M %p").lstrip("0")
    if item.reservation_date == today:
        return f"today at {when}"
    if item.reservation_date == today + timedelta(days=1):
        return f"tomorrow at {when}"
    return f"on {item.reservation_date.strftime('%d %B %Y')} at {when}"


def _load(db: Session, reservation_id: uuid.UUID) -> tuple[Reservation, User, Restaurant] | None:
    item = db.get(Reservation, reservation_id)
    if item is None or item.status != ReservationStatus.CONFIRMED:
        return None
    if reservation_start(item) <= datetime.now(timezone.utc):
        return None  # already started: a reminder would be noise
    customer = db.get(User, item.user_id)
    restaurant = db.get(Restaurant, item.restaurant_id)
    if customer is None or restaurant is None:
        return None
    return item, customer, restaurant


def create_reminder_notification(db: Session, reservation_id: uuid.UUID) -> bool:
    """Write the in-app reminder (and its SSE wake-up) in the caller's transaction; False if not applicable."""
    loaded = _load(db, reservation_id)
    if loaded is None:
        return False
    item, customer, restaurant = loaded
    today = datetime.now(settings.restaurant_tz).date()
    notification = create_notification(
        db,
        customer,
        notification_type=NotificationType.RESERVATION_REMINDER.value,
        category=NotificationCategory.RESERVATION.value,
        title="Upcoming reservation",
        message=f"Your table for {item.number_of_guests} at {restaurant.name} is {_when(item, today)}.",
        restaurant_id=restaurant.id,
        entity_type="reservation",
        entity_id=item.id,
        action_url=f"/customer/profile/reservations/{item.id}",
        dedupe_key=reminder_dedupe_key(item.id),
    )
    return notification is not None


def send_reservation_reminder_email(db: Session, reservation_id: uuid.UUID) -> bool:
    """E-mail the reminder if the booking is still upcoming and the customer allows reminder e-mail.

    Delivery errors propagate (``HTTPException`` from ``send_branded_email``) so the task can retry.
    """
    loaded = _load(db, reservation_id)
    if loaded is None:
        return False
    item, customer, restaurant = loaded
    if not customer.email or not customer_notification_allowed(
        db,
        customer,
        notification_type=NotificationType.RESERVATION_REMINDER.value,
        category=NotificationCategory.RESERVATION.value,
        channel=NotificationChannel.EMAIL.value,
    ):
        return False
    today = datetime.now(settings.restaurant_tz).date()
    reference = customer_reference(item)
    when = _when(item, today)
    link = (
        f"{(settings.frontend_public_url or settings.frontend_url).rstrip('/')}/customer/profile/reservations/{item.id}"
    )
    send_branded_email(
        to=customer.email,
        subject=f"Reminder: your table at {restaurant.name}",
        title="See you soon",
        intro=f"Hi {customer.name}, this is a reminder that your table at {restaurant.name} is {when}.",
        detail="Please arrive a few minutes early and show your reservation pass at the restaurant. "
        "If your plans have changed, you can manage the booking from your DineBook account.",
        plain_text="\n".join(
            [
                f"Hi {customer.name},",
                "",
                f"Your table for {item.number_of_guests} at {restaurant.name} is {when}.",
                f"Booking reference: {reference}",
                f"Manage your booking: {link}",
                "",
                "Warmly,",
                "The DineBook team",
            ]
        ),
        error_detail="Reservation reminder email could not be sent.",
        highlight_label="Booking reference",
        highlight_value=reference,
        summary_rows=[
            ("Restaurant", restaurant.name),
            ("When", when[0].upper() + when[1:]),
            ("Party size", f"{item.number_of_guests} guests"),
        ],
        action_label="View reservation",
        action_url=link,
    )
    return True
