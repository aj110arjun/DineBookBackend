"""Celery application: Redis broker, task defaults, queues, Beat schedule and worker lifecycle hooks.

Kept separate from ``app.main`` so workers never build the FastAPI app.

    celery -A app.core.celery_app.celery_app worker --loglevel=info
    celery -A app.core.celery_app.celery_app beat --loglevel=info

Delivery is at-least-once: every task is written to be safe if it runs twice.
"""

from __future__ import annotations

import logging
import time
from datetime import timedelta
from typing import Any

from celery import Celery, signals
from celery.schedules import crontab
from kombu import Queue

from app.core.config import Settings, settings

logger = logging.getLogger("app.tasks")

DEFAULT_QUEUE = "default"
EMAIL_QUEUE = "email"

TASK_MODULES = [
    "app.tasks.email_tasks",
    "app.tasks.reservation_tasks",
    "app.tasks.notification_tasks",
    "app.tasks.cleanup_tasks",
    "app.tasks.payment_tasks",
]

# Beat entry -> (task name, interval). Each periodic job is also guarded by a
# Redis single-run lock inside the task, so a slow run never overlaps the next.
REMINDER_SCAN_SECONDS = 300
CONFIRMATION_SWEEP_SECONDS = 600
PAYMENT_RECONCILIATION_SECONDS = 900


def build_beat_schedule(config: Settings) -> dict[str, dict[str, Any]]:
    """Return the Beat schedule for ``config``; jobs disabled by their setting are left out."""
    schedule: dict[str, dict[str, Any]] = {}
    if config.reservation_expiry_interval_seconds > 0:
        interval = config.reservation_expiry_interval_seconds
        schedule["expire-reservation-holds"] = {
            "task": "dinebook.reservations.expire_holds",
            "schedule": timedelta(seconds=interval),
            "options": {"expires": interval},
        }
    if config.table_queue_interval_seconds > 0:
        interval = config.table_queue_interval_seconds
        schedule["process-table-queue"] = {
            "task": "dinebook.reservations.process_table_queue",
            "schedule": timedelta(seconds=interval),
            "options": {"expires": interval},
        }
    if config.reservation_reminder_lead_minutes > 0:
        schedule["send-reservation-reminders"] = {
            "task": "dinebook.notifications.send_reservation_reminders",
            "schedule": timedelta(seconds=REMINDER_SCAN_SECONDS),
            "options": {"expires": REMINDER_SCAN_SECONDS},
        }
    schedule["sweep-unsent-reservation-confirmations"] = {
        "task": "dinebook.email.sweep_unsent_reservation_confirmations",
        "schedule": timedelta(seconds=CONFIRMATION_SWEEP_SECONDS),
        "options": {"expires": CONFIRMATION_SWEEP_SECONDS},
    }
    # Daily maintenance in the restaurant timezone (Asia/Kolkata), off-peak.
    schedule["purge-expired-verification-codes"] = {
        "task": "dinebook.cleanup.purge_expired_verification_codes",
        "schedule": crontab(hour=3, minute=10),
    }
    schedule["purge-stale-rate-limit-buckets"] = {
        "task": "dinebook.cleanup.purge_stale_rate_limit_buckets",
        "schedule": crontab(hour=3, minute=25),
    }
    schedule["purge-expired-ai-conversations"] = {
        "task": "dinebook.cleanup.purge_expired_ai_conversations",
        "schedule": crontab(hour=3, minute=40),
    }
    if config.payment_reconciliation_enabled:
        schedule["reconcile-expired-razorpay-holds"] = {
            "task": "dinebook.payments.reconcile_expired_razorpay_holds",
            "schedule": timedelta(seconds=PAYMENT_RECONCILIATION_SECONDS),
            "options": {"expires": PAYMENT_RECONCILIATION_SECONDS},
        }
    return schedule


def configure(app: Celery, config: Settings) -> None:
    """Apply DineBook's Celery configuration to ``app``."""
    connect_timeout = config.celery_broker_connect_timeout_seconds
    app.conf.update(
        broker_url=config.celery_broker_url,
        result_backend=config.celery_result_backend or None,
        # Serialization: JSON only, never pickle (task arguments are untrusted input).
        task_serializer="json",
        result_serializer="json",
        accept_content=["json"],
        # Results are not used by callers; outcomes live in PostgreSQL and logs.
        task_ignore_result=True,
        task_store_errors_even_if_ignored=False,
        result_expires=config.celery_result_expires_seconds,
        result_extended=False,
        # Timezone: schedules use the restaurant timezone; timestamps stay UTC.
        timezone=config.restaurant_timezone,
        enable_utc=True,
        # Reliability: ack after the task finishes so a crashed worker's task is
        # redelivered; tasks are idempotent. Prefetch 1 keeps long SMTP sends
        # from starving other jobs.
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        worker_prefetch_multiplier=1,
        task_soft_time_limit=config.celery_task_soft_time_limit_seconds,
        task_time_limit=config.celery_task_time_limit_seconds,
        worker_max_tasks_per_child=500,
        worker_cancel_long_running_tasks_on_connection_loss=True,
        # Broker connection: fail fast when publishing from the API so the
        # request can fall back instead of hanging; workers keep retrying.
        broker_connection_timeout=connect_timeout,
        broker_connection_retry_on_startup=True,
        broker_connection_max_retries=None,
        broker_pool_limit=10,
        broker_transport_options={
            "socket_connect_timeout": connect_timeout,
            "socket_timeout": 10,
            "socket_keepalive": True,
            "health_check_interval": 30,
            "retry_on_timeout": True,
            # Must exceed the longest task runtime + any countdown, or Redis
            # redelivers a task that is still running.
            "visibility_timeout": 3600,
        },
        redis_socket_connect_timeout=connect_timeout,
        redis_socket_timeout=10,
        redis_retry_on_timeout=True,
        result_backend_transport_options={"retry_policy": {"timeout": 5.0}},
        task_publish_retry=True,
        task_publish_retry_policy={"max_retries": 2, "interval_start": 0, "interval_step": 0.5, "interval_max": 1},
        # Queues: e-mail is isolated so a slow SMTP server never delays hold expiry.
        task_default_queue=DEFAULT_QUEUE,
        task_queues=(Queue(DEFAULT_QUEUE), Queue(EMAIL_QUEUE)),
        task_routes={"dinebook.email.*": {"queue": EMAIL_QUEUE}},
        # Monitoring (Flower / celery events).
        worker_send_task_events=True,
        task_send_sent_event=True,
        task_track_started=False,
        worker_hijack_root_logger=False,
        beat_schedule=build_beat_schedule(config),
    )


celery_app = Celery("dinebook", include=TASK_MODULES)
configure(celery_app, settings)


# --------------------------------------------------------------------------- worker lifecycle


@signals.worker_process_init.connect
def _reset_db_pool_in_child(**_: Any) -> None:
    """Prefork children must not reuse pooled connections inherited from the parent process."""
    from app.db.database import engine

    engine.dispose(close=False)


@signals.worker_process_shutdown.connect
def _close_db_pool(**_: Any) -> None:
    from app.db.database import engine

    engine.dispose()


@signals.setup_logging.connect
def _configure_logging(loglevel: Any = None, **_: Any) -> None:
    """Plain key=value log lines (journald friendly); arguments are never logged."""
    level = loglevel if isinstance(loglevel, int) else logging.getLevelName(str(loglevel or "INFO").upper())
    logging.basicConfig(
        level=level if isinstance(level, int) else logging.INFO,
        format="%(asctime)s level=%(levelname)s logger=%(name)s process=%(processName)s %(message)s",
    )


# --------------------------------------------------------------------------- structured task logging

_started: dict[str, float] = {}


@signals.task_prerun.connect
def _log_task_start(task_id: str | None = None, task: Any = None, **_: Any) -> None:
    if task_id:
        _started[task_id] = time.monotonic()


@signals.task_postrun.connect
def _log_task_end(task_id: str | None = None, task: Any = None, state: str | None = None, **_: Any) -> None:
    started = _started.pop(task_id or "", None)
    duration_ms = (time.monotonic() - started) * 1000 if started is not None else -1.0
    logger.info(
        "event=task_finished task=%s task_id=%s state=%s duration_ms=%.1f",
        getattr(task, "name", "?"),
        task_id,
        state,
        duration_ms,
    )


@signals.task_retry.connect
def _log_task_retry(request: Any = None, reason: Any = None, **_: Any) -> None:
    logger.warning(
        "event=task_retry task=%s task_id=%s retries=%s reason=%s",
        getattr(request, "task", "?"),
        getattr(request, "id", "?"),
        getattr(request, "retries", "?"),
        type(reason).__name__,
    )


@signals.task_failure.connect
def _log_task_failure(
    sender: Any = None, task_id: str | None = None, exception: BaseException | None = None, **_: Any
) -> None:
    # Exception type only: messages can carry e-mail addresses or provider text.
    logger.error(
        "event=task_failed task=%s task_id=%s exc_type=%s",
        getattr(sender, "name", "?"),
        task_id,
        type(exception).__name__ if exception else "?",
    )
