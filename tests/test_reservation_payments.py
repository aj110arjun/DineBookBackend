"""Razorpay booking holds: checkout, signature verification, expiry and late payments."""

from __future__ import annotations

import hashlib
import hmac
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.models.reservation import Reservation, ReservationStatus
from app.models.user import UserRole
from app.models.wallet import WalletAccount
from app.services.reservation_expiry import expire_pending_reservations
from tests.factories import (
    auth_headers,
    booking_payload,
    fund_wallet,
    make_floor,
    make_restaurant,
    make_table,
    make_user,
)

KEY_SECRET = "test-key-secret"


def checkout_signature(order_id: str, payment_id: str) -> str:
    return hmac.new(KEY_SECRET.encode(), f"{order_id}|{payment_id}".encode(), hashlib.sha256).hexdigest()


@pytest.fixture
def venue(db):
    make_user(db, UserRole.ADMIN)
    manager = make_user(db, UserRole.MANAGER)
    restaurant = make_restaurant(db, manager)
    table = make_table(db, make_floor(db, restaurant), "T1")
    customer = make_user(db, UserRole.CUSTOMER)
    rival = make_user(db, UserRole.CUSTOMER)
    fund_wallet(db, rival, Decimal("1000.00"))
    return {"manager": manager, "restaurant": restaurant, "table": table, "customer": customer, "rival": rival}


def start_online_booking(client, venue):
    response = client.post(
        "/api/customer/reservations",
        json=booking_payload(venue["restaurant"], venue["table"], method="RAZORPAY"),
        headers=auth_headers(venue["customer"]),
    )
    assert response.status_code == 201, response.text
    return response.json()


def lapse_hold(db, reservation_id):
    row = db.get(Reservation, reservation_id)
    row.hold_expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    db.commit()


def verify(client, venue, body, payment_id, signature=None):
    order_id = body["payment_checkout"]["order_id"]
    return client.post(
        f"/api/customer/reservations/{body['id']}/payment/verify",
        json={
            "razorpay_order_id": order_id,
            "razorpay_payment_id": payment_id,
            "razorpay_signature": signature or checkout_signature(order_id, payment_id),
        },
        headers=auth_headers(venue["customer"]),
    )


def test_online_booking_creates_hold_and_checkout(client, venue, fake_razorpay):
    body = start_online_booking(client, venue)
    assert body["status"] == ReservationStatus.PENDING_PAYMENT
    checkout = body["payment_checkout"]
    assert checkout["amount"] == 25000 and checkout["currency"] == "INR"
    assert checkout["key_id"] == "rzp_test_dinebook"
    assert body["razorpay_order_id"] == checkout["order_id"]


def test_provider_failure_releases_the_hold(client, db, venue, fake_razorpay):
    fake_razorpay.fail_next = True
    response = client.post(
        "/api/customer/reservations",
        json=booking_payload(venue["restaurant"], venue["table"], method="RAZORPAY"),
        headers=auth_headers(venue["customer"]),
    )
    assert response.status_code == 502
    row = db.query(Reservation).one()
    assert row.status == ReservationStatus.EXPIRED
    rival = client.post(
        "/api/customer/reservations",
        json=booking_payload(venue["restaurant"], venue["table"]),
        headers=auth_headers(venue["rival"]),
    )
    assert rival.status_code == 201


def test_bad_signature_is_rejected_and_nothing_changes(client, db, venue, fake_razorpay):
    body = start_online_booking(client, venue)
    payment = fake_razorpay.capture(body["payment_checkout"]["order_id"])
    response = verify(client, venue, body, payment["id"], signature="0" * 64)
    assert response.status_code == 400
    assert db.get(Reservation, body["id"]).status == ReservationStatus.PENDING_PAYMENT


def test_uncaptured_or_wrong_amount_payment_is_not_accepted(client, db, venue, fake_razorpay):
    body = start_online_booking(client, venue)
    payment = fake_razorpay.capture(body["payment_checkout"]["order_id"], amount=100)
    assert verify(client, venue, body, payment["id"]).status_code == 409
    assert db.get(Reservation, body["id"]).status == ReservationStatus.PENDING_PAYMENT


def test_verified_payment_confirms_and_is_idempotent(client, db, venue, fake_razorpay):
    body = start_online_booking(client, venue)
    payment = fake_razorpay.capture(body["payment_checkout"]["order_id"])
    first = verify(client, venue, body, payment["id"])
    assert first.status_code == 200, first.text
    assert first.json()["status"] == ReservationStatus.CONFIRMED and first.json()["payment_status"] == "PAID"
    again = verify(client, venue, body, payment["id"])
    assert again.status_code == 200 and again.json()["status"] == ReservationStatus.CONFIRMED


def test_customer_cannot_verify_someone_elses_booking(client, venue, fake_razorpay):
    body = start_online_booking(client, venue)
    payment = fake_razorpay.capture(body["payment_checkout"]["order_id"])
    order_id = body["payment_checkout"]["order_id"]
    response = client.post(
        f"/api/customer/reservations/{body['id']}/payment/verify",
        json={
            "razorpay_order_id": order_id,
            "razorpay_payment_id": payment["id"],
            "razorpay_signature": checkout_signature(order_id, payment["id"]),
        },
        headers=auth_headers(venue["rival"]),
    )
    assert response.status_code == 404


def test_pending_hold_blocks_the_table_until_it_lapses(client, db, venue, fake_razorpay):
    body = start_online_booking(client, venue)
    rival_payload = booking_payload(venue["restaurant"], venue["table"])
    assert (
        client.post("/api/customer/reservations", json=rival_payload, headers=auth_headers(venue["rival"])).status_code
        == 409
    )
    lapse_hold(db, body["id"])
    assert (
        client.post("/api/customer/reservations", json=rival_payload, headers=auth_headers(venue["rival"])).status_code
        == 201
    )


def test_expiry_job_marks_lapsed_holds_expired(client, db, venue, fake_razorpay):
    body = start_online_booking(client, venue)
    assert expire_pending_reservations() == 0
    lapse_hold(db, body["id"])
    assert expire_pending_reservations() == 1
    db.expire_all()
    row = db.get(Reservation, body["id"])
    assert row.status == ReservationStatus.EXPIRED and row.status_reason == "Payment hold expired."
    assert expire_pending_reservations() == 0


def test_late_payment_is_confirmed_when_table_is_still_free(client, db, venue, fake_razorpay):
    body = start_online_booking(client, venue)
    lapse_hold(db, body["id"])
    expire_pending_reservations()
    payment = fake_razorpay.capture(body["payment_checkout"]["order_id"])
    response = verify(client, venue, body, payment["id"])
    assert response.status_code == 200, response.text
    assert response.json()["status"] == ReservationStatus.CONFIRMED


def test_late_payment_after_rebooking_is_refunded_not_double_booked(client, db, venue, fake_razorpay):
    """Regression for BE-C2: a payment after the hold lapsed must not confirm a taken table."""
    body = start_online_booking(client, venue)
    lapse_hold(db, body["id"])
    rival = client.post(
        "/api/customer/reservations",
        json=booking_payload(venue["restaurant"], venue["table"]),
        headers=auth_headers(venue["rival"]),
    )
    assert rival.status_code == 201
    payment = fake_razorpay.capture(body["payment_checkout"]["order_id"])
    response = verify(client, venue, body, payment["id"])
    assert response.status_code == 409
    assert "refunded to your DineBook wallet" in response.json()["detail"]
    db.expire_all()
    late = db.get(Reservation, body["id"])
    assert late.status == ReservationStatus.CANCELLED and late.payment_status == "REFUNDED"
    balance = db.query(WalletAccount.balance).filter(WalletAccount.user_id == venue["customer"].id).scalar()
    assert Decimal(balance) == Decimal("250.00")
    confirmed = db.query(Reservation).filter(Reservation.status == ReservationStatus.CONFIRMED).all()
    assert [row.user_id for row in confirmed] == [venue["rival"].id]


def test_manager_cannot_desk_confirm_an_expired_hold_whose_table_was_rebooked(client, db, venue, fake_razorpay):
    body = start_online_booking(client, venue)
    lapse_hold(db, body["id"])
    assert (
        client.post(
            "/api/customer/reservations",
            json=booking_payload(venue["restaurant"], venue["table"]),
            headers=auth_headers(venue["rival"]),
        ).status_code
        == 201
    )
    response = client.post(
        f"/api/manager/reservations/{body['id']}/confirm-payment", headers=auth_headers(venue["manager"])
    )
    assert response.status_code == 409


def test_manager_desk_confirmation_within_hold(client, venue, fake_razorpay, monkeypatch):
    monkeypatch.setattr("app.routers.restaurants.reservations.send_reservation_confirmation", lambda db, rid: False)
    body = start_online_booking(client, venue)
    response = client.post(
        f"/api/manager/reservations/{body['id']}/confirm-payment", headers=auth_headers(venue["manager"])
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == ReservationStatus.CONFIRMED
    assert response.json()["payment_method"] == "PAY_AT_DESK"
