"""Enqueue background work from the API without ever making a request depend on the broker.

Every ``dispatch_*`` function publishes a Celery task when ``CELERY_ENABLED`` is
true and falls back to the pre-Celery in-process behaviour when Celery is off
or Redis cannot be reached. Call them only **after** the business transaction
has committed (or, for auth e-mail, where a failure must still roll it back):
publishing a task and committing PostgreSQL are not atomic, which is why each
recoverable job also has a database-driven sweep (see ``email_tasks``).
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from typing import Any

from app.core.config import settings

logger = logging.getLogger("app.tasks")

# After a failed publish, skip the broker for a short while so a Redis outage
# costs one connection timeout, not one per request.
BROKER_COOLDOWN_SECONDS = 30.0
_broker_down_until = 0.0
_lock = threading.Lock()


def _broker_cooling_down() -> bool:
    return time.monotonic() < _broker_down_until


def _mark_broker_down() -> None:
    global _broker_down_until
    with _lock:
        _broker_down_until = time.monotonic() + BROKER_COOLDOWN_SECONDS


def reset_broker_state() -> None:
    """Forget a previous broker failure (tests, or after Redis is known to be back)."""
    global _broker_down_until
    with _lock:
        _broker_down_until = 0.0


def publish(task: Any, *, args: tuple | list = (), kwargs: dict | None = None, **options: Any) -> bool:
    """Publish ``task``; return False (never raise) when Celery is disabled or the broker is unavailable."""
    if not settings.celery_enabled or _broker_cooling_down():
        return False
    try:
        task.apply_async(args=args, kwargs=kwargs, **options)
    except Exception as exc:  # noqa: BLE001 - any broker/transport failure means "run it another way"
        _mark_broker_down()
        logger.warning(
            "event=enqueue_failed task=%s exc_type=%s fallback=inline cooldown_s=%s",
            getattr(task, "name", "?"),
            type(exc).__name__,
            BROKER_COOLDOWN_SECONDS,
        )
        return False
    return True


def dispatch_email(*, expires_seconds: int | None = None, **message: Any) -> None:
    """Send a branded e-mail in the background.

    ``message`` takes the keyword arguments of ``send_branded_email`` (no
    attachments). Inline fallback keeps the old contract: delivery failures
    raise ``HTTPException(503, error_detail)``. ``expires_seconds`` drops a
    queued message nobody delivered in time (e.g. a 2-minute OTP).
    """
    from app.core.email import send_branded_email

    if not settings.celery_enabled:
        send_branded_email(**message)
        return

    from app.tasks.base import mask_email
    from app.tasks.email_tasks import EmailPayload, send_email

    payload = EmailPayload.model_validate(message).model_dump()
    # Never expose codes or passwords in worker logs / Flower: show only a masked recipient.
    summary = repr({"to": mask_email(payload["to"]), "subject": payload["subject"]})
    if publish(send_email, kwargs=payload, kwargsrepr=summary, argsrepr="()", expires=expires_seconds):
        return
    send_branded_email(**payload)


def dispatch_reservation_confirmation(reservation_id: uuid.UUID) -> None:
    """Send the reservation confirmation e-mail (idempotent: sent once per reservation)."""
    if settings.celery_enabled:
        from app.tasks.email_tasks import send_reservation_confirmation

        if publish(send_reservation_confirmation, args=(str(reservation_id),)):
            return
    from app.services.reservation_email import send_reservation_confirmation_in_background

    send_reservation_confirmation_in_background(reservation_id)


def dispatch_released_capacity() -> None:
    """Promote Table Queue entries after a commit that released tables (best effort; Beat retries)."""
    if settings.celery_enabled:
        from app.tasks.reservation_tasks import process_released_capacity

        if publish(process_released_capacity):
            return
    from app.db.database import SessionLocal
    from app.services.table_queue import process_capacity_events

    try:
        process_capacity_events(SessionLocal)
    except Exception:
        logger.exception("Immediate capacity processing failed; the worker will retry")
