"""Reservation maintenance tasks: unpaid-hold expiry and Table Queue capacity processing.

These reuse the existing services (``reservation_expiry``, ``table_queue_worker``)
that the in-process asyncio loops already call; rows are claimed with
``FOR UPDATE SKIP LOCKED``, so the work is idempotent and safe on any worker.
Reservation creation and table allocation are never done here.
"""

from __future__ import annotations

import logging

from app.core.celery_app import celery_app
from app.db.database import SessionLocal
from app.services.reservation_expiry import expire_pending_reservations
from app.services.table_queue import process_capacity_events
from app.services.table_queue_worker import run_table_queue_once
from app.tasks.base import single_run

logger = logging.getLogger("app.tasks")

# Locks outlive the hard time limit so an overrunning job never overlaps the next tick.
LOCK_TTL_SECONDS = 120


@celery_app.task(name="dinebook.reservations.expire_holds", soft_time_limit=60, time_limit=90)
def expire_reservation_holds(batch_size: int = 100) -> int:
    """Move lapsed, unpaid Razorpay holds to EXPIRED and release their tables and offer claims."""
    batch_size = max(1, min(int(batch_size), 500))
    with single_run("expire-reservation-holds", LOCK_TTL_SECONDS) as acquired:
        if not acquired:
            logger.info("event=job_skipped job=expire_reservation_holds reason=previous_run_active")
            return 0
        total = 0
        # Drain in batches so a backlog after downtime clears in one run.
        for _ in range(20):
            expired = expire_pending_reservations(batch_size=batch_size)
            total += expired
            if expired < batch_size:
                break
    if total:
        logger.info("event=holds_expired count=%s", total)
    return total


@celery_app.task(name="dinebook.reservations.process_table_queue", soft_time_limit=90, time_limit=110)
def process_table_queue() -> dict[str, int]:
    """Expire stale queue entries and promote waiting guests into released capacity."""
    with single_run("process-table-queue", LOCK_TTL_SECONDS) as acquired:
        if not acquired:
            return {"expired": 0, "processed": 0, "skipped": 1}
        expired, processed = run_table_queue_once()
    if expired or processed:
        logger.info("event=table_queue_processed expired=%s processed=%s", expired, processed)
    return {"expired": expired, "processed": processed, "skipped": 0}


@celery_app.task(name="dinebook.reservations.process_released_capacity", soft_time_limit=90, time_limit=110)
def process_released_capacity() -> int:
    """Immediate queue promotion after a cancellation/no-show committed (enqueued by the API).

    Capacity events are an outbox in PostgreSQL; if this task is lost the
    periodic ``process_table_queue`` job handles the same rows.
    """
    return process_capacity_events(SessionLocal)
