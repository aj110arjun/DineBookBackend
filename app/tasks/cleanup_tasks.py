"""Daily maintenance of temporary data only.

Each task applies a retention rule that already exists in the application;
reservation, payment, wallet, order and customer records are never deleted here.

* expired e-mail verification / reset codes (every reader treats an expired
  row exactly like a missing one);
* rate-limit counters older than one day (the rule ``RequestGuardMiddleware``
  already applies opportunistically);
* customer AI conversations past ``AI_SUPPORT_RETENTION_DAYS`` (the rule of
  ``app.services.customer_ai_maintenance``).

Celery task results expire on their own in Redis (``CELERY_RESULT_EXPIRES_SECONDS``).
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import cast

from sqlalchemy import CursorResult, delete, select

from app.core.celery_app import celery_app
from app.db.database import engine
from app.models.rate_limit import RateLimitBucket
from app.models.user import EmailVerificationCode
from app.services.customer_ai_maintenance import purge_expired
from app.tasks.base import single_run, task_session

logger = logging.getLogger("app.tasks")

BATCH = 1000
MAX_BATCHES = 50
VERIFICATION_CODE_GRACE = timedelta(days=1)
RATE_LIMIT_RETENTION_SECONDS = 86_400


@celery_app.task(name="dinebook.cleanup.purge_expired_verification_codes", soft_time_limit=120, time_limit=150)
def purge_expired_verification_codes() -> int:
    """Delete verification/reset codes that expired more than a day ago (rows in use are skipped)."""
    cutoff = datetime.now(timezone.utc) - VERIFICATION_CODE_GRACE
    removed = 0
    with single_run("purge-expired-verification-codes", ttl_seconds=200) as acquired:
        if not acquired:
            return 0
        for _ in range(MAX_BATCHES):
            with task_session() as db:
                emails = (
                    select(EmailVerificationCode.email)
                    .where(EmailVerificationCode.expires_at < cutoff)
                    .limit(BATCH)
                    .with_for_update(skip_locked=True)
                    .scalar_subquery()
                )
                result = db.execute(delete(EmailVerificationCode).where(EmailVerificationCode.email.in_(emails)))
                count = cast(CursorResult, result).rowcount
            removed += count or 0
            if not count or count < BATCH:
                break
    logger.info("event=cleanup job=verification_codes removed=%s", removed)
    return removed


@celery_app.task(name="dinebook.cleanup.purge_stale_rate_limit_buckets", soft_time_limit=120, time_limit=150)
def purge_stale_rate_limit_buckets() -> int:
    """Delete rate-limit windows that ended more than a day ago."""
    cutoff = int(time.time()) - RATE_LIMIT_RETENTION_SECONDS
    removed = 0
    with single_run("purge-stale-rate-limit-buckets", ttl_seconds=200) as acquired:
        if not acquired:
            return 0
        for _ in range(MAX_BATCHES):
            with task_session() as db:
                keys = (
                    select(RateLimitBucket.bucket_key, RateLimitBucket.window_start)
                    .where(RateLimitBucket.window_start < cutoff)
                    .limit(BATCH)
                    .with_for_update(skip_locked=True)
                    .subquery()
                )
                result = db.execute(
                    delete(RateLimitBucket).where(
                        RateLimitBucket.bucket_key == keys.c.bucket_key,
                        RateLimitBucket.window_start == keys.c.window_start,
                    )
                )
                count = cast(CursorResult, result).rowcount
            removed += count or 0
            if not count or count < BATCH:
                break
    logger.info("event=cleanup job=rate_limit_buckets removed=%s", removed)
    return removed


@celery_app.task(name="dinebook.cleanup.purge_expired_ai_conversations", soft_time_limit=300, time_limit=330)
def purge_expired_ai_conversations() -> int:
    """Apply the AI support retention period (``AI_SUPPORT_RETENTION_DAYS``)."""
    removed = 0
    with single_run("purge-expired-ai-conversations", ttl_seconds=400) as acquired:
        if not acquired:
            return 0
        for _ in range(MAX_BATCHES):
            count = purge_expired(engine, execute=True)
            removed += count
            if count < 500:
                break
    logger.info("event=cleanup job=ai_conversations removed=%s", removed)
    return removed
