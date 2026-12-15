"""Celery integration: configuration, registration, Beat schedule, retries, dispatch fallback and task behaviour.

No live Redis is needed: tasks run with Celery's eager mode or are called
directly, coordination keys use an in-memory fake, and broker failures are
simulated against a closed local port. Database tests use ``TEST_DATABASE_URL``
like the rest of the suite and are skipped without it.
"""

from __future__ import annotations

import smtplib
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.core.celery_app import build_beat_schedule, celery_app, configure
from app.core.config import Settings, settings
from app.tasks import base, dispatch
from app.tasks.email_tasks import send_email

EXPECTED_TASKS = {
    "dinebook.email.send",
    "dinebook.email.reservation_confirmation",
    "dinebook.email.reservation_reminder",
    "dinebook.email.sweep_unsent_reservation_confirmations",
    "dinebook.reservations.expire_holds",
    "dinebook.reservations.process_table_queue",
    "dinebook.reservations.process_released_capacity",
    "dinebook.notifications.send_reservation_reminders",
    "dinebook.cleanup.purge_expired_verification_codes",
    "dinebook.cleanup.purge_stale_rate_limit_buckets",
    "dinebook.cleanup.purge_expired_ai_conversations",
    "dinebook.payments.reconcile_expired_razorpay_holds",
}

MESSAGE = {
    "to": "guest@example.com",
    "subject": "Your DineBook confirmation code",
    "title": "Confirm your email",
    "intro": "Enter this code.",
    "detail": "It expires in 2 minutes.",
    "plain_text": "Your code is 123456.",
    "error_detail": "We couldn't send the confirmation email. Please try again.",
    "highlight_label": "Your confirmation code",
    "highlight_value": "123456",
}


# --------------------------------------------------------------------------- fakes / fixtures


class FakeLock:
    def __init__(self, store: dict, name: str) -> None:
        self.store, self.name = store, name

    def acquire(self, blocking: bool = False) -> bool:
        if self.name in self.store:
            return False
        self.store[self.name] = "1"
        return True

    def release(self) -> None:
        self.store.pop(self.name, None)


class FakeRedis:
    """Just enough of redis-py for locks and claims."""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    def lock(self, name: str, timeout: int | None = None, blocking: bool = False) -> FakeLock:
        return FakeLock(self.store, name)

    def set(self, key: str, value: str, nx: bool = False, ex: int | None = None) -> bool | None:
        if nx and key in self.store:
            return None
        self.store[key] = value
        return True

    def delete(self, key: str) -> None:
        self.store.pop(key, None)


@pytest.fixture
def fake_redis(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(base, "redis_client", lambda: fake)
    return fake


@pytest.fixture
def eager():
    previous = (celery_app.conf.task_always_eager, celery_app.conf.task_eager_propagates)
    celery_app.conf.task_always_eager = True
    # Retries raise ``Retry`` from the first attempt in eager mode; keep it as a result state.
    celery_app.conf.task_eager_propagates = False
    yield celery_app
    celery_app.conf.task_always_eager, celery_app.conf.task_eager_propagates = previous


@pytest.fixture
def smtp_configured(monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", "smtp.test.invalid")
    monkeypatch.setattr(settings, "smtp_from_email", "noreply@example.com")


@pytest.fixture
def celery_on(monkeypatch):
    monkeypatch.setattr(settings, "celery_enabled", True)
    dispatch.reset_broker_state()
    yield
    dispatch.reset_broker_state()


class Outbox:
    """Records ``send_branded_email`` calls; ``failures`` are raised first, in order."""

    def __init__(self, failures: list[BaseException] | None = None) -> None:
        self.sent: list[dict] = []
        self.attempts = 0
        self.failures = list(failures or [])

    def __call__(self, **message) -> None:
        self.attempts += 1
        if self.failures:
            raise self.failures.pop(0)
        self.sent.append(message)


def smtp_error(cause: BaseException) -> HTTPException:
    """The way ``send_branded_email`` reports SMTP failures."""
    try:
        raise HTTPException(status_code=503, detail="Email failed.") from cause
    except HTTPException as exc:
        return exc


def local_settings(**overrides) -> Settings:
    # The test environment switches the in-process loops off; use the shipped defaults here.
    base_values = {
        "database_url": "postgresql+psycopg://x@127.0.0.1:1/x_test",
        "frontend_url": "http://localhost:5173",
        "reservation_expiry_interval_seconds": 60,
        "table_queue_interval_seconds": 30,
        "celery_enabled": False,
        "celery_beat_enabled": False,
    }
    return Settings(_env_file=None, **{**base_values, **overrides})  # type: ignore[call-arg]


# --------------------------------------------------------------------------- initialization / registration


def test_celery_app_is_configured_from_settings():
    conf = celery_app.conf
    assert celery_app.main == "dinebook"
    assert conf.broker_url == settings.celery_broker_url
    assert conf.task_serializer == "json" and conf.accept_content == ["json"]
    assert conf.task_acks_late is True and conf.worker_prefetch_multiplier == 1
    assert conf.task_ignore_result is True
    assert conf.timezone == "Asia/Kolkata" and conf.enable_utc is True
    assert conf.task_soft_time_limit < conf.task_time_limit
    assert conf.broker_transport_options["visibility_timeout"] >= conf.task_time_limit
    assert {queue.name for queue in conf.task_queues} == {"default", "email"}
    assert conf.task_routes == {"dinebook.email.*": {"queue": "email"}}


def test_every_task_is_registered():
    celery_app.loader.import_default_modules()
    registered = {name for name in celery_app.tasks if name.startswith("dinebook.")}
    assert registered == EXPECTED_TASKS


def test_beat_schedule_registers_periodic_jobs():
    schedule = build_beat_schedule(local_settings())
    tasks = {entry["task"] for entry in schedule.values()}
    assert tasks <= EXPECTED_TASKS
    assert schedule["expire-reservation-holds"]["schedule"] == timedelta(seconds=60)
    assert schedule["process-table-queue"]["schedule"] == timedelta(seconds=30)
    assert "send-reservation-reminders" in schedule
    assert "sweep-unsent-reservation-confirmations" in schedule
    assert "reconcile-expired-razorpay-holds" not in schedule  # opt-in
    # Periodic interval jobs expire instead of piling up while workers are down.
    assert schedule["expire-reservation-holds"]["options"]["expires"] == 60


def test_beat_schedule_follows_feature_switches():
    schedule = build_beat_schedule(
        local_settings(
            reservation_expiry_interval_seconds=0,
            table_queue_interval_seconds=0,
            reservation_reminder_lead_minutes=0,
            payment_reconciliation_enabled=True,
        )
    )
    assert "expire-reservation-holds" not in schedule
    assert "process-table-queue" not in schedule
    assert "send-reservation-reminders" not in schedule
    assert "reconcile-expired-razorpay-holds" in schedule


def test_settings_reject_unsafe_celery_configuration():
    with pytest.raises(ValidationError, match="CELERY_BEAT_ENABLED requires"):
        local_settings(celery_beat_enabled=True)
    with pytest.raises(ValidationError, match="redis:// or rediss://"):
        local_settings(celery_broker_url="amqp://guest@localhost//")
    with pytest.raises(ValidationError, match="requires TLS"):
        local_settings(
            app_env="production",
            jwt_secret_key="x" * 40,
            auth_cookie_secure=True,
            celery_enabled=True,
            celery_broker_url="redis://10.0.0.5:6379/1",
        )
    ok = local_settings(celery_enabled=True, celery_beat_enabled=True)
    assert ok.celery_beat_enabled


# --------------------------------------------------------------------------- e-mail task: success, retry, failure


def test_send_email_task_delivers(eager, smtp_configured, monkeypatch):
    outbox = Outbox()
    monkeypatch.setattr("app.tasks.email_tasks.send_branded_email", outbox)
    assert send_email.apply(kwargs=MESSAGE).get() == "sent"
    assert outbox.sent == [MESSAGE | {"action_label": None, "action_url": None, "summary_rows": None}]


def test_send_email_retries_transient_smtp_failures(eager, smtp_configured, monkeypatch):
    outbox = Outbox([smtp_error(ConnectionRefusedError()), smtp_error(smtplib.SMTPServerDisconnected())])
    monkeypatch.setattr("app.tasks.email_tasks.send_branded_email", outbox)
    monkeypatch.setattr("app.tasks.email_tasks.backoff_seconds", lambda retries: 0)
    send_email.apply(kwargs=MESSAGE)  # eager mode runs each retry immediately
    assert outbox.attempts == 3 and len(outbox.sent) == 1


def test_send_email_stops_after_max_retries(eager, smtp_configured, monkeypatch):
    outbox = Outbox([smtp_error(TimeoutError()) for _ in range(10)])
    monkeypatch.setattr("app.tasks.email_tasks.send_branded_email", outbox)
    monkeypatch.setattr("app.tasks.email_tasks.backoff_seconds", lambda retries: 0)
    monkeypatch.setattr(send_email, "max_retries", 2)
    send_email.apply(kwargs=MESSAGE)
    assert outbox.attempts == 3 and outbox.sent == []  # 1 try + 2 retries, then it gives up


@pytest.mark.parametrize(
    "cause",
    [
        smtplib.SMTPRecipientsRefused({"guest@example.com": (550, b"No such user")}),
        smtplib.SMTPAuthenticationError(535, b"Bad credentials"),
        smtplib.SMTPDataError(554, b"Rejected"),
    ],
)
def test_send_email_does_not_retry_permanent_failures(eager, smtp_configured, monkeypatch, cause):
    outbox = Outbox([smtp_error(cause)])
    monkeypatch.setattr("app.tasks.email_tasks.send_branded_email", outbox)
    assert send_email.apply(kwargs=MESSAGE).get() == "failed"
    assert outbox.attempts == 1


def test_send_email_rejects_untrusted_arguments(eager, smtp_configured, monkeypatch):
    outbox = Outbox()
    monkeypatch.setattr("app.tasks.email_tasks.send_branded_email", outbox)
    assert send_email.apply(kwargs=MESSAGE | {"to": "not-an-address"}).get() == "rejected"
    assert send_email.apply(kwargs=MESSAGE | {"attachments": [["x", "y", "z", "w"]]}).get() == "rejected"
    assert outbox.attempts == 0


def test_send_email_without_smtp_configuration_is_not_retried(eager, monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", None)
    outbox = Outbox()
    monkeypatch.setattr("app.tasks.email_tasks.send_branded_email", outbox)
    assert send_email.apply(kwargs=MESSAGE).get() == "not_configured"
    assert outbox.attempts == 0


def test_retry_classification_and_backoff():
    assert base.smtp_failure_is_retryable(smtp_error(ConnectionResetError()))
    assert base.smtp_failure_is_retryable(smtp_error(smtplib.SMTPResponseException(421, b"Try later")))
    assert not base.smtp_failure_is_retryable(smtp_error(smtplib.SMTPResponseException(550, b"Rejected")))
    assert not base.smtp_failure_is_retryable(HTTPException(503, "Email delivery is not configured."))
    delays = [base.backoff_seconds(n) for n in range(8)]
    assert 30 <= delays[0] <= 36 and all(delay <= 15 * 60 * 1.2 + 1 for delay in delays)
    assert base.mask_email("jane.doe@example.com") == "j***@example.com"


# --------------------------------------------------------------------------- FastAPI-side dispatch


def test_dispatch_runs_inline_when_celery_is_disabled(monkeypatch):
    monkeypatch.setattr(settings, "celery_enabled", False)
    outbox = Outbox()
    monkeypatch.setattr("app.core.email.send_branded_email", outbox)
    dispatch.dispatch_email(expires_seconds=120, **MESSAGE)
    assert outbox.sent == [MESSAGE]


def test_dispatch_enqueues_without_exposing_codes(celery_on, monkeypatch):
    published: list[dict] = []
    monkeypatch.setattr(send_email, "apply_async", lambda **kwargs: published.append(kwargs))
    outbox = Outbox()
    monkeypatch.setattr("app.core.email.send_branded_email", outbox)
    dispatch.dispatch_email(expires_seconds=120, **MESSAGE)
    assert outbox.attempts == 0 and len(published) == 1
    options = published[0]
    assert options["expires"] == 120
    assert options["kwargs"]["highlight_value"] == "123456"
    assert "123456" not in options["kwargsrepr"] and "guest@" not in options["kwargsrepr"]
    assert "g***@example.com" in options["kwargsrepr"]


def test_dispatch_falls_back_inline_when_broker_is_unreachable(celery_on, monkeypatch):
    """A real publish to a closed port: the request still sends its e-mail, quickly, and later calls skip the broker."""
    from celery import Celery

    offline = Celery("dinebook-offline")
    configure(
        offline, local_settings(celery_broker_url="redis://127.0.0.1:1/0", celery_broker_connect_timeout_seconds=1)
    )

    @offline.task(name="dinebook.email.send")
    def offline_send(**_):  # pragma: no cover - never executed
        return None

    monkeypatch.setattr("app.tasks.email_tasks.send_email", offline_send)
    outbox = Outbox()
    monkeypatch.setattr("app.core.email.send_branded_email", outbox)

    started = time.monotonic()
    dispatch.dispatch_email(**MESSAGE)
    assert outbox.sent and time.monotonic() - started < 15
    started = time.monotonic()
    dispatch.dispatch_email(**MESSAGE)  # broker marked down: straight to inline
    assert len(outbox.sent) == 2 and time.monotonic() - started < 0.5


def test_inline_fallback_keeps_the_503_contract(celery_on, monkeypatch):
    def broken_publish(**_):
        raise OSError("connection refused")

    monkeypatch.setattr(send_email, "apply_async", broken_publish)
    with pytest.raises(HTTPException) as caught:
        dispatch.dispatch_email(**MESSAGE)  # SMTP is unconfigured in tests
    assert caught.value.status_code == 503


def test_dispatch_reservation_jobs_enqueue_when_enabled(celery_on, monkeypatch):
    from app.tasks.email_tasks import send_reservation_confirmation
    from app.tasks.reservation_tasks import process_released_capacity

    calls: list[tuple] = []
    monkeypatch.setattr(send_reservation_confirmation, "apply_async", lambda **kw: calls.append(("confirm", kw)))
    monkeypatch.setattr(process_released_capacity, "apply_async", lambda **kw: calls.append(("capacity", kw)))
    reservation_id = uuid.uuid4()
    dispatch.dispatch_reservation_confirmation(reservation_id)
    dispatch.dispatch_released_capacity()
    assert calls[0] == ("confirm", {"args": (str(reservation_id),), "kwargs": None})
    assert calls[1][0] == "capacity"


def test_periodic_job_skips_while_previous_run_holds_the_lock(fake_redis, monkeypatch):
    from app.tasks.reservation_tasks import expire_reservation_holds

    ran: list[int] = []
    monkeypatch.setattr(
        "app.tasks.reservation_tasks.expire_pending_reservations", lambda batch_size: ran.append(1) or 0
    )
    with base.single_run("expire-reservation-holds", 60) as acquired:
        assert acquired
        assert expire_reservation_holds.run() == 0
        assert ran == []
    assert expire_reservation_holds.run() == 0 and ran == [1]


# --------------------------------------------------------------------------- database-backed tasks


@pytest.fixture
def venue(db):
    from app.models.user import UserRole
    from tests.factories import fund_wallet, make_floor, make_restaurant, make_table, make_user

    admin = make_user(db, UserRole.ADMIN)
    manager = make_user(db, UserRole.MANAGER)
    restaurant = make_restaurant(db, manager)
    table = make_table(db, make_floor(db, restaurant), "T1")
    customer = make_user(db, UserRole.CUSTOMER)
    fund_wallet(db, customer, Decimal("1000.00"))
    return {"admin": admin, "restaurant": restaurant, "table": table, "customer": customer}


def book(client, venue, method="WALLET"):
    from tests.factories import auth_headers, booking_payload

    response = client.post(
        "/api/customer/reservations",
        json=booking_payload(venue["restaurant"], venue["table"], method=method),
        headers=auth_headers(venue["customer"]),
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_task_session_commits_rolls_back_and_closes(db_engine):
    from app.db.database import engine
    from app.models.user import EmailVerificationCode

    checked_out = engine.pool.checkedout()
    with base.task_session() as session:
        session.add(
            EmailVerificationCode(email="kept@example.com", code_hash="h", expires_at=datetime.now(timezone.utc))
        )
    with pytest.raises(RuntimeError):
        with base.task_session() as session:
            session.add(
                EmailVerificationCode(email="lost@example.com", code_hash="h", expires_at=datetime.now(timezone.utc))
            )
            session.flush()
            raise RuntimeError("task failed")
    assert engine.pool.checkedout() == checked_out
    with base.task_session() as session:
        emails = {row.email for row in session.query(EmailVerificationCode).all()}
    assert emails == {"kept@example.com"}


def test_expire_holds_task_expires_lapsed_razorpay_hold(client, db, venue, fake_razorpay, fake_redis):
    from app.models.reservation import Reservation, ReservationStatus
    from app.tasks.reservation_tasks import expire_reservation_holds

    body = book(client, venue, method="RAZORPAY")
    assert expire_reservation_holds.run() == 0
    row = db.get(Reservation, uuid.UUID(body["id"]))
    row.hold_expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    db.commit()
    assert expire_reservation_holds.run() == 1
    db.expire_all()
    assert db.get(Reservation, row.id).status == ReservationStatus.EXPIRED
    assert expire_reservation_holds.run() == 0  # idempotent


def test_confirmation_task_sends_once(client, db, venue, eager, smtp_configured, monkeypatch):
    from app.models.reservation import Reservation
    from app.tasks.email_tasks import send_reservation_confirmation

    body = book(client, venue)  # the API's own background send fails quietly (SMTP unset during the request)
    outbox = Outbox()
    monkeypatch.setattr("app.services.reservation_email.send_branded_email", outbox)
    assert send_reservation_confirmation.apply(args=(body["id"],)).get() == "sent"
    assert send_reservation_confirmation.apply(args=(body["id"],)).get() == "skipped"  # duplicate task
    assert len(outbox.sent) == 1
    assert outbox.sent[0]["to"] == venue["customer"].email and len(outbox.sent[0]["attachments"]) == 2
    db.expire_all()
    assert db.get(Reservation, uuid.UUID(body["id"])).confirmation_email_sent_at is not None


def test_confirmation_task_retries_transient_failure(client, venue, eager, smtp_configured, monkeypatch):
    from app.tasks.email_tasks import send_reservation_confirmation

    body = book(client, venue)
    outbox = Outbox([smtp_error(ConnectionResetError())])
    monkeypatch.setattr("app.services.reservation_email.send_branded_email", outbox)
    monkeypatch.setattr("app.tasks.email_tasks.backoff_seconds", lambda retries: 0)
    send_reservation_confirmation.apply(args=(body["id"],))  # eager: the retry runs immediately
    assert outbox.attempts == 2 and len(outbox.sent) == 1


def test_confirmation_task_rejects_bad_ids(eager, db_engine):
    from app.tasks.email_tasks import send_reservation_confirmation

    assert send_reservation_confirmation.apply(args=("'; drop table reservations;--",)).get() == "rejected"
    assert send_reservation_confirmation.apply(args=(str(uuid.uuid4()),)).get() == "skipped"


def test_confirmation_sweep_recovers_lost_events(client, db, venue, fake_redis, monkeypatch):
    from app.models.reservation import Reservation
    from app.tasks.email_tasks import send_reservation_confirmation, sweep_unsent_reservation_confirmations

    old = book(client, venue)
    venue["table"] = _second_table(db, venue)
    fresh = book(client, venue)
    row = db.get(Reservation, uuid.UUID(old["id"]))
    row.paid_at = datetime.now(timezone.utc) - timedelta(minutes=30)
    db.commit()
    enqueued: list[tuple] = []
    monkeypatch.setattr(send_reservation_confirmation, "apply_async", lambda args: enqueued.append(args))
    assert sweep_unsent_reservation_confirmations.run() == 1
    assert enqueued == [(old["id"],)]  # the just-paid booking is still owned by its immediate task
    assert fresh["id"] not in {args[0] for args in enqueued}


def _second_table(db, venue):
    from app.models.dining import RestaurantFloor
    from tests.factories import make_table

    floor = db.query(RestaurantFloor).filter_by(restaurant_id=venue["restaurant"].id).first()
    return make_table(db, floor, "T2")


def test_reminders_are_created_once_and_respect_the_window(client, db, venue, fake_redis, monkeypatch):
    from app.models.notifications import Notification
    from app.services import reservation_reminders
    from app.tasks import notification_tasks
    from app.tasks.email_tasks import send_reservation_reminder

    from app.models.reservation import Reservation

    body = book(client, venue)
    start = reservation_reminders.reservation_start(db.get(Reservation, uuid.UUID(body["id"])))
    assert reservation_reminders.due_reminder_ids(db, now=start - timedelta(hours=3)) == []
    assert reservation_reminders.due_reminder_ids(db, now=start - timedelta(hours=1)) == [uuid.UUID(body["id"])]
    assert reservation_reminders.due_reminder_ids(db, now=start + timedelta(minutes=1)) == []

    monkeypatch.setattr(
        notification_tasks,
        "due_reminder_ids",
        lambda session: reservation_reminders.due_reminder_ids(session, now=start - timedelta(hours=1)),
    )
    enqueued: list[tuple] = []
    monkeypatch.setattr(send_reservation_reminder, "apply_async", lambda args: enqueued.append(args))
    assert notification_tasks.send_reservation_reminders.run() == 1
    assert notification_tasks.send_reservation_reminders.run() == 0  # claimed: no duplicate reminder
    assert enqueued == [(body["id"],)]
    db.expire_all()
    reminders = db.query(Notification).filter_by(dedupe_key=reservation_reminders.reminder_dedupe_key(body["id"])).all()
    assert len(reminders) == 1 and reminders[0].recipient_id == venue["customer"].id


def test_reminder_email_task(client, db, venue, eager, smtp_configured, monkeypatch):
    from app.tasks.email_tasks import send_reservation_reminder

    body = book(client, venue)
    outbox = Outbox()
    monkeypatch.setattr("app.services.reservation_reminders.send_branded_email", outbox)
    assert send_reservation_reminder.apply(args=(body["id"],)).get() == "sent"
    message = outbox.sent[0]
    assert message["to"] == venue["customer"].email
    assert message["highlight_value"]  # booking reference
    assert venue["restaurant"].name in message["subject"]


def test_cleanup_removes_only_expired_temporary_rows(db, fake_redis):
    from app.models.rate_limit import RateLimitBucket
    from app.models.user import EmailVerificationCode
    from app.tasks.cleanup_tasks import purge_expired_verification_codes, purge_stale_rate_limit_buckets

    now = datetime.now(timezone.utc)
    db.add_all(
        [
            EmailVerificationCode(email="old@example.com", code_hash="h", expires_at=now - timedelta(days=2)),
            EmailVerificationCode(email="recent@example.com", code_hash="h", expires_at=now - timedelta(hours=1)),
            EmailVerificationCode(email="live@example.com", code_hash="h", expires_at=now + timedelta(minutes=2)),
            RateLimitBucket(bucket_key="a" * 64, window_start=int(now.timestamp()) - 3 * 86_400, request_count=3),
            RateLimitBucket(bucket_key="b" * 64, window_start=int(now.timestamp()) - 60, request_count=3),
        ]
    )
    db.commit()
    assert purge_expired_verification_codes.run() == 1
    assert purge_stale_rate_limit_buckets.run() == 1
    db.expire_all()
    assert {row.email for row in db.query(EmailVerificationCode).all()} == {"recent@example.com", "live@example.com"}
    assert [row.bucket_key for row in db.query(RateLimitBucket).all()] == ["b" * 64]


def test_payment_reconciliation_reports_but_never_applies(client, db, venue, fake_razorpay, fake_redis, monkeypatch):
    from app.models.notifications import Notification
    from app.models.payment_values import PaymentStatus
    from app.models.reservation import Reservation
    from app.tasks.payment_tasks import reconcile_expired_razorpay_holds

    body = book(client, venue, method="RAZORPAY")
    order_id = body["payment_checkout"]["order_id"]
    payment = fake_razorpay.capture(order_id)

    def provider(method, path, body=None, **kwargs):
        if path == f"orders/{order_id}/payments":
            return {"items": [payment]}
        return fake_razorpay(method, path, body, **kwargs)

    monkeypatch.setattr("app.services.razorpay.api_request", provider)
    row = db.get(Reservation, uuid.UUID(body["id"]))
    row.hold_expires_at = datetime.now(timezone.utc) - timedelta(minutes=30)
    db.commit()

    assert reconcile_expired_razorpay_holds.run() == {"checked": 1, "mismatches": 1}
    assert reconcile_expired_razorpay_holds.run() == {"checked": 0, "mismatches": 0}  # checked once
    db.expire_all()
    row = db.get(Reservation, row.id)
    assert row.payment_status != PaymentStatus.PAID and row.razorpay_payment_id is None
    alerts = db.query(Notification).filter_by(recipient_id=venue["admin"].id).all()
    assert [alert.notification_type for alert in alerts] == ["system.incident"]
