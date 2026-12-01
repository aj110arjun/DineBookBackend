"""Concurrent overlapping bookings of one table: at most one may succeed.

These tests need a real PostgreSQL (row locks); they run against the isolated
``TEST_DATABASE_URL`` database and use separate connections per request.
"""

from __future__ import annotations

import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import time as clock
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.db.database import SessionLocal
from app.main import app
from app.models.reservation import BLOCKING_RESERVATION_STATUSES, Reservation, ReservationTable
from app.models.user import UserRole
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

CONCURRENT_REQUESTS = 8


@pytest.fixture
def venue(db):
    make_user(db, UserRole.ADMIN)
    manager = make_user(db, UserRole.MANAGER)
    restaurant = make_restaurant(db, manager)
    floor = make_floor(db, restaurant)
    table = make_table(db, floor, "T1", capacity=4)
    customers = []
    for _ in range(CONCURRENT_REQUESTS):
        customer = make_user(db, UserRole.CUSTOMER)
        fund_wallet(db, customer, Decimal("1000.00"))
        customers.append(customer)
    return restaurant, table, customers


def _blocking_reservations(table_id) -> int:
    with SessionLocal() as session:
        return (
            session.query(Reservation)
            .join(ReservationTable)
            .filter(
                ReservationTable.table_id == table_id,
                Reservation.status.in_(BLOCKING_RESERVATION_STATUSES),
            )
            .count()
        )


@pytest.mark.parametrize("method", ["WALLET", "RAZORPAY"])
def test_simultaneous_overlapping_bookings_only_one_succeeds(venue, fake_razorpay, method):
    restaurant, table, customers = venue
    day = future_day()
    # Every request overlaps the others: same table, start times within 90 minutes.
    starts = ["19:00", "19:30", "20:00", "19:00", "19:30", "20:00", "19:00", "19:30"]
    barrier = threading.Barrier(CONCURRENT_REQUESTS)

    def attempt(index: int) -> int:
        client = TestClient(app, raise_server_exceptions=False)
        payload = booking_payload(restaurant, table, day=day, start=starts[index], method=method)
        headers = auth_headers(customers[index])
        barrier.wait()
        return client.post("/api/customer/reservations", json=payload, headers=headers).status_code

    with ThreadPoolExecutor(max_workers=CONCURRENT_REQUESTS) as pool:
        statuses = Counter(pool.map(attempt, range(CONCURRENT_REQUESTS)))

    assert statuses == Counter({201: 1, 409: CONCURRENT_REQUESTS - 1}), statuses
    assert _blocking_reservations(table.id) == 1


def test_booking_waits_for_table_lock_and_rechecks_availability(venue, db_engine):
    """Deterministic interleaving: B blocks on A's row lock and sees A's booking after A commits."""
    restaurant, table, customers = venue
    day = future_day()
    rival = customers[0]

    with db_engine.connect() as lock_conn:
        transaction = lock_conn.begin()
        lock_conn.execute(text("SELECT id FROM dining_tables WHERE id = :id FOR UPDATE"), {"id": table.id})

        result: dict[str, int] = {}

        def contender() -> None:
            client = TestClient(app, raise_server_exceptions=False)
            response = client.post(
                "/api/customer/reservations",
                json=booking_payload(restaurant, table, day=day, start="19:30"),
                headers=auth_headers(customers[1]),
            )
            result["status"] = response.status_code

        thread = threading.Thread(target=contender)
        thread.start()
        _wait_until_blocked_on_lock(db_engine)

        # While B waits, A books the table in the locking transaction and commits.
        reservation_id = lock_conn.execute(
            text(
                "INSERT INTO reservations (id, user_id, restaurant_id, reservation_date, start_time, end_time,"
                " number_of_guests, status, fee_amount, payment_status, fulfillment_type, payment_method,"
                " preorder_total, preorder_discount, preorder_tax_percent, preorder_tax_amount, created_at, updated_at)"
                " VALUES (gen_random_uuid(), :user, :restaurant, :day, :start, :end, 2, 'CONFIRMED', 250, 'PAID',"
                " 'TABLE_ONLY', 'WALLET', 0, 0, 0, 0, now(), now()) RETURNING id"
            ),
            {"user": rival.id, "restaurant": restaurant.id, "day": day, "start": clock(19, 0), "end": clock(20, 30)},
        ).scalar_one()
        lock_conn.execute(
            text("INSERT INTO reservation_tables (id, reservation_id, table_id) VALUES (gen_random_uuid(), :r, :t)"),
            {"r": reservation_id, "t": table.id},
        )
        transaction.commit()

        thread.join(timeout=30)

    assert result.get("status") == 409, result
    assert _blocking_reservations(table.id) == 1


def _wait_until_blocked_on_lock(engine, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    with engine.connect() as probe:
        while time.monotonic() < deadline:
            waiting = probe.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND datname = current_database()"
                )
            ).scalar_one()
            if waiting:
                return
            time.sleep(0.05)
    raise AssertionError("The contending booking never waited on the table row lock.")
