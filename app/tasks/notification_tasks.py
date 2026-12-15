"""Notification tasks: upcoming-reservation reminders.

In-app notifications stay database rows written in a transaction (the SSE
stream at ``/api/events/stream`` delivers them); a task only writes those rows
in its own session, exactly like the API does. E-mail goes to the ``email`` queue.
"""

from __future__ import annotations

import logging
import uuid

from app.core.celery_app import celery_app
from app.services.reservation_reminders import create_reminder_notification, due_reminder_ids, reminder_dedupe_key
from app.tasks.base import claim_once, release_claim, single_run, task_session

logger = logging.getLogger("app.tasks")

# Long enough to outlive the reminder window; the in-app notification's
# dedupe key is the durable second guard.
REMINDER_CLAIM_TTL_SECONDS = 3 * 24 * 3600


@celery_app.task(name="dinebook.notifications.send_reservation_reminders", soft_time_limit=120, time_limit=150)
def send_reservation_reminders() -> int:
    """Find reservations entering the reminder window and remind each customer exactly once."""
    from app.tasks.email_tasks import send_reservation_reminder

    sent = 0
    with single_run("send-reservation-reminders", ttl_seconds=180) as acquired:
        if not acquired:
            return 0
        with task_session() as db:
            candidates = due_reminder_ids(db)
        for reservation_id in candidates:
            key = reminder_dedupe_key(reservation_id)
            if not claim_once(key, REMINDER_CLAIM_TTL_SECONDS):
                continue  # already reminded (or another run is reminding it)
            try:
                _remind(reservation_id)
                send_reservation_reminder.apply_async(args=(str(reservation_id),))
            except Exception:
                # Let the next scan retry; the in-app row's dedupe key stops a second notification.
                release_claim(key)
                logger.exception("event=reminder_failed reservation_id=%s", reservation_id)
                continue
            sent += 1
    if sent:
        logger.info("event=reminders_queued count=%s", sent)
    return sent


def _remind(reservation_id: uuid.UUID) -> None:
    with task_session() as db:
        create_reminder_notification(db, reservation_id)
