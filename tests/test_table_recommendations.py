"""Availability recommendations against real floor/table rows, and booking safety around them."""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models.dining import DiningTable, DiningTableType
from app.models.reservation import Reservation, ReservationStatus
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

AVAILABILITY = "/api/customer/reservations/availability"


def square_table(db, floor, number, capacity, row, col, *, shape=DiningTableType.SQUARE, status="available"):
    table = make_table(db, floor, number, capacity=capacity, row=row, col=col)
    table.table_type = shape
    table.status = status
    db.commit()
    return table


@pytest.fixture
def venue(db):
    """Floor 1 (matrix):  [T01:2] [T02:4] [  ] [T03:4]
                          [  ]    [T04:6] [T05:2] [  ]
    Floor 2:              [R1:4 round] [R2:4 round]
    """
    make_user(db, UserRole.ADMIN)
    manager = make_user(db, UserRole.MANAGER)
    restaurant = make_restaurant(db, manager)
    ground = make_floor(db, restaurant, 1)
    upper = make_floor(db, restaurant, 2)
    tables = {
        "T01": square_table(db, ground, "T01", 2, 0, 0),
        "T02": square_table(db, ground, "T02", 4, 0, 1),
        "T03": square_table(db, ground, "T03", 4, 0, 3),
        "T04": square_table(db, ground, "T04", 6, 1, 1),
        "T05": square_table(db, ground, "T05", 2, 1, 2),
        "R1": square_table(db, upper, "R1", 4, 0, 0, shape=DiningTableType.ROUND),
        "R2": square_table(db, upper, "R2", 4, 0, 1, shape=DiningTableType.ROUND),
    }
    customers = [make_user(db, UserRole.CUSTOMER) for _ in range(2)]
    for customer in customers:
        fund_wallet(db, customer, Decimal("5000.00"))
    return {"restaurant": restaurant, "tables": tables, "customers": customers, "floors": (ground, upper)}


def availability(client, venue, guests, start="19:00", day=None):
    params = {
        "restaurant_id": str(venue["restaurant"].id),
        "reservation_date": (day or future_day()).isoformat(),
        "start_time": start,
        "number_of_guests": guests,
    }
    response = client.get(AVAILABILITY, params=params)
    assert response.status_code == 200, response.text
    return response.json()


def numbers(body):
    return [rec["table_numbers"] for rec in body["recommendations"]]


def book(client, venue, table_numbers, guests, customer=0, start="19:00"):
    tables = [venue["tables"][n] for n in table_numbers]
    payload = booking_payload(venue["restaurant"], tables[0], guests=guests, start=start)
    payload["table_ids"] = [str(t.id) for t in tables]
    return client.post("/api/customer/reservations", json=payload, headers=auth_headers(venue["customers"][customer]))


def test_recommendations_follow_the_floor_matrix(client, venue):
    body = availability(client, venue, 6)
    assert body["requested_guests"] == 6 and body["available"] is True
    first = body["recommendations"][0]
    assert first["table_numbers"] == ["T04"]
    assert (first["table_count"], first["total_capacity"], first["excess_capacity"], first["score"]) == (1, 6, 0, 100)
    assert ["T01", "T02"] in numbers(body)
    # T02 and T03 are separated by an empty cell; round tables R1/R2 are not joinable.
    assert ["T02", "T03"] not in numbers(body) and ["R1", "R2"] not in numbers(body)
    # Existing contract is untouched: every table is still listed with its matrix position.
    positions = {t["table_number"]: (t["grid_row"], t["grid_col"]) for t in body["tables"]}
    assert positions["T03"] == (0, 3) and positions["R2"] == (0, 1)
    assert {rec["floor_name"] for rec in body["recommendations"]} == {"Floor 1"}


def test_recommendations_rank_fewest_tables_then_least_waste(client, venue):
    body = availability(client, venue, 8)
    assert numbers(body)[:2] == [["T04", "T05"], ["T02", "T04"]]
    assert [r["excess_capacity"] for r in body["recommendations"][:2]] == [0, 2]


def test_no_combination_when_party_cannot_be_seated_together(client, venue):
    body = availability(client, venue, 16)
    assert body["recommendations"] == []
    # Total free seats still cover 16, so manual multi-table selection stays possible (legacy flag).
    assert body["available"] is True


def test_booked_tables_drop_out_only_for_overlapping_slots(client, venue):
    assert book(client, venue, ["T04"], 6).status_code == 201
    body = availability(client, venue, 6)
    assert ["T04"] not in numbers(body) and numbers(body)[0] == ["T01", "T02"]
    later = availability(client, venue, 6, start="21:00")  # 19:00–20:30 booking does not overlap
    assert numbers(later)[0] == ["T04"]


def test_maintenance_tables_are_shown_but_never_recommended(client, db, venue):
    venue["tables"]["T04"].status = "maintenance"
    db.commit()
    body = availability(client, venue, 6)
    assert all("T04" not in rec for rec in numbers(body))
    assert {t["table_number"]: t["status"] for t in body["tables"]}["T04"] == "maintenance"
    assert book(client, venue, ["T04"], 6).status_code == 409  # backend revalidates manual picks


def test_lapsed_payment_hold_frees_the_table_for_recommendations(client, db, venue, fake_razorpay):
    tables = venue["tables"]
    payload = booking_payload(venue["restaurant"], tables["T04"], guests=6, method="RAZORPAY")
    response = client.post("/api/customer/reservations", json=payload, headers=auth_headers(venue["customers"][0]))
    assert response.status_code == 201, response.text
    assert ["T04"] not in numbers(availability(client, venue, 6))  # active hold blocks it
    hold = db.get(Reservation, response.json()["id"])
    hold.hold_expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    db.commit()
    assert numbers(availability(client, venue, 6))[0] == ["T04"]


def test_recommendation_is_revalidated_when_booking(client, venue):
    """A recommendation taken by someone else in the meantime is refused, not double booked."""
    recommended = availability(client, venue, 8)["recommendations"][0]
    assert recommended["table_numbers"] == ["T04", "T05"]
    assert book(client, venue, ["T05"], 2, customer=1).status_code == 201  # rival takes one table
    payload = booking_payload(venue["restaurant"], venue["tables"]["T04"], guests=8)
    payload["table_ids"] = recommended["table_ids"]
    response = client.post("/api/customer/reservations", json=payload, headers=auth_headers(venue["customers"][0]))
    assert response.status_code == 409


def test_manual_selection_of_non_adjacent_tables_is_still_allowed(client, venue):
    # The combination policy only shapes suggestions; manual multi-table booking keeps its contract.
    assert book(client, venue, ["T02", "T03"], 8).status_code == 201


def test_manual_selection_still_needs_enough_seats(client, venue):
    response = book(client, venue, ["T01"], 6)
    assert response.status_code == 422 and "4 more seats needed" in response.json()["detail"]


def test_two_customers_booking_the_same_recommendation_concurrently(db_engine, venue):
    """Both customers pick the same top recommendation at the same moment: exactly one wins."""
    recommended_ids = [str(venue["tables"]["T04"].id), str(venue["tables"]["T05"].id)]
    payload = booking_payload(venue["restaurant"], venue["tables"]["T04"], guests=8)
    payload["table_ids"] = recommended_ids
    barrier = threading.Barrier(2)
    results: list[int] = []

    def attempt(customer):
        with TestClient(app) as local_client:
            barrier.wait()
            response = local_client.post("/api/customer/reservations", json=payload, headers=auth_headers(customer))
            results.append(response.status_code)

    threads = [threading.Thread(target=attempt, args=(customer,)) for customer in venue["customers"]]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert sorted(results) == [201, 409]


def test_layout_handles_tables_without_coordinates(client, db, venue):
    ground = venue["floors"][0]
    make_table(db, ground, "L1", capacity=4)  # legacy table, no grid position
    body = availability(client, venue, 4)
    legacy = next(t for t in body["tables"] if t["table_number"] == "L1")
    assert legacy["layout_source"] == "automatic" and legacy["grid_row"] >= 2
    occupied = {(t["floor_id"], t["grid_row"], t["grid_col"]) for t in body["tables"]}
    assert len(occupied) == len(body["tables"])  # no two tables share a cell
    assert db.query(DiningTable).filter(DiningTable.table_number == "L1").one().grid_row is None  # DB untouched


def test_time_slots_still_report_tables_per_slot(client, venue):
    params = {
        "restaurant_id": str(venue["restaurant"].id),
        "reservation_date": future_day().isoformat(),
        "number_of_guests": 4,
    }
    body = client.get("/api/customer/reservations/time-slots", params=params).json()
    assert body["slots"] and all(slot["available"] for slot in body["slots"])
    assert {t["table_number"] for t in body["slots"][0]["tables"]} == set(venue["tables"])


def test_reservation_status_is_not_changed_by_recommendations(client, db, venue):
    assert book(client, venue, ["T04"], 6).status_code == 201
    availability(client, venue, 6)
    statuses = [row.status for row in db.query(Reservation).all()]
    assert statuses == [ReservationStatus.CONFIRMED]
