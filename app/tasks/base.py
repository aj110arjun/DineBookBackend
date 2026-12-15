"""Shared helpers for Celery tasks: database sessions, Redis coordination and retry policy."""

from __future__ import annotations

import logging
import random
import smtplib
from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache

import redis
from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.database import session_scope

logger = logging.getLogger("app.tasks")

KEY_PREFIX = "dinebook:"
MAX_BACKOFF_SECONDS = 15 * 60


@contextmanager
def task_session() -> Iterator[Session]:
    """A fresh session owned by one task: commit on success, roll back on error, always close.

    Never pass a FastAPI request session into a task; pass ids and reload rows here.
    """
    with session_scope() as db:
        yield db


@lru_cache(maxsize=1)
def redis_client() -> redis.Redis:
    """Process-wide Redis client for coordination keys (locks and claims), with short timeouts."""
    return redis.Redis.from_url(
        settings.redis_url,
        socket_connect_timeout=settings.celery_broker_connect_timeout_seconds,
        socket_timeout=5,
        health_check_interval=30,
    )


@contextmanager
def single_run(name: str, ttl_seconds: int) -> Iterator[bool]:
    """Yield True when this run holds the lock ``name``; False when another run is still active.

    The lock expires after ``ttl_seconds`` so a killed worker cannot block the
    job forever. Keep ``ttl_seconds`` at or above the task's hard time limit.
    """
    lock = redis_client().lock(f"{KEY_PREFIX}lock:{name}", timeout=ttl_seconds, blocking=False)
    acquired = bool(lock.acquire(blocking=False))
    try:
        yield acquired
    finally:
        if acquired:
            try:
                lock.release()
            except redis.exceptions.LockError:
                # Expired and possibly taken by the next run; nothing to release.
                logger.warning("event=lock_expired_before_release lock=%s", name)


def claim_once(key: str, ttl_seconds: int) -> bool:
    """Atomically claim ``key`` for ``ttl_seconds``; False if it was already claimed (duplicate work)."""
    return bool(redis_client().set(f"{KEY_PREFIX}claim:{key}", "1", nx=True, ex=ttl_seconds))


def release_claim(key: str) -> None:
    """Drop a claim so the work can be attempted again (used when the claimed work failed before starting)."""
    redis_client().delete(f"{KEY_PREFIX}claim:{key}")


# --------------------------------------------------------------------------- retry policy

# SMTP failures that will not get better by retrying: bad credentials, refused
# sender/recipient, unsupported features.
_PERMANENT_SMTP_ERRORS = (
    smtplib.SMTPAuthenticationError,
    smtplib.SMTPRecipientsRefused,
    smtplib.SMTPSenderRefused,
    smtplib.SMTPNotSupportedError,
)


def smtp_failure_is_retryable(exc: BaseException) -> bool:
    """Classify an e-mail delivery failure: True for transient network/4xx errors, False for permanent ones.

    ``app.core.email.send_branded_email`` wraps SMTP errors in an
    ``HTTPException``; the original error is its ``__cause__``. Missing SMTP
    configuration (an ``HTTPException`` without a cause) is permanent.
    """
    cause: BaseException | None = exc.__cause__ if isinstance(exc, HTTPException) else exc
    if cause is None:
        return False
    if isinstance(cause, _PERMANENT_SMTP_ERRORS):
        return False
    if isinstance(cause, smtplib.SMTPResponseException):
        return 400 <= cause.smtp_code < 500
    return isinstance(cause, (OSError, smtplib.SMTPException))


def backoff_seconds(retries: int, *, base: int = 30) -> int:
    """Exponential backoff with jitter: 30s, 60s, 120s, ... capped at 15 minutes."""
    delay = min(MAX_BACKOFF_SECONDS, base * (2**retries))
    return delay + random.randint(0, max(1, delay // 5))  # noqa: S311 - jitter, not security  # nosec B311


def mask_email(address: str | None) -> str:
    """``jane.doe@example.com`` -> ``j***@example.com`` for logs and task monitors."""
    if not address or "@" not in address:
        return "***"
    local, _, domain = address.partition("@")
    return f"{local[:1]}***@{domain}"
