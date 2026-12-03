"""Booking engine guarantees: DB overlap guard, holds, countdown data, idempotency, buffer, concurrency.

Needs the isolated PostgreSQL test database (``TEST_DATABASE_URL``); see
``docs/engineering/TESTING.md``.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from datetime import time as clock
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.db.database import SessionLocal
from app.main import app
from app.models.reservation import BLOCKING_RESERVATION_STATUSES, Reservation, ReservationStatus, ReservationTable
from app.models.user import UserRole
from app.services.reservation_booking import lock_tables, release_lapsed_holds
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

CUSTOMERS = 10


@pytest.fixture
def venue(db):
    make_user(db, UserRole.ADMIN)
    manager = make_user(db, UserRole.MANAGER)
    restaurant = make_restaurant(db, manager)
    floor = make_floor(db, restaurant)
    shared = make_table(db, floor, "T1", capacity=4, row=0, col=0)
    own_tables = [make_table(db, floor, f"S{i}", capacity=2, row=2, col=i) for i in range(CUSTOMERS)]
    customers = []
    for _ in range(CUSTOMERS):
        customer = make_user(db, UserRole.CUSTOMER)
        fund_wallet(db, customer, Decimal("5000.00"))
        customers.append(customer)
    return {
        "manager": manager,
        "restaurant": restaurant,
        "floor": floor,
        "table": shared,
        "own_tables": own_tables,
        "customers": customers,
    }


def book(client, venue, customer=None, table=None, headers=None, **extra):
    return client.post(
        "/api/customer/reservations",
        json=booking_payload(venue["restaurant"], table or venue["table"], **extra),
        headers={**auth_headers(customer or venue["customers"][0]), **(headers or {})},
    )


def blocking_rows(table_id) -> list[tuple]:
    with SessionLocal() as session:
        return (
            session.query(Reservation.id, Reservation.status)
            .join(ReservationTable)
            .filter(ReservationTable.table_id == table_id, Reservation.status.in_(BLOCKING_RESERVATION_STATUSES))
            .all()
        )


def flag_rows(reservation_id) -> list[bool]:
    with SessionLocal() as session:
        return [
            row.blocks_table
            for row in session.query(ReservationTable).filter(ReservationTable.reservation_id == reservation_id)
        ]


def insert_raw_booking(conn, venue, table, *, start, end, status="CONFIRMED", day=None, hold=None):
    """Write a booking with plain SQL, bypassing the application's row-lock protocol."""
    reservation_id = conn.execute(
        text(
            "INSERT INTO reservations (id, user_id, restaurant_id, reservation_date, start_time, end_time,"
            " number_of_guests, status, fee_amount, payment_status, fulfillment_type, payment_method,"
            " preorder_total, preorder_discount, preorder_tax_percent, preorder_tax_amount, hold_expires_at,"
            " created_at, updated_at)"
            " VALUES (gen_random_uuid(), :user, :restaurant, :day, :start, :end, 2, :status, 250, :paid,"
            " 'TABLE_ONLY', 'WALLET', 0, 0, 0, 0, :hold, now(), now()) RETURNING id"
        ),
        {
            "user": venue["customers"][0].id,
            "restaurant": venue["restaurant"].id,
            "day": day or future_day(),
            "start": start,
            "end": end,
            "status": status,
            "paid": "PENDING" if status == "PENDING_PAYMENT" else "PAID",
            "hold": hold,
        },
    ).scalar_one()
    conn.execute(
        text("INSERT INTO reservation_tables (id, reservation_id, table_id) VALUES (gen_random_uuid(), :r, :t)"),
        {"r": reservation_id, "t": table.id},
    )
    return reservation_id


# --------------------------------------------------------------------- database guard


def test_exclusion_constraint_rejects_overlap_that_bypasses_locks(venue, db_engine):
    with db_engine.begin() as conn:
        insert_raw_booking(conn, venue, venue["table"], start=clock(19, 0), end=clock(20, 30))
    with pytest.raises(IntegrityError, match="ex_reservation_tables_no_overlap"):
        with db_engine.begin() as conn:
            insert_raw_booking(conn, venue, venue["table"], start=clock(20, 0), end=clock(21, 0))
    assert len(blocking_rows(venue["table"].id)) == 1


def test_exclusion_constraint_allows_back_to_back_other_tables_and_non_blocking(venue, db_engine):
    with db_engine.begin() as conn:
        insert_raw_booking(conn, venue, venue["table"], start=clock(19, 0), end=clock(20, 30))
        insert_raw_booking(conn, venue, venue["table"], start=clock(20, 30), end=clock(22, 0))  # half-open
        insert_raw_booking(conn, venue, venue["own_tables"][0], start=clock(19, 0), end=clock(20, 30))
        insert_raw_booking(conn, venue, venue["table"], start=clock(19, 0), end=clock(20, 30), status="CANCELLED")
        insert_raw_booking(conn, venue, venue["table"], start=clock(19, 0), end=clock(20, 30), status="EXPIRED")
    assert len(blocking_rows(venue["table"].id)) == 2


def test_overnight_bookings_are_compared_across_midnight(venue, db_engine):
    with db_engine.begin() as conn:
        insert_raw_booking(conn, venue, venue["table"], start=clock(23, 0), end=clock(0, 30))
    with pytest.raises(IntegrityError):
        with db_engine.begin() as conn:
            insert_raw_booking(
                conn, venue, venue["table"], start=clock(0, 0), end=clock(1, 0), day=future_day() + timedelta(days=1)
            )


def test_status_trigger_keeps_blocking_flag_in_sync(venue, db_engine):
    with db_engine.begin() as conn:
        first = insert_raw_booking(conn, venue, venue["table"], start=clock(19, 0), end=clock(20, 30))
        second = insert_raw_booking(
            conn, venue, venue["table"], start=clock(19, 0), end=clock(20, 30), status="CANCELLED"
        )
    assert flag_rows(first) == [True] and flag_rows(second) == [False]
    # Reviving the cancelled overlap would double-book: the trigger re-flags it and the constraint refuses.
    with pytest.raises(IntegrityError, match="ex_reservation_tables_no_overlap"):
        with db_engine.begin() as conn:
            conn.execute(text("UPDATE reservations SET status = 'CONFIRMED' WHERE id = :id"), {"id": second})
    with db_engine.begin() as conn:
        conn.execute(text("UPDATE reservations SET status = 'NO_SHOW' WHERE id = :id"), {"id": first})
        conn.execute(text("UPDATE reservations SET status = 'CONFIRMED' WHERE id = :id"), {"id": second})
    assert flag_rows(first) == [False] and flag_rows(second) == [True]


def test_status_check_constraint_rejects_unknown_status(venue, db_engine):
    with pytest.raises(IntegrityError, match="ck_reservations_status"):
        with db_engine.begin() as conn:
            insert_raw_booking(conn, venue, venue["table"], start=clock(12, 0), end=clock(13, 0), status="HELD")


# --------------------------------------------------------------------- holds and expiry


def test_lapsed_hold_frees_table_even_before_cleanup(client, venue, fake_razorpay, db_engine):
    day = future_day()
    with db_engine.begin() as conn:
        held = insert_raw_booking(
            conn,
            venue,
            venue["table"],
            start=clock(19, 0),
            end=clock(20, 30),
            status="PENDING_PAYMENT",
            day=day,
            hold=datetime.now(timezone.utc) + timedelta(seconds=1),
        )
    assert flag_rows(held) == [True]
    time.sleep(1.3)  # the hold lapses; no worker runs and nothing touches the row
    response = book(client, venue, customer=venue["customers"][1], day=day, start="19:30")
    assert response.status_code == 201, response.text
    assert flag_rows(held) == [False]  # released under the table lock, row still PENDING_PAYMENT
    with SessionLocal() as session:
        assert session.get(Reservation, held).status == ReservationStatus.PENDING_PAYMENT


def test_release_lapsed_holds_touches_only_lapsed_holds_of_locked_tables(venue, db, db_engine):
    with db_engine.begin() as conn:
        lapsed = insert_raw_booking(
            conn,
            venue,
            venue["table"],
            start=clock(12, 0),
            end=clock(13, 0),
            status="PENDING_PAYMENT",
            hold=datetime.now(timezone.utc) + timedelta(milliseconds=300),
        )
        active = insert_raw_booking(
            conn,
            venue,
            venue["table"],
            start=clock(15, 0),
            end=clock(16, 0),
            status="PENDING_PAYMENT",
            hold=datetime.now(timezone.utc) + timedelta(minutes=10),
        )
        other_table = insert_raw_booking(
            conn,
            venue,
            venue["own_tables"][0],
            start=clock(12, 0),
            end=clock(13, 0),
            status="PENDING_PAYMENT",
            hold=datetime.now(timezone.utc) + timedelta(milliseconds=300),
        )
    time.sleep(0.5)
    lock_tables(db, venue["restaurant"].id, [venue["table"].id])
    assert release_lapsed_holds(db, [venue["table"].id]) == 1
    db.commit()
    assert flag_rows(lapsed) == [False]
    assert flag_rows(active) == [True]
    assert flag_rows(other_table) == [True]  # not locked by this caller, left alone


def test_hold_status_is_server_timed_and_owner_only(client, venue, fake_razorpay):
    created = book(client, venue, method="RAZORPAY")
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["hold_active"] is True
    assert body["payment_checkout"]["hold_expires_at"] == body["hold_expires_at"]
    expires = datetime.fromisoformat(body["hold_expires_at"])
    server_now = datetime.fromisoformat(body["server_now"])
    assert (
        timedelta(minutes=settings.reservation_hold_minutes - 1)
        < expires - server_now
        <= timedelta(minutes=settings.reservation_hold_minutes)
    )

    hold = client.get(f"/api/customer/reservations/{body['id']}/hold", headers=auth_headers(venue["customers"][0]))
    assert hold.status_code == 200
    data = hold.json()
    assert data["hold_active"] is True and 0 < data["hold_seconds_remaining"] <= settings.reservation_hold_minutes * 60
    assert data["hold_expires_at"] == body["hold_expires_at"]  # refresh never resets the countdown

    stranger = client.get(f"/api/customer/reservations/{body['id']}/hold", headers=auth_headers(venue["customers"][1]))
    assert stranger.status_code == 404
    assert (
        client.post(
            f"/api/customer/reservations/{body['id']}/cancel", headers=auth_headers(venue["customers"][1])
        ).status_code
        == 404
    )  # nobody else can release this hold


def test_resume_checkout_reuses_order_while_hold_is_active(client, venue, fake_razorpay, db):
    body = book(client, venue, method="RAZORPAY").json()
    owner = auth_headers(venue["customers"][0])
    resumed = client.post(f"/api/customer/reservations/{body['id']}/payment/checkout", headers=owner)
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["order_id"] == body["payment_checkout"]["order_id"]
    assert resumed.json()["amount"] == body["payment_checkout"]["amount"]
    assert [call for call in fake_razorpay.calls if call[0] == "POST"] == [("POST", "orders")]  # no second order

    other = client.post(
        f"/api/customer/reservations/{body['id']}/payment/checkout", headers=auth_headers(venue["customers"][1])
    )
    assert other.status_code == 404

    row = db.get(Reservation, uuid.UUID(body["id"]))
    row.hold_expires_at = datetime.now(timezone.utc) + timedelta(seconds=5)  # inside the safety margin
    db.commit()
    late = client.post(f"/api/customer/reservations/{body['id']}/payment/checkout", headers=owner)
    assert late.status_code == 409
    assert "hold has expired" in late.json()["detail"]


def test_released_hold_frees_table_and_cannot_be_paid(client, venue, fake_razorpay):
    body = book(client, venue, method="RAZORPAY").json()
    owner = auth_headers(venue["customers"][0])
    assert client.post(f"/api/customer/reservations/{body['id']}/cancel", headers=owner).status_code == 200
    assert flag_rows(body["id"]) == [False]
    assert client.post(f"/api/customer/reservations/{body['id']}/payment/checkout", headers=owner).status_code == 409
    rebook = book(client, venue, customer=venue["customers"][1])
    assert rebook.status_code == 201, rebook.text


# --------------------------------------------------------------------- turnover buffer


def test_turnover_buffer_blocks_back_to_back_slots(client, venue, monkeypatch):
    monkeypatch.setattr(settings, "reservation_turnover_buffer_minutes", 15)
    day = future_day()
    assert book(client, venue, day=day, start="19:00").status_code == 201  # ends 20:30
    clash = book(client, venue, customer=venue["customers"][1], day=day, start="20:30")
    assert clash.status_code == 409
    early = book(client, venue, customer=venue["customers"][1], day=day, start="17:30")  # ends 19:00, needs 18:45
    assert early.status_code == 409
    later = book(client, venue, customer=venue["customers"][2], day=day, start="21:00")
    assert later.status_code == 201, later.text


def test_without_buffer_back_to_back_is_allowed(client, venue):
    day = future_day()
    assert book(client, venue, day=day, start="19:00").status_code == 201
    assert book(client, venue, customer=venue["customers"][1], day=day, start="20:30").status_code == 201


# --------------------------------------------------------------------- idempotency


def test_same_idempotency_key_returns_the_original_booking(client, venue, fake_razorpay):
    key = {"Idempotency-Key": f"booking-{uuid.uuid4()}"}
    first = book(client, venue, method="RAZORPAY", headers=key)
    again = book(client, venue, method="RAZORPAY", headers=key)
    assert first.status_code == 201 and again.status_code == 200, again.text
    assert again.headers["Idempotent-Replayed"] == "true"
    assert again.json()["id"] == first.json()["id"]
    assert again.json()["payment_checkout"]["order_id"] == first.json()["payment_checkout"]["order_id"]
    assert len(blocking_rows(venue["table"].id)) == 1


def test_idempotency_key_cannot_be_reused_for_another_booking(client, venue):
    key = {"Idempotency-Key": f"booking-{uuid.uuid4()}"}
    assert book(client, venue, headers=key).status_code == 201
    other = book(client, venue, start="13:00", headers=key)
    assert other.status_code == 422


def test_malformed_idempotency_key_is_rejected(client, venue):
    assert book(client, venue, headers={"Idempotency-Key": "short"}).status_code == 422


def test_concurrent_duplicate_submits_create_one_booking(venue):
    key = f"booking-{uuid.uuid4()}"
    barrier = threading.Barrier(5)

    def attempt(_: int) -> tuple[int, str]:
        client = TestClient(app, raise_server_exceptions=False)
        barrier.wait()
        response = book(client, venue, headers={"Idempotency-Key": key})
        return response.status_code, response.json().get("id", "")

    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(attempt, range(5)))
    assert Counter(code for code, _ in results) == Counter({201: 1, 200: 4}), results
    assert len({reservation_id for _, reservation_id in results}) == 1
    assert len(blocking_rows(venue["table"].id)) == 1


# --------------------------------------------------------------------- concurrency


def _race(venue, payload_for, method="WALLET") -> Counter:
    barrier = threading.Barrier(CUSTOMERS)

    def attempt(index: int) -> int:
        client = TestClient(app, raise_server_exceptions=False)
        payload = payload_for(index)
        payload["payment_method"] = method
        headers = auth_headers(venue["customers"][index])
        barrier.wait()
        return client.post("/api/customer/reservations", json=payload, headers=headers).status_code

    with ThreadPoolExecutor(max_workers=CUSTOMERS) as pool:
        return Counter(pool.map(attempt, range(CUSTOMERS)))


@pytest.mark.parametrize("method", ["WALLET", "RAZORPAY"])
def test_ten_customers_racing_for_one_table_one_wins(venue, fake_razorpay, method):
    day = future_day()
    # Pairwise overlapping 90-minute slots (19:00–20:30, 19:30–21:00, 20:00–21:30).
    starts = ["19:00", "19:30", "20:00", "19:00", "19:30", "20:00", "19:00", "19:30", "20:00", "19:00"]
    statuses = _race(
        venue, lambda i: booking_payload(venue["restaurant"], venue["table"], day=day, start=starts[i]), method
    )
    assert statuses == Counter({201: 1, 409: CUSTOMERS - 1}), statuses
    assert len(blocking_rows(venue["table"].id)) == 1
    with SessionLocal() as session:
        assert session.query(Reservation).count() == 1  # losers left no rows behind


def test_multi_table_race_never_leaves_partial_holds(venue):
    """Each customer wants the shared table plus a table of their own; only one gets anything."""
    day = future_day()

    def payload(index: int) -> dict:
        body = booking_payload(venue["restaurant"], venue["table"], day=day, start="19:00", guests=6)
        body["table_ids"] = [str(venue["table"].id), str(venue["own_tables"][index].id)]
        return body

    statuses = _race(venue, payload)
    assert statuses == Counter({201: 1, 409: CUSTOMERS - 1}), statuses
    held_own_tables = [table for table in venue["own_tables"] if blocking_rows(table.id)]
    assert len(held_own_tables) == 1  # only the winner's second table; no loser holds part of a request


def test_bookings_of_different_tables_do_not_contend(venue):
    day = future_day()
    started = time.monotonic()
    statuses = _race(
        venue, lambda i: booking_payload(venue["restaurant"], venue["own_tables"][i], day=day, start="19:00")
    )
    assert statuses == Counter({201: CUSTOMERS}), statuses
    assert all(len(blocking_rows(table.id)) == 1 for table in venue["own_tables"])
    assert time.monotonic() - started < 30


def test_wallet_never_double_charged_in_a_race(venue):
    day = future_day()
    _race(venue, lambda i: booking_payload(venue["restaurant"], venue["table"], day=day, start="19:00"))
    with SessionLocal() as session:
        from app.models.wallet import WalletAccount

        customer_ids = [customer.id for customer in venue["customers"]]
        balances = sorted(
            Decimal(row.balance) for row in session.query(WalletAccount).filter(WalletAccount.user_id.in_(customer_ids))
        )
    assert balances.count(Decimal("5000.00")) == CUSTOMERS - 1
    assert balances[0] == Decimal("4750.00")


def test_floor_plan_shows_held_then_available_after_lapse(client, venue, fake_razorpay, db):
    day = future_day()
    body = book(client, venue, method="RAZORPAY", day=day).json()

    def status_seen_by_rival() -> str:
        response = client.get(
            "/api/customer/reservations/availability",
            params={
                "restaurant_id": str(venue["restaurant"].id),
                "reservation_date": day.isoformat(),
                "start_time": "19:30",
                "number_of_guests": 2,
            },
            headers=auth_headers(venue["customers"][1]),
        )
        assert response.status_code == 200, response.text
        tables = {table["id"]: table for table in response.json()["tables"]}
        table = tables[str(venue["table"].id)]
        assert "customer" not in str(table).lower()  # nothing about who holds it
        return table["status"]

    assert status_seen_by_rival() == "held"
    row = db.get(Reservation, uuid.UUID(body["id"]))
    row.hold_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db.commit()
    assert status_seen_by_rival() == "available"  # expired hold is free before any cleanup runs

    assert book(client, venue, customer=venue["customers"][2], day=day).status_code == 201
    assert status_seen_by_rival() == "reserved"
