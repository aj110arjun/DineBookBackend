"""E-mail tasks (queue ``email``): generic branded mail, reservation confirmation/reminder, recovery sweep."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from celery.exceptions import SoftTimeLimitExceeded
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, EmailStr, Field, ValidationError

from app.core.celery_app import celery_app
from app.core.config import settings
from app.core.email import send_branded_email
from app.models.payment_values import PaymentStatus
from app.models.reservation import Reservation, ReservationStatus
from app.services import reservation_email
from app.services.reservation_reminders import send_reservation_reminder_email
from app.tasks.base import backoff_seconds, mask_email, single_run, smtp_failure_is_retryable, task_session

logger = logging.getLogger("app.tasks")

EMAIL_SOFT_LIMIT = 45  # SMTP operations time out after 15 s each
EMAIL_HARD_LIMIT = 60
# Confirmations not delivered by the immediate task are retried for this long.
CONFIRMATION_SWEEP_MIN_AGE = timedelta(minutes=10)
CONFIRMATION_SWEEP_MAX_AGE = timedelta(hours=24)
CONFIRMATION_SWEEP_LIMIT = 200


class EmailPayload(BaseModel):
    """Validated arguments for ``send_branded_email``; task input is never trusted as-is."""

    model_config = ConfigDict(extra="forbid", str_max_length=4000)

    to: EmailStr
    subject: str = Field(min_length=1, max_length=200)
    title: str = Field(min_length=1, max_length=200)
    intro: str = Field(max_length=2000)
    detail: str = Field(max_length=2000)
    plain_text: str = Field(min_length=1)
    error_detail: str = Field(max_length=300)
    highlight_label: str | None = Field(default=None, max_length=100)
    highlight_value: str | None = Field(default=None, max_length=200)
    action_label: str | None = Field(default=None, max_length=100)
    action_url: str | None = Field(default=None, max_length=500)
    summary_rows: list[tuple[str, str]] | None = Field(default=None, max_length=20)


def _parse_uuid(value: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None


@celery_app.task(
    bind=True,
    name="dinebook.email.send",
    max_retries=settings.celery_email_max_retries,
    soft_time_limit=EMAIL_SOFT_LIMIT,
    time_limit=EMAIL_HARD_LIMIT,
    # A crash after the SMTP server accepted the message must not resend it
    # (OTP and password-reset mail): at-most-once beats duplicates here.
    acks_late=False,
)
def send_email(self: Any, **message: Any) -> str:
    """Deliver one branded e-mail; retry transient SMTP failures with exponential backoff."""
    try:
        payload = EmailPayload.model_validate(message)
    except ValidationError as exc:
        logger.error("event=email_rejected reason=invalid_payload errors=%s", exc.error_count())
        return "rejected"
    if not settings.smtp_host or not settings.smtp_from_email:
        logger.error("event=email_not_sent reason=smtp_not_configured to=%s", mask_email(payload.to))
        return "not_configured"
    try:
        send_branded_email(**payload.model_dump())
    except HTTPException as exc:
        if smtp_failure_is_retryable(exc) and self.request.retries < self.max_retries:
            raise self.retry(exc=exc, countdown=backoff_seconds(self.request.retries))
        logger.error(
            "event=email_failed to=%s cause=%s retries=%s",
            mask_email(payload.to),
            type(exc.__cause__).__name__,
            self.request.retries,
        )
        return "failed"
    except SoftTimeLimitExceeded:
        if self.request.retries < self.max_retries:
            raise self.retry(countdown=backoff_seconds(self.request.retries))
        return "failed"
    logger.info("event=email_sent to=%s", mask_email(payload.to))
    return "sent"


@celery_app.task(
    bind=True,
    name="dinebook.email.reservation_confirmation",
    max_retries=settings.celery_email_max_retries,
    soft_time_limit=EMAIL_SOFT_LIMIT,
    time_limit=EMAIL_HARD_LIMIT,
)
def send_reservation_confirmation(self: Any, reservation_id: str) -> str:
    """Send the confirmation (invoice + pass) once; the reservation row lock makes duplicates harmless."""
    parsed = _parse_uuid(reservation_id)
    if parsed is None:
        logger.error("event=confirmation_rejected reason=invalid_reservation_id")
        return "rejected"
    try:
        with task_session() as db:
            sent = reservation_email.send_reservation_confirmation(db, parsed, raise_on_failure=True)
    except HTTPException as exc:
        if smtp_failure_is_retryable(exc) and self.request.retries < self.max_retries:
            raise self.retry(exc=exc, countdown=backoff_seconds(self.request.retries))
        return "failed"  # the confirmation sweep below retries it later (for up to 24 h)
    except SoftTimeLimitExceeded:
        raise self.retry(countdown=backoff_seconds(self.request.retries))
    return "sent" if sent else "skipped"


@celery_app.task(
    bind=True,
    name="dinebook.email.reservation_reminder",
    max_retries=settings.celery_email_max_retries,
    soft_time_limit=EMAIL_SOFT_LIMIT,
    time_limit=EMAIL_HARD_LIMIT,
    acks_late=False,  # claimed once by the reminder scan; never resend after SMTP accepted it
)
def send_reservation_reminder(self: Any, reservation_id: str) -> str:
    """E-mail an upcoming-reservation reminder (claimed once per reservation by the scan task)."""
    parsed = _parse_uuid(reservation_id)
    if parsed is None:
        logger.error("event=reminder_rejected reason=invalid_reservation_id")
        return "rejected"
    try:
        with task_session() as db:
            sent = send_reservation_reminder_email(db, parsed)
    except HTTPException as exc:
        if smtp_failure_is_retryable(exc) and self.request.retries < self.max_retries:
            raise self.retry(exc=exc, countdown=backoff_seconds(self.request.retries))
        logger.error("event=reminder_failed reservation_id=%s cause=%s", parsed, type(exc.__cause__).__name__)
        return "failed"
    return "sent" if sent else "skipped"


@celery_app.task(name="dinebook.email.sweep_unsent_reservation_confirmations")
def sweep_unsent_reservation_confirmations() -> int:
    """Recovery for the publish/commit gap: re-enqueue confirmations that were paid but never e-mailed.

    ``confirmation_email_sent_at`` is the durable outbox flag, so a lost
    publish, a worker crash or an SMTP outage is retried for 24 hours.
    Customers who opted out of confirmation e-mail are re-checked and skipped.
    """
    now = datetime.now(timezone.utc)
    with single_run("sweep-unsent-confirmations", ttl_seconds=300) as acquired:
        if not acquired:
            return 0
        with task_session() as db:
            ids = [
                row.id
                for row in db.query(Reservation.id)
                .filter(
                    Reservation.status == ReservationStatus.CONFIRMED,
                    Reservation.payment_status == PaymentStatus.PAID,
                    Reservation.confirmation_email_sent_at.is_(None),
                    Reservation.paid_at.is_not(None),
                    Reservation.paid_at <= now - CONFIRMATION_SWEEP_MIN_AGE,
                    Reservation.paid_at >= now - CONFIRMATION_SWEEP_MAX_AGE,
                )
                .order_by(Reservation.paid_at)
                .limit(CONFIRMATION_SWEEP_LIMIT)
                .all()
            ]
        for reservation_id in ids:
            send_reservation_confirmation.apply_async(args=(str(reservation_id),))
    if ids:
        logger.info("event=confirmation_sweep enqueued=%s", len(ids))
    return len(ids)
