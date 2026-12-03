"""Smart seating allocation: Table Confirmed, Flexi Seating, Table Queue, Fully Booked.

Needs the isolated PostgreSQL test database (``TEST_DATABASE_URL``); see
``docs/engineering/TESTING.md``. Scenario numbers refer to the specification's
test list.
"""

from __future__ import annotations

import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func

from app.db.database import SessionLocal
from app.main import app
from app.models.notifications import Notification
from app.models.reservation import BLOCKING_RESERVATION_STATUSES, Reservation, ReservationStatus, ReservationTable
from app.models.seating import (
    CapacityEvent,
    QueuePromotion,
    ReservationStatusEvent,
    RestaurantReservationPolicy,
    TableQueueEntry,
)
from app.models.user import UserRole
from app.models.wallet import WalletAccount, WalletTransaction
from app.services.reservation_booking import expire_overdue_holds
from app.services.table_queue import process_capacity_events, promote_waiting_entries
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

RACERS = 20


# --------------------------------------------------------------------------- fixtures / helpers


@pytest.fixture
def venue(db):
    """T2 (2 seats) and T4 (4 seats) are public; F4 (4 seats) is held back for Flexi Seating."""
    make_user(db, UserRole.ADMIN)
    manager = make_user(db, UserRole.MANAGER)
    restaurant = make_restaurant(db, manager)
    floor = make_floor(db, restaurant)
    t2 = make_table(db, floor, "T2", capacity=2, row=0, col=0)
    t4 = make_table(db, floor, "T4", capacity=4, row=0, col=4)
    f4 = make_table(db, floor, "F4", capacity=4, row=0, col=8, reserved_for_flexi=True)
    customers = []
    for _ in range(RACERS):
        customer = make_user(db, UserRole.CUSTOMER)
        fund_wallet(db, customer, Decimal("5000.00"))
        customers.append(customer)
    return {
        "manager": manager,
        "restaurant": restaurant,
        "floor": floor,
        "t2": t2,
        "t4": t4,
        "f4": f4,
        "customers": customers,
        "day": future_day(),
    }


def set_policy(db, venue, **values) -> None:
    row = db.get(RestaurantReservationPolicy, venue["restaurant"].id)
    if row is None:
        row = RestaurantReservationPolicy(restaurant_id=venue["restaurant"].id)
        db.add(row)
    for key, value in values.items():
        setattr(row, key, value)
    db.commit()


def availability(client, venue, *, guests=2, start="19:00", duration=90) -> dict:
    response = client.get(
        "/api/customer/reservations/availability",
        params={
            "restaurant_id": str(venue["restaurant"].id),
            "reservation_date": venue["day"].isoformat(),
            "start_time": start,
            "number_of_guests": guests,
            "duration_minutes": duration,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def book_table(client, venue, table, customer, *, start="19:00", guests=2, **extra):
    return client.post(
        "/api/customer/reservations",
        json=booking_payload(venue["restaurant"], table, day=venue["day"], start=start, guests=guests, **extra),
        headers=auth_headers(customer),
    )


def book_auto(client, venue, customer, *, start="19:00", guests=2, method="WALLET"):
    body = {
        "restaurant_id": str(venue["restaurant"].id),
        "reservation_date": venue["day"].isoformat(),
        "start_time": start,
        "number_of_guests": guests,
        "payment_method": method,
        "allocation_mode": "AUTO",
    }
    return client.post("/api/customer/reservations", json=body, headers=auth_headers(customer))


def join(client, venue, customer, *, start="19:00", guests=2, headers=None):
    return client.post(
        "/api/customer/table-queue",
        json={
            "restaurant_id": str(venue["restaurant"].id),
            "reservation_date": venue["day"].isoformat(),
            "start_time": start,
            "number_of_guests": guests,
        },
        headers={**auth_headers(customer), **(headers or {})},
    )


def fill_public_tables(client, venue, *, start="19:00"):
    """Book T2 and T4 for the slot (two different customers)."""
    first = book_table(client, venue, venue["t2"], venue["customers"][-1], start=start)
    second = book_table(client, venue, venue["t4"], venue["customers"][-2], start=start, guests=4)
    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text
    return first.json(), second.json()


def fill_all_tables(client, venue, *, start="19:00"):
    bookings = fill_public_tables(client, venue, start=start)
    flexi_holder = book_table(client, venue, venue["f4"], venue["customers"][-3], start=start, guests=4)
    assert flexi_holder.status_code == 201, flexi_holder.text  # flexi off: F4 is an ordinary table
    return (*bookings, flexi_holder.json())


def blocking_tables(reservation_id) -> list:
    with SessionLocal() as session:
        return [
            row
            for (row,) in session.query(ReservationTable.table_id).filter(
                ReservationTable.reservation_id == reservation_id
            )
        ]


def queue_rows():
    with SessionLocal() as session:
        return session.query(TableQueueEntry).order_by(TableQueueEntry.sequence).all()


def wallet_balance(user) -> Decimal:
    with SessionLocal() as session:
        return Decimal(session.query(WalletAccount).filter(WalletAccount.user_id == user.id).one().balance)


# --------------------------------------------------------------------------- outcomes (1–5)


def test_1_suitable_table_gives_table_confirmed(client, venue):
    result = availability(client, venue)
    assert result["allocation"]["outcome"] == "TABLE_CONFIRMED"
    assert result["allocation"]["label"] == "Table Confirmed"
    response = book_auto(client, venue, venue["customers"][0])
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["allocation_type"] == "TABLE"
    assert body["allocation_label"] == "Table Confirmed"
    assert [t["table_number"] for t in body["tables"]] == ["T2"]  # smallest suitable table


def test_2_flexi_seating_when_only_held_tables_remain(client, venue, db):
    set_policy(db, venue, flexi_enabled=True, flexi_max_guests=4)
    fill_public_tables(client, venue)
    result = availability(client, venue)
    assert result["available"] is False
    assert result["allocation"]["outcome"] == "FLEXI_SEATING"
    assert result["allocation"]["flexi"]["fee_amount"] == 250.0
    assert {t["table_number"]: t["status"] for t in result["tables"]}["F4"] == "flexi"

    response = book_auto(client, venue, venue["customers"][0])
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["allocation_type"] == "FLEXI"
    assert body["seating_status"] == "PENDING_ASSIGNMENT"
    assert body["tables"] == []  # the customer does not see the provisional table
    assert blocking_tables(body["id"]) == [venue["f4"].id]  # but it is physically secured
    staff = client.get(f"/api/manager/reservations/{body['id']}", headers=auth_headers(venue["manager"])).json()
    assert [t["table_number"] for t in staff["tables"]] == ["F4"]


def test_held_table_cannot_be_picked_manually_while_flexi_is_on(client, venue, db):
    set_policy(db, venue, flexi_enabled=True, flexi_max_guests=4)
    response = book_table(client, venue, venue["f4"], venue["customers"][0])
    assert response.status_code == 409
    assert "Flexi Seating" in response.json()["detail"]


def test_3_queue_outcome_when_no_capacity_and_queue_enabled(client, venue, db):
    set_policy(db, venue, queue_enabled=True)
    fill_all_tables(client, venue)
    result = availability(client, venue)
    assert result["allocation"]["outcome"] == "TABLE_QUEUE"
    assert result["allocation"]["queue"]["estimated_wait_minutes"] is None


def test_4_fully_booked_without_queue_creates_nothing_and_charges_nothing(client, venue):
    fill_all_tables(client, venue)
    result = availability(client, venue)
    assert result["allocation"]["outcome"] == "FULLY_BOOKED"
    assert result["allocation"]["message"].startswith("Sorry! This restaurant is fully booked")
    assert {s["start_time"] for s in result["allocation"]["suggestions"]} <= {
        f"{h:02d}:{m:02d}" for h in range(10, 23) for m in (0, 30)
    }
    assert result["allocation"]["suggestions"], "nearby free slots are suggested"
    customer = venue["customers"][0]
    before = wallet_balance(customer)
    response = book_auto(client, venue, customer)
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "FULLY_BOOKED"
    with SessionLocal() as session:
        assert session.query(Reservation).filter(Reservation.user_id == customer.id).count() == 0
    assert wallet_balance(customer) == before
    assert join(client, venue, customer).status_code == 409  # queue disabled


def test_5_queue_at_maximum_is_fully_booked(client, venue, db):
    set_policy(db, venue, queue_enabled=True, queue_max_entries=1)
    fill_all_tables(client, venue)
    assert join(client, venue, venue["customers"][0]).status_code == 201
    assert availability(client, venue)["allocation"]["outcome"] == "FULLY_BOOKED"
    response = join(client, venue, venue["customers"][1])
    assert response.status_code == 409
    assert response.json()["detail"] == "The Table Queue for this date is full."


# --------------------------------------------------------------------------- queue membership (6–7)


def test_6_joining_twice_is_refused_and_key_replays(client, venue, db):
    set_policy(db, venue, queue_enabled=True)
    fill_all_tables(client, venue)
    customer = venue["customers"][0]
    first = join(client, venue, customer, headers={"Idempotency-Key": "queue-join-0001"})
    assert first.status_code == 201
    replay = join(client, venue, customer, headers={"Idempotency-Key": "queue-join-0001"})
    assert replay.status_code == 200 and replay.json()["id"] == first.json()["id"]
    again = join(client, venue, customer, start="20:00")
    assert again.status_code == 409
    assert len(queue_rows()) == 1
    assert first.json()["reference"].startswith("TQ-")
    assert first.json()["position"] == 1


def test_queue_refuses_when_a_table_is_available(client, venue, db):
    set_policy(db, venue, queue_enabled=True)
    response = join(client, venue, venue["customers"][0])
    assert response.status_code == 409
    assert "Book it directly" in response.json()["detail"]


def test_7_customer_leaves_queue_idempotently(client, venue, db):
    set_policy(db, venue, queue_enabled=True)
    fill_all_tables(client, venue)
    a, b = venue["customers"][0], venue["customers"][1]
    entry_a = join(client, venue, a).json()
    entry_b = join(client, venue, b).json()
    assert entry_b["position"] == 2
    left = client.post(f"/api/customer/table-queue/{entry_a['id']}/leave", headers=auth_headers(a))
    assert left.status_code == 200 and left.json()["status"] == "WITHDRAWN"
    again = client.post(f"/api/customer/table-queue/{entry_a['id']}/leave", headers=auth_headers(a))
    assert again.status_code == 200 and again.json()["status"] == "WITHDRAWN"
    assert client.get(f"/api/customer/table-queue/{entry_b['id']}", headers=auth_headers(b)).json()["position"] == 1
    # Other customers cannot see or touch the entry.
    assert client.get(f"/api/customer/table-queue/{entry_a['id']}", headers=auth_headers(b)).status_code == 404


# --------------------------------------------------------------------------- cancellation & promotion (8–11)


def test_8_and_9_cancellation_promotes_the_first_waiting_customer(client, venue, db):
    set_policy(db, venue, queue_enabled=True, promotion_window_minutes=30)
    t2_booking, _, _ = fill_all_tables(client, venue)
    a, b = venue["customers"][0], venue["customers"][1]
    entry_a = join(client, venue, a).json()
    entry_b = join(client, venue, b).json()

    owner = venue["customers"][-1]
    cancelled = client.post(f"/api/customer/reservations/{t2_booking['id']}/cancel", headers=auth_headers(owner))
    assert cancelled.status_code == 200
    with SessionLocal() as session:
        events = session.query(CapacityEvent).all()
        assert [(e.reason, e.status) for e in events] == [("reservation.cancelled", "PROCESSED")]

    offered = client.get(f"/api/customer/table-queue/{entry_a['id']}", headers=auth_headers(a)).json()
    assert offered["status"] == "OFFERED"
    assert offered["offer"]["allocation_label"] == "Table Confirmed"
    assert 0 < offered["offer_seconds_remaining"] <= 30 * 60
    assert client.get(f"/api/customer/table-queue/{entry_b['id']}", headers=auth_headers(b)).json()["status"] == (
        "WAITING"
    )
    assert blocking_tables(offered["reservation_id"]) == [venue["t2"].id]  # inventory secured before notifying
    with SessionLocal() as session:
        kinds = {n.notification_type for n in session.query(Notification).filter(Notification.recipient_id == a.id)}
    assert {"table_queue.joined", "table_queue.offer"} <= kinds

    before = wallet_balance(a)
    accepted = client.post(
        f"/api/customer/table-queue/{entry_a['id']}/accept", json={"payment_method": "WALLET"}, headers=auth_headers(a)
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["entry"]["status"] == "ACCEPTED"
    assert accepted.json()["reservation"]["status"] == "CONFIRMED"
    assert wallet_balance(a) == before - Decimal("250.00")
    # 18. duplicate accept (double click / retry) never charges twice
    again = client.post(
        f"/api/customer/table-queue/{entry_a['id']}/accept", json={"payment_method": "WALLET"}, headers=auth_headers(a)
    )
    assert again.status_code == 200
    assert wallet_balance(a) == before - Decimal("250.00")

    timeline = client.get(
        f"/api/customer/reservations/{offered['reservation_id']}/timeline", headers=auth_headers(a)
    ).json()
    assert [e["trigger"] for e in timeline["events"]] == ["queue_promotion", "queue_offer_accepted"]


def test_10_unfit_first_entry_is_skipped_with_a_recorded_reason(client, venue, db):
    set_policy(db, venue, queue_enabled=True)
    t2_booking, _, _ = fill_all_tables(client, venue)
    big, small = venue["customers"][0], venue["customers"][1]
    entry_big = join(client, venue, big, guests=4).json()
    entry_small = join(client, venue, small, guests=2).json()
    client.post(f"/api/customer/reservations/{t2_booking['id']}/cancel", headers=auth_headers(venue["customers"][-1]))
    assert client.get(f"/api/customer/table-queue/{entry_small['id']}", headers=auth_headers(small)).json()[
        "status"
    ] == ("OFFERED")
    big_view = client.get(f"/api/customer/table-queue/{entry_big['id']}", headers=auth_headers(big)).json()
    assert big_view["status"] == "WAITING" and big_view["position"] == 1
    with SessionLocal() as session:
        skips = session.query(QueuePromotion).filter(QueuePromotion.outcome == "SKIPPED").all()
    assert len(skips) == 1 and str(skips[0].queue_entry_id) == entry_big["id"]
    assert "party of 4" in skips[0].reason


def test_10b_strict_fairness_never_bypasses_the_first_entry(client, venue, db):
    set_policy(db, venue, queue_enabled=True, queue_skip_policy="STRICT")
    t2_booking, _, _ = fill_all_tables(client, venue)
    join(client, venue, venue["customers"][0], guests=4)
    entry_small = join(client, venue, venue["customers"][1], guests=2).json()
    client.post(f"/api/customer/reservations/{t2_booking['id']}/cancel", headers=auth_headers(venue["customers"][-1]))
    assert client.get(
        f"/api/customer/table-queue/{entry_small['id']}", headers=auth_headers(venue["customers"][1])
    ).json()["status"] == ("WAITING")


def test_11_expired_offer_releases_tables_and_moves_on(client, venue, db):
    set_policy(db, venue, queue_enabled=True)
    t2_booking, _, _ = fill_all_tables(client, venue)
    a, b = venue["customers"][0], venue["customers"][1]
    entry_a = join(client, venue, a).json()
    entry_b = join(client, venue, b).json()
    client.post(f"/api/customer/reservations/{t2_booking['id']}/cancel", headers=auth_headers(venue["customers"][-1]))
    offer_id = client.get(f"/api/customer/table-queue/{entry_a['id']}", headers=auth_headers(a)).json()[
        "reservation_id"
    ]
    with SessionLocal() as session:  # the deadline passes
        session.query(Reservation).filter(Reservation.id == offer_id).update(
            {"hold_expires_at": datetime.now(timezone.utc) - timedelta(seconds=1)}
        )
        session.commit()
        assert expire_overdue_holds(session) == 1
        session.commit()
    assert process_capacity_events(SessionLocal) == 1
    view_a = client.get(f"/api/customer/table-queue/{entry_a['id']}", headers=auth_headers(a)).json()
    assert view_a["status"] == "EXPIRED"
    view_b = client.get(f"/api/customer/table-queue/{entry_b['id']}", headers=auth_headers(b)).json()
    assert view_b["status"] == "OFFERED"
    assert blocking_tables(view_b["reservation_id"]) == [venue["t2"].id]
    # Accepting the lapsed offer is refused.
    late = client.post(
        f"/api/customer/table-queue/{entry_a['id']}/accept", json={"payment_method": "WALLET"}, headers=auth_headers(a)
    )
    assert late.status_code == 409


def test_offer_decline_releases_and_promotes_next(client, venue, db):
    set_policy(db, venue, queue_enabled=True)
    t2_booking, _, _ = fill_all_tables(client, venue)
    a, b = venue["customers"][0], venue["customers"][1]
    entry_a = join(client, venue, a).json()
    entry_b = join(client, venue, b).json()
    client.post(f"/api/customer/reservations/{t2_booking['id']}/cancel", headers=auth_headers(venue["customers"][-1]))
    declined = client.post(f"/api/customer/table-queue/{entry_a['id']}/decline", headers=auth_headers(a))
    assert declined.status_code == 200 and declined.json()["status"] == "DECLINED"
    assert client.get(f"/api/customer/table-queue/{entry_b['id']}", headers=auth_headers(b)).json()["status"] == (
        "OFFERED"
    )


def test_razorpay_acceptance_uses_existing_verification(client, venue, db, fake_razorpay):
    import hmac
    from hashlib import sha256

    set_policy(db, venue, queue_enabled=True)
    t2_booking, _, _ = fill_all_tables(client, venue)
    a = venue["customers"][0]
    entry = join(client, venue, a).json()
    client.post(f"/api/customer/reservations/{t2_booking['id']}/cancel", headers=auth_headers(venue["customers"][-1]))
    accepted = client.post(
        f"/api/customer/table-queue/{entry['id']}/accept", json={"payment_method": "RAZORPAY"}, headers=auth_headers(a)
    )
    assert accepted.status_code == 200, accepted.text
    checkout = accepted.json()["payment_checkout"]
    payment = fake_razorpay.capture(checkout["order_id"])
    signature = hmac.new(b"test-key-secret", f"{checkout['order_id']}|{payment['id']}".encode(), sha256).hexdigest()
    reservation_id = accepted.json()["reservation"]["id"]
    verified = client.post(
        f"/api/customer/reservations/{reservation_id}/payment/verify",
        json={
            "razorpay_order_id": checkout["order_id"],
            "razorpay_payment_id": payment["id"],
            "razorpay_signature": signature,
        },
        headers=auth_headers(a),
    )
    assert verified.status_code == 200, verified.text
    assert verified.json()["status"] == "CONFIRMED"
    assert client.get(f"/api/customer/table-queue/{entry['id']}", headers=auth_headers(a)).json()["status"] == (
        "ACCEPTED"
    )


# --------------------------------------------------------------------------- concurrency (12–14)


def _barrier_run(count, work):
    barrier = threading.Barrier(count)

    def run(index):
        barrier.wait()
        return work(index)

    with ThreadPoolExecutor(max_workers=count) as pool:
        return list(pool.map(run, range(count)))


def test_12_concurrent_promotion_attempts_never_hand_out_the_same_table(client, venue, db):
    set_policy(db, venue, queue_enabled=True, queue_max_entries=50)
    t2_booking, _, _ = fill_all_tables(client, venue)
    entries = [join(client, venue, venue["customers"][i]).json() for i in range(5)]
    # Release T2 without the inline background promotion, then race 20 promoters.
    with SessionLocal() as session:
        item = session.get(Reservation, t2_booking["id"])
        item.status = ReservationStatus.CANCELLED.value
        session.commit()

    def promote(_):
        with SessionLocal() as session:
            result = promote_waiting_entries(session, venue["restaurant"].id, venue["day"])
            session.commit()
            return len(result.offered)

    offers = _barrier_run(RACERS, promote)
    assert sum(offers) == 1, offers
    with SessionLocal() as session:
        offered = session.query(TableQueueEntry).filter(TableQueueEntry.status == "OFFERED").all()
        assert [str(e.id) for e in offered] == [entries[0]["id"]]
        holds = (
            session.query(func.count(Reservation.id))
            .join(ReservationTable)
            .filter(ReservationTable.table_id == venue["t2"].id, Reservation.status.in_(BLOCKING_RESERVATION_STATUSES))
            .scalar()
        )
        assert holds == 1


def test_12b_concurrent_event_processing_is_idempotent(client, venue, db):
    set_policy(db, venue, queue_enabled=True)
    t2_booking, _, _ = fill_all_tables(client, venue)
    join(client, venue, venue["customers"][0])
    join(client, venue, venue["customers"][1])
    with SessionLocal() as session:
        item = session.get(Reservation, t2_booking["id"])
        from app.services.reservation_booking import cancel_reservation_record

        cancel_reservation_record(session, item, None, "test")
        session.commit()
    processed = _barrier_run(RACERS, lambda _: process_capacity_events(SessionLocal))
    assert sum(processed) == 1
    with SessionLocal() as session:
        assert session.query(TableQueueEntry).filter(TableQueueEntry.status == "OFFERED").count() == 1
        assert session.query(Reservation).filter(Reservation.queue_entry_id.is_not(None)).count() == 1


def test_13_twenty_customers_racing_for_the_last_table(client, venue):
    book_table(client, venue, venue["t4"], venue["customers"][-1], guests=4)
    book_table(client, venue, venue["f4"], venue["customers"][-2], guests=4)

    def attempt(index):
        local = TestClient(app, raise_server_exceptions=False)
        return book_auto(local, venue, venue["customers"][index]).status_code

    statuses = Counter(_barrier_run(RACERS - 2, attempt))
    assert statuses == Counter({201: 1, 409: RACERS - 3}), statuses


def test_14_flexi_capacity_is_never_overcommitted_under_concurrency(client, venue, db):
    # Held tables F2 (2 seats) and F4 (4 seats) could physically take a party of 2 *and*
    # a party of 4 at once, but the Flexi Seating limit is 4 guests: whichever commits
    # first wins and the total never exceeds 4. Parties of 2 and 4 race for different
    # tables, so only the policy-row lock (not a shared table lock) can enforce this.
    make_table(db, venue["floor"], "F2", capacity=2, row=6, col=8, reserved_for_flexi=True)
    set_policy(db, venue, flexi_enabled=True, flexi_max_guests=4)
    fill_public_tables(client, venue)

    def attempt(index):
        local = TestClient(app, raise_server_exceptions=False)
        return book_auto(local, venue, venue["customers"][index], guests=2 if index % 2 else 4).status_code

    statuses = Counter(_barrier_run(RACERS - 2, attempt))
    assert statuses[201] >= 1, statuses
    with SessionLocal() as session:
        flexi = (
            session.query(func.sum(Reservation.number_of_guests))
            .filter(Reservation.allocation_type == "FLEXI", Reservation.status.in_(BLOCKING_RESERVATION_STATUSES))
            .scalar()
        )
    assert flexi <= 4, (flexi, statuses)
    assert availability(client, venue, guests=4)["allocation"]["outcome"] != "FLEXI_SEATING"


def test_twenty_simultaneous_queue_joins_respect_the_limit(client, venue, db):
    set_policy(db, venue, queue_enabled=True, queue_max_entries=7)
    fill_all_tables(client, venue)

    def attempt(index):
        local = TestClient(app, raise_server_exceptions=False)
        return join(local, venue, venue["customers"][index]).status_code

    statuses = Counter(_barrier_run(RACERS - 3, attempt))
    assert statuses == Counter({201: 7, 409: RACERS - 10}), statuses
    sequences = [entry.sequence for entry in queue_rows()]
    assert len(sequences) == len(set(sequences)) == 7


def test_concurrent_duplicate_joins_by_one_customer_create_one_entry(client, venue, db):
    set_policy(db, venue, queue_enabled=True)
    fill_all_tables(client, venue)
    customer = venue["customers"][0]

    def attempt(_):
        local = TestClient(app, raise_server_exceptions=False)
        return join(local, venue, customer).status_code

    statuses = Counter(_barrier_run(10, attempt))
    assert statuses == Counter({201: 1, 409: 9}), statuses


# --------------------------------------------------------------------------- slots & buffers (15–16)


def test_15_partial_overlap_blocks_the_table(client, venue):
    book_table(client, venue, venue["t2"], venue["customers"][-1], start="19:00")
    result = availability(client, venue, start="20:00")
    assert {t["table_number"]: t["status"] for t in result["tables"]}["T2"] != "available"
    back_to_back = availability(client, venue, start="20:30")
    assert {t["table_number"]: t["status"] for t in back_to_back["tables"]}["T2"] == "available"


def test_16_cleaning_buffer_prevents_allocation(client, venue, monkeypatch):
    from app.core.config import settings

    fill_all_tables(client, venue, start="19:00")
    assert availability(client, venue, start="20:30")["allocation"]["outcome"] == "TABLE_CONFIRMED"
    monkeypatch.setattr(settings, "reservation_turnover_buffer_minutes", 15)
    assert availability(client, venue, start="20:30")["allocation"]["outcome"] == "FULLY_BOOKED"
    assert book_auto(client, venue, venue["customers"][0], start="20:30").status_code == 409


# --------------------------------------------------------------------------- cancellation, refunds (17–19)


def test_17_duplicate_cancellation_refunds_once_and_emits_one_event(client, venue):
    customer = venue["customers"][0]
    booking = book_table(client, venue, venue["t2"], customer).json()
    first = client.post(f"/api/customer/reservations/{booking['id']}/cancel", headers=auth_headers(customer))
    second = client.post(f"/api/customer/reservations/{booking['id']}/cancel", headers=auth_headers(customer))
    assert first.status_code == 200 and second.status_code == 409
    with SessionLocal() as session:
        refunds = session.query(WalletTransaction).filter(
            WalletTransaction.reservation_id == booking["id"], WalletTransaction.transaction_type == "REFUND"
        )
        assert refunds.count() == 1
        assert session.query(CapacityEvent).count() == 1
        history = session.query(ReservationStatusEvent).filter(ReservationStatusEvent.reservation_id == booking["id"])
        assert [(e.previous_status, e.new_status, e.trigger) for e in history.order_by(ReservationStatusEvent.id)] == [
            (None, "CONFIRMED", "created"),
            ("CONFIRMED", "CANCELLED", "cancellation"),
        ]
    timeline = client.get(f"/api/customer/reservations/{booking['id']}/timeline", headers=auth_headers(customer))
    assert timeline.json()["events"][-1]["refund_amount"] == "250.00"


def test_19_refund_failure_rolls_back_cancellation_and_release(client, venue, monkeypatch):
    customer = venue["customers"][0]
    booking = book_table(client, venue, venue["t2"], customer).json()

    def broken_refund(*args, **kwargs):
        raise RuntimeError("ledger unavailable")

    monkeypatch.setattr("app.services.reservation_booking.refund_wallet_reservation", broken_refund)
    response = client.post(f"/api/customer/reservations/{booking['id']}/cancel", headers=auth_headers(customer))
    assert response.status_code == 500
    with SessionLocal() as session:
        assert session.get(Reservation, booking["id"]).status == "CONFIRMED"
        assert session.query(CapacityEvent).count() == 0  # no orphan promotion for a failed cancellation
    assert blocking_tables(booking["id"]) == [venue["t2"].id]


# --------------------------------------------------------------------------- manager (20, 22) and refresh (21)


def test_20_manager_assigns_flexi_seating(client, venue, db):
    set_policy(db, venue, flexi_enabled=True, flexi_max_guests=4)
    # 19:00: book the public tables so the next party gets Flexi Seating on F4.
    fill_public_tables(client, venue)
    customer = venue["customers"][0]
    flexi = book_auto(client, venue, customer).json()
    assert flexi["allocation_type"] == "FLEXI"
    manager_headers = auth_headers(venue["manager"])
    taken = client.post(
        f"/api/manager/reservations/{flexi['id']}/seating",
        json={"table_ids": [str(venue["t2"].id)]},
        headers=manager_headers,
    )
    assert taken.status_code == 409  # T2 is booked at 19:00
    # Free T2 at 19:00, then assign it: F4 returns to the Flexi Seating pool.
    owner_booking = (
        db.query(Reservation)
        .join(ReservationTable)
        .filter(
            ReservationTable.table_id == venue["t2"].id,
            Reservation.start_time == datetime.strptime("19:00", "%H:%M").time(),
            Reservation.status == "CONFIRMED",
        )
        .one()
    )
    client.post(
        f"/api/manager/reservations/{owner_booking.id}/cancel", json={"reason": "Guest called"}, headers=manager_headers
    )
    assigned = client.post(
        f"/api/manager/reservations/{flexi['id']}/seating",
        json={"table_ids": [str(venue["t2"].id)]},
        headers=manager_headers,
    )
    assert assigned.status_code == 200, assigned.text
    assert assigned.json()["seating_status"] == "ASSIGNED"
    customer_view = client.get(f"/api/customer/reservations/{flexi['id']}", headers=auth_headers(customer)).json()
    assert [t["table_number"] for t in customer_view["tables"]] == ["T2"]
    assert blocking_tables(flexi["id"]) == [venue["t2"].id]
    timeline = client.get(f"/api/manager/reservations/{flexi['id']}/timeline", headers=manager_headers).json()
    assert timeline["events"][-1]["trigger"] == "seating_assigned"
    # Tenant isolation: another manager cannot assign.
    other = make_user(db, UserRole.MANAGER)
    make_restaurant(db, other)
    assert (
        client.post(
            f"/api/manager/reservations/{flexi['id']}/seating",
            json={"table_ids": [str(venue["t4"].id)]},
            headers=auth_headers(other),
        ).status_code
        == 404
    )


def test_21_refreshing_during_an_offer_keeps_the_same_server_timed_offer(client, venue, db):
    set_policy(db, venue, queue_enabled=True)
    t2_booking, _, _ = fill_all_tables(client, venue)
    a = venue["customers"][0]
    entry = join(client, venue, a).json()
    client.post(f"/api/customer/reservations/{t2_booking['id']}/cancel", headers=auth_headers(venue["customers"][-1]))
    first = client.get(f"/api/customer/table-queue/{entry['id']}", headers=auth_headers(a)).json()
    second = client.get(f"/api/customer/table-queue/{entry['id']}", headers=auth_headers(a)).json()
    listed = client.get("/api/customer/table-queue", headers=auth_headers(a)).json()
    assert first["offer_expires_at"] == second["offer_expires_at"] == listed[0]["offer_expires_at"]
    assert first["reservation_id"] == second["reservation_id"]
    assert process_capacity_events(SessionLocal) == 0  # nothing re-offered on refresh


def test_22_disabling_the_queue_keeps_existing_entries(client, venue, db):
    set_policy(db, venue, queue_enabled=True)
    t2_booking, _, _ = fill_all_tables(client, venue)
    a = venue["customers"][0]
    entry = join(client, venue, a).json()
    manager_headers = auth_headers(venue["manager"])
    updated = client.put("/api/manager/seating/policy", json={"queue_enabled": False}, headers=manager_headers)
    assert updated.status_code == 200 and updated.json()["queue_enabled"] is False
    assert join(client, venue, venue["customers"][1]).status_code == 409
    client.post(f"/api/customer/reservations/{t2_booking['id']}/cancel", headers=auth_headers(venue["customers"][-1]))
    assert client.get(f"/api/customer/table-queue/{entry['id']}", headers=auth_headers(a)).json()["status"] == (
        "OFFERED"
    )


def test_manager_queue_dashboard_promote_remove_and_history(client, venue, db):
    set_policy(db, venue, queue_enabled=True, queue_priority_mode="PRIORITY")
    t2_booking, _, _ = fill_all_tables(client, venue)
    a, b = venue["customers"][0], venue["customers"][1]
    entry_a = join(client, venue, a).json()
    entry_b = join(client, venue, b).json()
    headers = auth_headers(venue["manager"])
    board = client.get("/api/manager/table-queue", headers=headers).json()
    assert [e["reference"] for e in board["entries"]] == [entry_a["reference"], entry_b["reference"]]
    assert board["entries"][0]["customer_name"]
    raised = client.patch(f"/api/manager/table-queue/{entry_b['id']}/priority", json={"priority": 5}, headers=headers)
    assert raised.status_code == 200 and raised.json()["position"] == 1
    # Manual promotion is refused while no capacity exists ...
    assert client.post(f"/api/manager/table-queue/{entry_a['id']}/promote", headers=headers).status_code == 409
    # ... and records the bypass when it succeeds.
    with SessionLocal() as session:
        item = session.get(Reservation, t2_booking["id"])
        item.status = "CANCELLED"
        session.commit()
    promoted = client.post(f"/api/manager/table-queue/{entry_a['id']}/promote", headers=headers)
    assert promoted.status_code == 200 and promoted.json()["status"] == "OFFERED"
    history = client.get("/api/manager/table-queue/promotions", headers=headers).json()
    assert {h["outcome"] for h in history} == {"OFFERED", "SKIPPED"}
    assert any("manually" in (h["reason"] or "") for h in history if h["outcome"] == "SKIPPED")
    removed = client.post(
        f"/api/manager/table-queue/{entry_a['id']}/remove", json={"reason": "Closed"}, headers=headers
    )
    assert removed.status_code == 200 and removed.json()["status"] == "REMOVED"
    capacity = client.get(
        "/api/manager/seating/capacity", params={"date": venue["day"].isoformat()}, headers=headers
    ).json()
    slot = next(s for s in capacity["slots"] if s["start_time"] == "19:00")
    assert slot["total_seats"] == 10 and slot["queue_waiting_parties"] == 1


def test_policy_validation_and_permissions(client, venue, db):
    headers = auth_headers(venue["manager"])
    refused = client.put("/api/manager/seating/policy", json={"flexi_enabled": True}, headers=headers)
    assert refused.status_code == 422
    ok = client.put("/api/manager/seating/policy", json={"flexi_enabled": True, "flexi_max_guests": 8}, headers=headers)
    assert ok.status_code == 200 and ok.json()["flexi_held_seats"] == 4
    assert client.get("/api/manager/seating/policy", headers=auth_headers(venue["customers"][0])).status_code in (
        401,
        403,
    )
