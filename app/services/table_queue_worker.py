"""Periodic Table Queue work: process released capacity (promotions) and expire stale entries."""

from __future__ import annotations

import asyncio
import logging

from app.core.config import settings
from app.db.database import SessionLocal, session_scope
from app.services.table_queue import expire_stale_entries, process_capacity_events

logger = logging.getLogger(__name__)


def run_table_queue_once() -> tuple[int, int]:
    """One pass: expire stale waiting entries, then process pending capacity events."""
    with session_scope() as db:
        expired = expire_stale_entries(db)
    processed = process_capacity_events(SessionLocal)
    return expired, processed


async def run_table_queue_loop(interval_seconds: int | None = None) -> None:
    """Run until cancelled (started from the app lifespan). Safe on every worker: rows use SKIP LOCKED."""
    interval = settings.table_queue_interval_seconds if interval_seconds is None else interval_seconds
    while True:
        try:
            expired, processed = await asyncio.to_thread(run_table_queue_once)
            if expired or processed:
                logger.info("Table Queue: %s entries expired, %s capacity events processed", expired, processed)
        except Exception:
            logger.exception("Table Queue run failed")
        await asyncio.sleep(interval)
