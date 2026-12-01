"""Reservation lifecycle: availability, create, multi-table, cancel, status transitions."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.models.reservation import Reservation, ReservationStatus
from app.models.user import UserRole
from app.models.wallet import WalletAccount
from tests.factories import (
    auth_headers,
    booking_payload,
    fund_wallet,
    future_day,
    make_floor,
    make_restaurant,
    make_table,
    make_user,
)


@pytest.fixture
def venue(db):
    make_user(db, UserRole.ADMIN)  # commission settlement needs an active platform admin
    manager = make_user(db, UserRole.MANAGER)
    restaurant = make_restaurant(db, manager)
    floor = make_floor(db, restaurant)
    tables = [make_table(db, floor, f"T{i}", capacity=4, row=0, col=i) for i in range(1, 4)]
    customer = make_user(db, UserRole.CUSTOMER)
    fund_wallet(db, customer, Decimal("5000.00"))
    return {"manager": manager, "restaurant": restaurant, "floor": floor, "tables": tables, "customer": customer}


def book(client, venue, table=None, customer=None, **kwargs):
    payload = booking_payload(venue["restaurant"], table or venue["tables"][0], **kwargs)
    return client.post("/api/customer/reservations", json=payload, headers=auth_headers(customer or venue["customer"]))


def wallet_balance(db, user) -> Decimal:
    db.expire_all()
    return Decimal(db.query(WalletAccount.balance).filter(WalletAccount.user_id == user.id).scalar())


def test_availability_lists_tables_and_marks_booked_ones(client, venue):
    params = {
        "restaurant_id": str(venue["restaurant"].id),
        "reservation_date": future_day().isoformat(),
        "start_time": "19:00",
        "number_of_guests": 2,
    }
    before = client.get("/api/customer/reservations/availability", params=params).json()
    assert before["available"] is True
    assert {t["status"] for t in before["tables"]} == {"available"}
    assert book(client, venue).status_code == 201
    after = client.get("/api/customer/reservations/availability", params=params).json()
    statuses = {t["table_number"]: t["status"] for t in after["tables"]}
    assert statuses["T1"] == "reserved" and statuses["T2"] == "available"


def test_wallet_booking_is_confirmed_and_debits_fee(client, db, venue):
    response = book(client, venue)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == ReservationStatus.CONFIRMED
    assert body["payment_status"] == "PAID"
    assert body["fee_amount"] == 250.0
    assert [t["table_number"] for t in body["tables"]] == ["T1"]
    assert wallet_balance(db, venue["customer"]) == Decimal("4750.00")


def test_overlapping_booking_of_same_table_is_rejected(client, venue):
    other = make_user_with_wallet(client, venue)
    assert book(client, venue, start="19:00").status_code == 201
    response = book(client, venue, customer=other, start="20:00")  # 19:00-20:30 overlaps 20:00
    assert response.status_code == 409
    assert response.json()["detail"] == "A selected table is no longer available. Choose again."


def test_back_to_back_bookings_do_not_conflict(client, venue):
    other = make_user_with_wallet(client, venue)
    assert book(client, venue, start="19:00").status_code == 201
    assert book(client, venue, customer=other, start="20:30").status_code == 201


def test_multi_table_booking_seats_large_party(client, venue):
    payload = booking_payload(venue["restaurant"], venue["tables"][0], guests=7)
    payload["table_ids"] = [str(venue["tables"][0].id), str(venue["tables"][1].id)]
    response = client.post("/api/customer/reservations", json=payload, headers=auth_headers(venue["customer"]))
    assert response.status_code == 201, response.text
    assert sorted(t["table_number"] for t in response.json()["tables"]) == ["T1", "T2"]
    assert response.json()["fee_amount"] == 500.0


def test_party_larger_than_selected_tables_is_422(client, venue):
    response = book(client, venue, guests=6)
    assert response.status_code == 422
    assert "more seats needed" in response.json()["detail"]


def test_price_change_is_detected(client, venue):
    response = book(client, venue, expected_fee_amount="199.00")
    assert response.status_code == 409


def test_same_day_and_out_of_hours_bookings_are_refused(client, venue):
    today = datetime.now(timezone(timedelta(hours=5, minutes=30))).date()
    assert book(client, venue, day=today).status_code == 422
    assert book(client, venue, start="08:00").status_code == 409


def test_insufficient_wallet_balance_is_409(client, db, venue):
    fund_wallet(db, venue["customer"], Decimal("10.00"))
    assert book(client, venue).status_code == 409


def test_customer_cancel_refunds_within_window_and_frees_table(client, db, venue):
    reservation_id = book(client, venue).json()["id"]
    response = client.post(
        f"/api/customer/reservations/{reservation_id}/cancel", headers=auth_headers(venue["customer"])
    )
    assert response.status_code == 200
    assert response.json()["wallet_refund"] == 250.0
    assert wallet_balance(db, venue["customer"]) == Decimal("5000.00")
    assert (
        client.post(
            f"/api/customer/reservations/{reservation_id}/cancel", headers=auth_headers(venue["customer"])
        ).status_code
        == 409
    )
    other = make_user_with_wallet(client, venue)
    assert book(client, venue, customer=other).status_code == 201


def test_customers_cannot_read_or_cancel_each_others_reservations(client, venue):
    reservation_id = book(client, venue).json()["id"]
    intruder = make_user_with_wallet(client, venue)
    assert client.get(f"/api/customer/reservations/{reservation_id}", headers=auth_headers(intruder)).status_code == 404
    assert (
        client.post(f"/api/customer/reservations/{reservation_id}/cancel", headers=auth_headers(intruder)).status_code
        == 404
    )


def test_manager_status_transitions(client, venue):
    reservation_id = book(client, venue).json()["id"]
    headers = auth_headers(venue["manager"])
    path = f"/api/manager/reservations/{reservation_id}/status"
    assert client.patch(path, json={"status": "COMPLETED"}, headers=headers).status_code == 409
    seated = client.patch(path, json={"status": "SEATED"}, headers=headers)
    assert seated.status_code == 200 and seated.json()["status"] == "SEATED"
    completed = client.patch(path, json={"status": "COMPLETED"}, headers=headers)
    assert completed.status_code == 200 and completed.json()["status"] == "COMPLETED"
    assert client.patch(path, json={"status": "SEATED"}, headers=headers).status_code == 409


def test_manager_cannot_touch_another_restaurants_reservation(client, db, venue):
    reservation_id = book(client, venue).json()["id"]
    other_manager = make_user(db, UserRole.MANAGER)
    make_restaurant(db, other_manager)
    headers = auth_headers(other_manager)
    assert client.get(f"/api/manager/reservations/{reservation_id}", headers=headers).status_code == 404
    assert (
        client.patch(
            f"/api/manager/reservations/{reservation_id}/status", json={"status": "SEATED"}, headers=headers
        ).status_code
        == 404
    )
    assert client.post(f"/api/manager/reservations/{reservation_id}/cancel", headers=headers).status_code == 404


def test_manager_cancel_gives_full_refund(client, db, venue):
    reservation_id = book(client, venue).json()["id"]
    response = client.post(
        f"/api/manager/reservations/{reservation_id}/cancel",
        json={"reason": "Kitchen closed"},
        headers=auth_headers(venue["manager"]),
    )
    assert response.status_code == 200
    assert response.json()["wallet_refund"] == 250.0


def test_no_show_starts_booking_cooldown(client, venue):
    reservation_id = book(client, venue).json()["id"]
    response = client.patch(
        f"/api/manager/reservations/{reservation_id}/status",
        json={"status": "NO_SHOW"},
        headers=auth_headers(venue["manager"]),
    )
    assert response.status_code == 200
    eligibility = client.get(
        "/api/customer/reservations/booking-eligibility", headers=auth_headers(venue["customer"])
    ).json()
    assert eligibility["can_reserve"] is False
    assert book(client, venue, table=venue["tables"][1]).status_code == 409


def test_reservation_lists_are_scoped_and_paginated(client, venue):
    for start in ("12:00", "15:00", "19:00"):
        assert book(client, venue, start=start).status_code == 201
    page = client.get(
        "/api/customer/reservations", params={"page": 1, "page_size": 2}, headers=auth_headers(venue["customer"])
    ).json()
    assert page["total"] == 3 and len(page["items"]) == 2
    legacy = client.get("/api/customer/reservations", headers=auth_headers(venue["customer"])).json()
    assert isinstance(legacy, list) and len(legacy) == 3
    manager_list = client.get("/api/manager/reservations", headers=auth_headers(venue["manager"])).json()
    assert len(manager_list) == 3
    assert {"customer_name", "tables", "food_orders", "restaurant_name"} <= set(manager_list[0])


def make_user_with_wallet(client, venue):
    from app.db.database import SessionLocal

    with SessionLocal() as session:
        user = make_user(session, UserRole.CUSTOMER)
        fund_wallet(session, user, Decimal("5000.00"))
        session.expunge(user)
    return user


def test_reservation_rows_record_local_times(db, client, venue):
    reservation_id = book(client, venue, start="20:30", duration_minutes=120).json()["id"]
    row = db.get(Reservation, reservation_id)
    assert row.start_time.strftime("%H:%M") == "20:30"
    assert row.end_time.strftime("%H:%M") == "22:30"
