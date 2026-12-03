"""CORS for the cross-origin frontend (Vercel) calling the API (EC2).

Production incident: the booking POST sends ``Idempotency-Key``. That header
was missing from ``allow_headers``, so the browser's preflight got
``400 Disallowed CORS headers`` and checkout never reached the API.

The preflight-only tests need no database. The end-to-end tests (credentialed
request, unauthenticated POST, booking after preflight, duplicate submits) need
``TEST_DATABASE_URL``; see ``docs/engineering/TESTING.md``.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient

from app.core.config import Settings, settings
from app.main import app, cors_options
from app.models.reservation import Reservation
from app.models.user import UserRole
from tests.factories import (
    auth_headers,
    booking_payload,
    fund_wallet,
    make_floor,
    make_restaurant,
    make_table,
    make_user,
)

PRODUCTION_ORIGIN = "https://dinebook.arjun-aj.in"
TEST_ORIGIN = settings.frontend_url.rstrip("/")  # the origin the test app trusts (conftest)
BOOKING_PATH = "/api/customer/reservations"


def preflight(client: TestClient, origin: str, request_headers: str = "content-type,idempotency-key"):
    """The exact OPTIONS request a browser sends before the booking POST."""
    return client.options(
        BOOKING_PATH,
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": request_headers,
        },
    )


def allowed(response, header: str) -> set[str]:
    return {value.strip().lower() for value in response.headers.get(header, "").split(",") if value.strip()}


@pytest.fixture
def production_client():
    """The real app wrapped in CORS configured exactly as production would be."""
    production = Settings(
        app_env="production",
        database_url="postgresql://x@localhost/db",
        frontend_url=PRODUCTION_ORIGIN,
        frontend_public_url=None,
        jwt_secret_key="x" * 40,
        auth_cookie_secure=True,
    )
    return TestClient(CORSMiddleware(app, **cors_options(production)))


# ------------------------------------------------------------- configuration


def test_app_registers_cors_from_cors_options():
    """The options under test are the ones the running app uses."""
    registered = [m for m in app.user_middleware if m.cls is CORSMiddleware]
    assert len(registered) == 1
    assert registered[0].kwargs == cors_options(settings)


def test_cors_never_uses_wildcard_origins_with_credentials():
    options = cors_options(settings)
    assert options["allow_credentials"] is True
    assert "*" not in options["allow_origins"]
    assert "*" not in options["allow_headers"]


# ------------------------------------------- preflight from the production origin


def test_production_preflight_for_booking_succeeds(production_client):  # Test 1
    response = preflight(production_client, PRODUCTION_ORIGIN)
    assert response.status_code == 200, response.text
    assert response.headers["access-control-allow-origin"] == PRODUCTION_ORIGIN
    assert response.headers["access-control-allow-credentials"] == "true"


def test_preflight_allows_post(production_client):  # Test 2
    assert "post" in allowed(preflight(production_client, PRODUCTION_ORIGIN), "access-control-allow-methods")


def test_preflight_allows_idempotency_key(production_client):  # Test 3
    assert "idempotency-key" in allowed(preflight(production_client, PRODUCTION_ORIGIN), "access-control-allow-headers")


def test_preflight_still_allows_content_type(production_client):  # Test 4
    response = preflight(production_client, PRODUCTION_ORIGIN, "content-type")
    assert response.status_code == 200
    assert "content-type" in allowed(response, "access-control-allow-headers")


def test_preflight_still_allows_authorization(production_client):  # Test 5
    response = preflight(production_client, PRODUCTION_ORIGIN, "authorization")
    assert response.status_code == 200
    assert "authorization" in allowed(response, "access-control-allow-headers")


def test_preflight_still_allows_last_event_id(production_client):
    response = preflight(production_client, PRODUCTION_ORIGIN, "last-event-id")
    assert response.status_code == 200


def test_unapproved_origin_gets_no_cors_access(production_client):  # Test 8
    response = preflight(production_client, "https://evil.example")
    assert response.status_code == 400
    assert "access-control-allow-origin" not in response.headers


def test_unlisted_header_is_still_refused(production_client):
    """Only the headers the frontend needs are allowed, not any header."""
    response = preflight(production_client, PRODUCTION_ORIGIN, "content-type,x-made-up-header")
    assert response.status_code == 400


# ---------------------------------------------- end to end through the real app


@pytest.fixture
def booking_venue(db):
    make_user(db, UserRole.ADMIN)
    manager = make_user(db, UserRole.MANAGER)
    restaurant = make_restaurant(db, manager)
    table = make_table(db, make_floor(db, restaurant), "T1", capacity=4, row=0, col=0)
    customer = make_user(db, UserRole.CUSTOMER)
    fund_wallet(db, customer, Decimal("5000.00"))
    return {"restaurant": restaurant, "table": table, "customer": customer}


def browser_post(client: TestClient, venue: dict, key: str, *, signed_in: bool = True):
    """The booking POST as the browser sends it after a successful preflight."""
    headers = {"Origin": TEST_ORIGIN, "Idempotency-Key": key}
    if signed_in:
        headers.update(auth_headers(venue["customer"]))
    return client.post(
        BOOKING_PATH,
        json=booking_payload(venue["restaurant"], venue["table"], method="RAZORPAY"),
        headers=headers,
    )


def test_preflight_through_the_real_app_succeeds(client):
    response = preflight(client, TEST_ORIGIN)
    assert response.status_code == 200, response.text
    assert response.headers["access-control-allow-origin"] == TEST_ORIGIN


def test_credentialed_request_keeps_working(client, booking_venue):  # Test 6
    response = client.get(BOOKING_PATH, headers={"Origin": TEST_ORIGIN, **auth_headers(booking_venue["customer"])})
    assert response.status_code == 200, response.text
    assert response.headers["access-control-allow-origin"] == TEST_ORIGIN
    assert response.headers["access-control-allow-credentials"] == "true"


def test_unauthenticated_booking_post_is_still_rejected(client, db, booking_venue):  # Test 7
    assert preflight(client, TEST_ORIGIN).status_code == 200
    response = browser_post(client, booking_venue, f"booking-{uuid.uuid4()}", signed_in=False)
    assert response.status_code == 401
    assert db.query(Reservation).count() == 0


def test_booking_and_payment_checkout_after_preflight(client, booking_venue, fake_razorpay):  # Test 9
    assert preflight(client, TEST_ORIGIN).status_code == 200
    response = browser_post(client, booking_venue, f"booking-{uuid.uuid4()}")
    assert response.status_code == 201, response.text
    assert response.headers["access-control-allow-origin"] == TEST_ORIGIN
    checkout = response.json()["payment_checkout"]
    assert checkout["order_id"] in fake_razorpay.orders


def test_duplicate_submits_after_preflight_create_one_booking(client, db, booking_venue, fake_razorpay):  # Test 10
    key = f"booking-{uuid.uuid4()}"
    assert preflight(client, TEST_ORIGIN).status_code == 200
    first = browser_post(client, booking_venue, key)
    again = browser_post(client, booking_venue, key)
    assert first.status_code == 201 and again.status_code == 200, again.text
    assert again.headers["Idempotent-Replayed"] == "true"
    assert again.json()["id"] == first.json()["id"]
    assert db.query(Reservation).count() == 1
    assert len(fake_razorpay.orders) == 1
