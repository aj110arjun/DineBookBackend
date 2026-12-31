"""Shared pytest configuration.

Database tests run only against ``TEST_DATABASE_URL``: a local, throwaway
PostgreSQL database whose name contains ``test``. The URL is checked before the
application is imported, and ``DATABASE_URL`` is always overridden so the suite
can never reach a developer or production database (environment variables take
precedence over ``.env``). Without ``TEST_DATABASE_URL`` the database tests are
skipped and the rest of the suite still runs.

Example (throwaway cluster on port 55432)::

    TEST_DATABASE_URL=postgresql+psycopg://dinebook_test@127.0.0.1:55432/dinebook_test pytest
"""

from __future__ import annotations

import os
from urllib.parse import urlsplit

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "").strip()
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def _assert_safe_test_url(url: str) -> None:
    parts = urlsplit(url)
    database = parts.path.lstrip("/")
    if parts.hostname not in _LOCAL_HOSTS or "test" not in database.lower():
        raise RuntimeError(
            "TEST_DATABASE_URL must point to a local database whose name contains 'test'; "
            f"refusing host={parts.hostname!r} database={database!r}."
        )


if TEST_DATABASE_URL:
    _assert_safe_test_url(TEST_DATABASE_URL)
    os.environ["DATABASE_URL"] = TEST_DATABASE_URL
else:
    # Unreachable placeholder: any accidental DB access fails fast instead of
    # touching a database configured in the shell or in .env.
    os.environ["DATABASE_URL"] = "postgresql+psycopg://nobody@127.0.0.1:1/dinebook_test_unconfigured"

os.environ.setdefault("FRONTEND_URL", "http://localhost:5173")
os.environ["APP_ENV"] = "test"
os.environ["RATE_LIMIT_ENABLED"] = "false"
os.environ["RESERVATION_EXPIRY_INTERVAL_SECONDS"] = "0"
os.environ["TABLE_QUEUE_INTERVAL_SECONDS"] = "0"
os.environ["AUTH_COOKIE_SECURE"] = "false"
# Never talk to real providers from tests.
for _name in ("SMTP_HOST", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "AWS_SECRET_ACCESS_KEY", "CLOUDINARY_API_SECRET"):
    os.environ.pop(_name, None)
os.environ["RAZORPAY_KEY_ID"] = "rzp_test_dinebook"
os.environ["RAZORPAY_KEY_SECRET"] = "test-key-secret"
os.environ["RAZORPAY_WEBHOOK_SECRET"] = "test-webhook-secret"
os.environ["OLLAMA_BASE_URL"] = "http://127.0.0.1:9"

import pytest  # noqa: E402
from sqlalchemy import text  # noqa: E402


@pytest.fixture(scope="session")
def migrated_engine():
    """Migrate the isolated test database to head once per test session."""
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL is not set; database tests are skipped.")
    from alembic import command
    from alembic.config import Config

    from app.db.database import engine

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    config = Config(os.path.join(root, "alembic.ini"))
    config.set_main_option("script_location", os.path.join(root, "alembic"))
    command.upgrade(config, "head")
    return engine


@pytest.fixture
def db_engine(migrated_engine):
    """Empty every application table before the test (isolated test DB only)."""
    from app.db.database import Base

    tables = ", ".join(f'"{table.name}"' for table in Base.metadata.sorted_tables)
    with migrated_engine.begin() as connection:
        connection.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
    return migrated_engine


@pytest.fixture
def db(db_engine):
    from app.db.database import SessionLocal

    session = SessionLocal()
    try:
        yield session
    finally:
        session.rollback()
        session.close()


@pytest.fixture
def client(db_engine):
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client
    app.dependency_overrides.clear()


class FakeRazorpay:
    """In-memory stand-in for the Razorpay REST API (orders + payments)."""

    def __init__(self) -> None:
        import itertools

        self._ids = itertools.count(1)
        self.orders: dict[str, dict] = {}
        self.payments: dict[str, dict] = {}
        self.calls: list[tuple[str, str]] = []
        self.fail_next = False

    def __call__(self, method: str, path: str, body: dict | None = None, **_: object) -> dict:
        from fastapi import HTTPException

        self.calls.append((method, path))
        if self.fail_next:
            self.fail_next = False
            raise HTTPException(status_code=502, detail="The payment provider could not complete this request.")
        if method == "POST" and path == "orders":
            order = {"id": f"order_test{next(self._ids):08d}", "amount": body["amount"], "currency": body["currency"]}
            self.orders[order["id"]] = order
            return order
        if method == "GET" and path.startswith("payments/"):
            return self.payments[path.split("/", 1)[1]]
        raise AssertionError(f"Unexpected Razorpay call {method} {path}")

    def capture(self, order_id: str, *, amount: int | None = None) -> dict:
        payment = {
            "id": f"pay_test{next(self._ids):08d}",
            "order_id": order_id,
            "currency": "INR",
            "amount": self.orders[order_id]["amount"] if amount is None else amount,
            "status": "captured",
        }
        self.payments[payment["id"]] = payment
        return payment


@pytest.fixture
def fake_razorpay(monkeypatch):
    import importlib

    fake = FakeRazorpay()
    monkeypatch.setattr("app.services.razorpay.api_request", fake)
    for module_name in ("app.routers.restaurants.reservations", "app.routers.commerce.wallet"):
        module = importlib.import_module(module_name)
        monkeypatch.setattr(module, "razorpay_request", fake)
    return fake
