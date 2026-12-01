"""Razorpay webhook: signature, idempotency, reservation capture, late capture and wallet top-ups."""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.models.realtime import WebhookReceipt
from app.models.reservation import Reservation, ReservationStatus
from app.models.user import UserRole
from app.models.wallet import WalletAccount, WalletTopUp, WalletTransaction
from tests.factories import (
    auth_headers,
    booking_payload,
    fund_wallet,
    make_floor,
    make_restaurant,
    make_table,
    make_user,
)

WEBHOOK_SECRET = "test-webhook-secret"
PATH = "/api/webhooks/razorpay"


def send(client, payload: dict, *, event_id: str | None = None, secret: str = WEBHOOK_SECRET, signature=None):
    body = json.dumps(payload).encode()
    headers = {
        "Content-Type": "application/json",
        "X-Razorpay-Event-Id": event_id or f"evt_{uuid.uuid4().hex[:16]}",
        "X-Razorpay-Signature": signature or hmac.new(secret.encode(), body, hashlib.sha256).hexdigest(),
    }
    return client.post(PATH, content=body, headers=headers)


def captured(order_id: str, amount: int, payment_id: str | None = None) -> dict:
    return {
        "event": "payment.captured",
        "payload": {
            "payment": {
                "entity": {
                    "id": payment_id or f"pay_{uuid.uuid4().hex[:14]}",
                    "order_id": order_id,
                    "amount": amount,
                    "currency": "INR",
                    "status": "captured",
                }
            }
        },
    }


@pytest.fixture
def online_booking(client, db, fake_razorpay):
    make_user(db, UserRole.ADMIN)
    manager = make_user(db, UserRole.MANAGER)
    restaurant = make_restaurant(db, manager)
    table = make_table(db, make_floor(db, restaurant), "T1")
    customer = make_user(db, UserRole.CUSTOMER)
    body = client.post(
        "/api/customer/reservations",
        json=booking_payload(restaurant, table, method="RAZORPAY"),
        headers=auth_headers(customer),
    ).json()
    return {"body": body, "restaurant": restaurant, "table": table, "customer": customer}


def test_invalid_signature_is_rejected(client, online_booking):
    order_id = online_booking["body"]["razorpay_order_id"]
    assert send(client, captured(order_id, 25000), signature="ab" * 32).status_code == 401
    assert send(client, captured(order_id, 25000), secret="wrong-secret").status_code == 401


def test_previous_secret_is_accepted_during_rotation(client, online_booking, monkeypatch):
    from pydantic import SecretStr

    from app.core.config import settings

    monkeypatch.setattr(settings, "razorpay_webhook_previous_secret", SecretStr("old-secret"))
    order_id = online_booking["body"]["razorpay_order_id"]
    assert send(client, captured(order_id, 25000), secret="old-secret").status_code == 200


def test_missing_event_id_is_400(client):
    body = json.dumps({"event": "payment.captured"}).encode()
    signature = hmac.new(WEBHOOK_SECRET.encode(), body, hashlib.sha256).hexdigest()
    response = client.post(PATH, content=body, headers={"X-Razorpay-Signature": signature})
    assert response.status_code == 400


def test_capture_confirms_reservation_and_replays_are_idempotent(client, db, online_booking):
    order_id = online_booking["body"]["razorpay_order_id"]
    payload = captured(order_id, 25000)
    first = send(client, payload, event_id="evt_same")
    assert first.status_code == 200 and first.json() == {"status": "processed"}
    replay = send(client, payload, event_id="evt_same")
    assert replay.json() == {"status": "duplicate"}
    redelivered = send(client, payload, event_id="evt_other")  # same payment, new event id
    assert redelivered.status_code == 200
    db.expire_all()
    row = db.get(Reservation, online_booking["body"]["id"])
    assert row.status == ReservationStatus.CONFIRMED and row.payment_status == "PAID"
    outcomes = {r.event_id: r.outcome for r in db.query(WebhookReceipt)}
    assert outcomes == {"evt_same": "PROCESSED", "evt_other": "DUPLICATE_PAYMENT"}


def test_amount_mismatch_is_rejected_without_receipt(client, db, online_booking):
    order_id = online_booking["body"]["razorpay_order_id"]
    assert send(client, captured(order_id, 100), event_id="evt_bad").status_code == 400
    assert db.query(WebhookReceipt).count() == 0  # Razorpay will retry; nothing recorded
    assert db.get(Reservation, online_booking["body"]["id"]).status == ReservationStatus.PENDING_PAYMENT


def test_late_capture_after_rebooking_is_refunded(client, db, online_booking):
    reservation_id = online_booking["body"]["id"]
    row = db.get(Reservation, reservation_id)
    row.hold_expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    db.commit()
    rival = make_user(db, UserRole.CUSTOMER)
    fund_wallet(db, rival, Decimal("1000.00"))
    assert (
        client.post(
            "/api/customer/reservations",
            json=booking_payload(online_booking["restaurant"], online_booking["table"]),
            headers=auth_headers(rival),
        ).status_code
        == 201
    )
    response = send(client, captured(online_booking["body"]["razorpay_order_id"], 25000))
    assert response.json() == {"status": "processed"}
    db.expire_all()
    late = db.get(Reservation, reservation_id)
    assert late.status == ReservationStatus.CANCELLED and late.payment_status == "REFUNDED"
    balance = db.query(WalletAccount.balance).filter(WalletAccount.user_id == online_booking["customer"].id).scalar()
    assert Decimal(balance) == Decimal("250.00")


def test_unknown_order_is_acknowledged_and_ignored(client, db):
    response = send(client, captured("order_unknown123", 5000))
    assert response.json() == {"status": "ignored"}


def test_wallet_topup_is_credited_exactly_once(client, db, fake_razorpay):
    customer = make_user(db, UserRole.CUSTOMER)
    order = client.post("/api/customer/wallet/topups/order", json={"amount": "500.00"}, headers=auth_headers(customer))
    assert order.status_code == 200, order.text
    payload = captured(order.json()["order_id"], 50000, payment_id="pay_topup0001")
    assert send(client, payload, event_id="evt_t1").json() == {"status": "processed"}
    assert send(client, payload, event_id="evt_t2").json() == {"status": "processed"}
    db.expire_all()
    assert Decimal(db.query(WalletAccount.balance).filter(WalletAccount.user_id == customer.id).scalar()) == Decimal(
        "500.00"
    )
    assert db.query(WalletTransaction).filter(WalletTransaction.user_id == customer.id).count() == 1
    assert db.query(WalletTopUp).one().status == "PAID"


def test_payment_failed_marks_reservation_failed(client, db, online_booking):
    order_id = online_booking["body"]["razorpay_order_id"]
    payload = {
        "event": "payment.failed",
        "payload": {"payment": {"entity": {"id": "pay_failed0001", "order_id": order_id}}},
    }
    assert send(client, payload).json() == {"status": "processed"}
    db.expire_all()
    row = db.get(Reservation, online_booking["body"]["id"])
    assert row.status == ReservationStatus.CANCELLED and row.payment_status == "FAILED"
