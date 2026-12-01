"""Expire reservation payment holds that were not paid in time."""

from __future__ import annotations

import asyncio
import logging

from app.core.config import settings
from app.db.database import session_scope
from app.services.reservation_booking import expire_overdue_holds

logger = logging.getLogger(__name__)


def expire_pending_reservations(batch_size: int = 100) -> int:
    """Expire overdue unpaid reservations in one transaction and return how many changed."""
    with session_scope() as db:
        return expire_overdue_holds(db, batch_size=batch_size)


async def run_expiry_loop(interval_seconds: int | None = None) -> None:
    """Expire lapsed holds periodically until cancelled (started from the app lifespan).

    Every worker may run the loop: rows are claimed with ``FOR UPDATE SKIP LOCKED``.
    """
    interval = settings.reservation_expiry_interval_seconds if interval_seconds is None else interval_seconds
    while True:
        try:
            expired = await asyncio.to_thread(expire_pending_reservations)
            if expired:
                logger.info("Expired %s unpaid reservation hold(s)", expired)
        except Exception:
            logger.exception("Reservation hold expiry run failed")
        await asyncio.sleep(interval)
