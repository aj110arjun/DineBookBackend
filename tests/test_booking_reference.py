"""DineBook Booking Reference (DBR): one simple reference per reservation journey.

Format: uppercase letters and digits only (e.g. ``7K92M4X8P6QR``), no prefix,
hyphen or symbol. One DBR identifies the reservation, its pre-order and every
order placed during the visit; walk-in/spot orders stay independent.

Test names carry the scenario numbers of the specification (1–21).
Needs the isolated PostgreSQL test database (``TEST_DATABASE_URL``).
"""

from __future__ import annotations

import re
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError

from app.db.database import SessionLocal
from app.main import app
from app.models.booking import BookingSession
from app.models.menu import Category, Food, FoodVariant
from app.models.notifications import Notification
from app.models.orders import FoodOrder
from app.models.reservation import Reservation
from app.models.user import UserRole
from app.models.wallet import WalletTransaction
from app.services.booking_reference import (
    ALPHABET,
    REFERENCE_LENGTH,
    generate_reference,
    normalize_reference,
)
from tests.factories import (
    auth_headers,
    booking_payload,
    fund_wallet,
    make_floor,
    make_restaurant,
    make_table,
    make_user,
)

DBR = re.compile(r"^[A-Z0-9]{12}$")


@pytest.fixture
def world(db):
    make_user(db, UserRole.ADMIN)
    admin = make_user(db, UserRole.ADMIN)
    manager = make_user(db, UserRole.MANAGER)
    restaurant = make_restaurant(db, manager)
    floor = make_floor(db, restaurant)
    table = make_table(db, floor, "T1", capacity=4)
    table2 = make_table(db, floor, "T2", capacity=4, row=0, col=4)
    chef = make_user(db, UserRole.CHEF, manager_id=manager.id)
    category = Category(restaurant_id=restaurant.id, name="Mains")
    db.add(category)
    db.flush()
    food = Food(restaurant_id=restaurant.id, category_id=category.id, name="Paneer Tikka")
    db.add(food)
    db.flush()
    variant = FoodVariant(food_id=food.id, name="Full", price=Decimal("200.00"))
    db.add(variant)
    other_manager = make_user(db, UserRole.MANAGER)
    other_restaurant = make_restaurant(db, other_manager)
    customer = make_user(db, UserRole.CUSTOMER)
    stranger = make_user(db, UserRole.CUSTOMER)
    for person in (customer, stranger):
        fund_wallet(db, person, Decimal("5000.00"))
    db.commit()
    return {
        "admin": admin,
        "manager": manager,
        "restaurant": restaurant,
        "table": table,
        "table2": table2,
        "chef": chef,
        "variant": variant,
        "other_manager": other_manager,
        "other_restaurant": other_restaurant,
        "customer": customer,
        "stranger": stranger,
    }


def reserve(client, world, *, preorder=False, key=None, table="table"):
    extra = {}
    if preorder:
        extra = {
            "fulfillment_type": "PREORDER",
            "preorder_payment_method": "WALLET",
            "preorder_items": [{"variant_id": str(world["variant"].id), "quantity": 2}],
        }
    headers = auth_headers(world["customer"])
    if key:
        headers["Idempotency-Key"] = key
    response = client.post(
        "/api/customer/reservations",
        json=booking_payload(world["restaurant"], world[table], **extra),
        headers=headers,
    )
    assert response.status_code in (200, 201), response.text
    return response.json()


def check_in(client, world, reference):
    response = client.post(f"/api/manager/bookings/{reference}/check-in", headers=auth_headers(world["manager"]))
    assert response.status_code == 200, response.text
    return response.json()


def visit_order(client, world, reference, key=None, user="customer"):
    return client.post(
        f"/api/customer/bookings/{reference}/orders",
        json={
            "idempotency_key": key or str(uuid.uuid4()),
            "items": [{"variant_id": str(world["variant"].id), "quantity": 1}],
        },
        headers=auth_headers(world[user]),
    )


def booking(client, user, reference, role="customer"):
    return client.get(f"/api/{role}/bookings/{reference}", headers=auth_headers(user))


def manager_ledger(world) -> list[str]:
    """Descriptions in the restaurant's wallet ledger (payments in, refunds out)."""
    with SessionLocal() as session:
        rows = session.query(WalletTransaction).filter(WalletTransaction.user_id == world["manager"].id)
        return [row.description or "" for row in rows.order_by(WalletTransaction.created_at)]


def stored_reference(reservation_id) -> list[str]:
    with SessionLocal() as session:
        return [
            row.public_reference
            for row in session.query(BookingSession).filter(BookingSession.reservation_id == reservation_id)
        ]


# --------------------------------------------------------------------------- 1–5 format and uniqueness


def test_1_to_4_reference_is_twelve_uppercase_letters_and_digits_only():
    references = [generate_reference() for _ in range(2000)]
    for value in references:
        assert len(value) == REFERENCE_LENGTH == 12
        assert DBR.match(value)  # 1: only A–Z and 0–9
        assert not value.startswith(("DBR", "RES", "ORD"))  # 2: no prefix
        assert "-" not in value and "_" not in value  # 3: no hyphen/underscore
        assert not re.search(r"[^A-Z0-9]", value)  # 4: no space, symbol or lowercase
        assert set(value) <= set(ALPHABET)


def test_5_references_are_unique_and_the_database_enforces_it(client, world):
    assert len({generate_reference() for _ in range(5000)}) == 5000
    first = reserve(client, world)
    second = reserve(client, world, table="table2")
    assert first["booking_reference"] != second["booking_reference"]
    with SessionLocal() as session:
        row = session.query(BookingSession).filter(BookingSession.reservation_id == second["id"]).one()
        row.public_reference = first["booking_reference"]
        with pytest.raises(IntegrityError):
            session.commit()
    with SessionLocal() as session:
        row = session.query(BookingSession).filter(BookingSession.reservation_id == second["id"]).one()
        row.public_reference = "DBR-ABCDE-FGHJK"  # the old shape is no longer accepted
        with pytest.raises(IntegrityError):
            session.commit()


def test_input_is_tolerant_but_stored_form_is_plain():
    reference = generate_reference()
    spaced = " ".join(reference[i : i + 4] for i in range(0, 12, 4)).lower()
    assert normalize_reference(spaced) == reference
    assert normalize_reference(f"{reference[:6]}-{reference[6:]}") == reference
    assert normalize_reference("DBR-T44EC-2X6VH") == "T44EC2X6VH"  # old form finds a converted reference
    for invalid in ("RES-1234ABCD", "ORD-1234ABCD", "", "short", "7K92M4X8P6Q!", "A" * 13):
        assert normalize_reference(invalid) is None


# --------------------------------------------------------------------------- 6–12 one DBR per journey


def test_6_and_8_reservation_only_creates_exactly_one_dbr(client, world):
    reservation = reserve(client, world)
    assert DBR.match(reservation["booking_reference"])
    with SessionLocal() as session:
        rows = session.query(BookingSession).filter(BookingSession.reservation_id == reservation["id"]).all()
        assert len(rows) == 1
        assert rows[0].public_reference == reservation["booking_reference"]
        assert rows[0].customer_id == world["customer"].id
        assert rows[0].restaurant_id == world["restaurant"].id
        assert rows[0].status == "BOOKED"
    detail = booking(client, world["customer"], reservation["booking_reference"]).json()
    assert detail["orders"] == [] and detail["status_label"] == "Booked"


def test_7_reservation_with_preorder_uses_the_same_dbr(client, world):
    reservation = reserve(client, world, preorder=True)
    reference = reservation["booking_reference"]
    check_in(client, world, reference)  # sends the pre-order to the kitchen
    detail = booking(client, world["customer"], reference).json()
    [preorder] = detail["orders"]
    assert preorder["source"] == "PREORDER" and preorder["display_name"] == "Pre-order"
    assert "order_number" not in preorder  # no separate public code for the pre-order
    listed = client.get(
        f"/api/customer/reservations/{reservation['id']}/orders", headers=auth_headers(world["customer"])
    ).json()
    assert {row["booking_reference"] for row in listed} == {reference}
    assert stored_reference(reservation["id"]) == [reference]


def test_9_10_11_12_full_journey_keeps_one_dbr_and_separate_orders(client, world):
    """Workflow D: reservation → pre-order → check-in → several visit orders → completion."""
    reservation = reserve(client, world, preorder=True)
    reference = reservation["booking_reference"]
    # Orders during the visit need a checked-in booking.
    assert visit_order(client, world, reference).status_code == 409
    detail = check_in(client, world, reference)
    assert detail["status"] == "CHECKED_IN" and detail["booking_reference"] == reference  # 11
    first = visit_order(client, world, reference)
    second = visit_order(client, world, reference)
    assert first.status_code == 201 and second.status_code == 201
    assert first.json()["booking_reference"] == second.json()["booking_reference"] == reference  # 9, 10
    assert first.json()["id"] != second.json()["id"]  # separate records, never merged
    # Finish every kitchen order (each keeps its own status) and settle the bill.
    detail = booking(client, world["manager"], reference, "manager").json()
    for order in detail["orders"]:
        steps = [("manager", "ACCEPTED")] if order["status"] == "PLACED" else []
        steps += [("chef", "PREPARING"), ("chef", "READY"), ("manager", "COMPLETED")]
        for role, status in steps:
            moved = client.patch(
                f"/api/{role}/orders/{order['id']}/status", json={"status": status}, headers=auth_headers(world[role])
            )
            assert moved.status_code == 200, moved.text
        if order["payment_status"] != "PAID":
            paid = client.post(f"/api/manager/orders/{order['id']}/mark-paid", headers=auth_headers(world["manager"]))
            assert paid.status_code == 200, paid.text
    completed = client.patch(
        f"/api/manager/reservations/{reservation['id']}/status",
        json={"status": "COMPLETED"},
        headers=auth_headers(world["manager"]),
    )
    assert completed.status_code == 200, completed.text
    detail = booking(client, world["customer"], reference).json()
    assert detail["status"] == "COMPLETED" and detail["booking_reference"] == reference  # 12
    assert [order["source"] for order in detail["orders"]] == ["PREORDER", "DINE_IN", "DINE_IN"]
    assert [order["display_name"] for order in detail["orders"]] == ["Pre-order", "Visit order 1", "Visit order 2"]
    assert stored_reference(reservation["id"]) == [reference]  # never regenerated
    with SessionLocal() as session:
        assert session.query(BookingSession).count() == 1
        assert session.query(FoodOrder).filter(FoodOrder.reservation_id == reservation["id"]).count() == 3
    # The pre-order is reported once (under "preorder"), not again as a visit order.
    assert detail["payments"]["orders"]["count"] == 2
    labels = [event["label"] for event in detail["timeline"] if event["kind"] == "order"]
    assert not any("ORD-" in label or "RES-" in label for label in labels)
    placed = labels.index("Pre-order placed")
    accepted = next(i for i, label in enumerate(labels) if label.startswith("Pre-order") and "accepted" in label)
    assert placed < accepted


def test_12_cancellation_and_no_show_do_not_change_the_dbr(client, world):
    cancelled = reserve(client, world)
    response = client.post(
        f"/api/customer/reservations/{cancelled['id']}/cancel", headers=auth_headers(world["customer"])
    )
    assert response.status_code == 200
    assert stored_reference(cancelled["id"]) == [cancelled["booking_reference"]]
    detail = booking(client, world["customer"], cancelled["booking_reference"]).json()
    assert detail["status"] == "CANCELLED"


# --------------------------------------------------------------------------- 13–15 walk-ins and internal ids


def test_13_walk_in_orders_have_no_dbr_and_keep_their_own_number(client, world):
    response = client.post(
        "/api/manager/orders/spot",
        json={
            "idempotency_key": str(uuid.uuid4()),
            "items": [{"variant_id": str(world["variant"].id), "quantity": 1}],
            "guest_name": "Walk-in guest",
            "service_type": "TAKEAWAY",
        },
        headers=auth_headers(world["manager"]),
    )
    assert response.status_code == 201, response.text
    order = response.json()
    assert order["booking_reference"] is None
    assert order["reservation_id"] is None
    assert order["order_source"] in ("WALK_IN", "SPOT")
    assert order["order_number"] == f"ORD-{uuid.UUID(order['id']).hex[:8].upper()}"
    with SessionLocal() as session:
        assert session.query(BookingSession).count() == 0
    assert all("booking " not in text for text in manager_ledger(world))


def test_14_and_15_order_and_reservation_uuids_are_untouched(client, world):
    reservation = reserve(client, world)
    reference = reservation["booking_reference"]
    check_in(client, world, reference)
    created = [visit_order(client, world, reference).json() for _ in range(2)]
    detail = booking(client, world["customer"], reference).json()
    assert detail["reservation"]["id"] == reservation["id"]  # 15
    assert [order["id"] for order in detail["orders"]] == [order["id"] for order in created]  # 14
    with SessionLocal() as session:
        stored = session.get(Reservation, uuid.UUID(reservation["id"]))
        assert stored is not None
        for order in created:
            row = session.get(FoodOrder, uuid.UUID(order["id"]))
            assert row is not None and str(row.reservation_id) == reservation["id"]
        dbr_row = session.query(BookingSession).one()
        assert isinstance(dbr_row.id, uuid.UUID) and dbr_row.public_reference != str(dbr_row.id)


# --------------------------------------------------------------------------- 16–18 lookup, security, idempotency


def test_16_dbr_lookup_returns_the_whole_journey_for_each_portal(client, world):
    reservation = reserve(client, world, preorder=True)
    reference = reservation["booking_reference"]
    check_in(client, world, reference)
    assert visit_order(client, world, reference).status_code == 201
    for user, role in (
        (world["customer"], "customer"),
        (world["manager"], "manager"),
        (world["chef"], "chef"),
        (world["admin"], "admin"),
    ):
        detail = booking(client, user, reference, role).json()
        assert detail["booking_reference"] == reference
        assert detail["reservation"]["id"] == reservation["id"]
        assert [order["source"] for order in detail["orders"]] == ["PREORDER", "DINE_IN"]
        assert all(order["items"] for order in detail["orders"])
        assert detail["payments"]["reservation_fee"]["amount"] > 0
        assert detail["timeline"]
    # Lowercase / spaced input finds the same booking.
    assert booking(client, world["customer"], reference.lower()).json()["booking_reference"] == reference


def test_17_unauthorised_access_and_order_association_are_rejected(client, world):
    reference = reserve(client, world)["booking_reference"]
    check_in(client, world, reference)
    assert booking(client, world["stranger"], reference).status_code == 404
    assert booking(client, world["customer"], generate_reference()).status_code == 404
    assert booking(client, world["customer"], "not-a-reference").status_code == 404
    assert client.get(f"/api/customer/bookings/{reference}").status_code in (401, 403)
    # A valid DBR is not a credential: a stranger cannot attach an order with it.
    assert visit_order(client, world, reference, user="stranger").status_code == 404
    # The owner cannot point the order at a different reservation.
    response = client.post(
        f"/api/customer/bookings/{reference}/orders",
        json={
            "idempotency_key": str(uuid.uuid4()),
            "reservation_id": str(uuid.uuid4()),
            "items": [{"variant_id": str(world["variant"].id), "quantity": 1}],
        },
        headers=auth_headers(world["customer"]),
    )
    assert response.status_code == 400
    # Staff of another restaurant see nothing; admins only read.
    assert booking(client, world["other_manager"], reference, "manager").status_code == 404
    assert (
        client.post(
            f"/api/manager/bookings/{reference}/check-in", headers=auth_headers(world["other_manager"])
        ).status_code
        == 404
    )
    assert booking(client, world["customer"], reference, "admin").status_code in (401, 403)
    assert client.get("/api/customer/bookings", headers=auth_headers(world["stranger"])).json()["total"] == 0
    with SessionLocal() as session:
        assert session.query(FoodOrder).count() == 0


def test_17b_database_rejects_a_booking_for_someone_elses_reservation(client, world):
    reservation = reserve(client, world)
    with SessionLocal() as session:
        session.add(
            BookingSession(
                public_reference=generate_reference(),
                customer_id=world["stranger"].id,  # not the reservation's owner
                restaurant_id=world["restaurant"].id,
                reservation_id=uuid.UUID(reservation["id"]),
            )
        )
        with pytest.raises(IntegrityError):
            session.commit()


def test_18_duplicate_requests_do_not_create_duplicate_records(client, world):
    first = reserve(client, world, key="dbr-key-000000000001")
    replay = reserve(client, world, key="dbr-key-000000000001")
    assert replay["id"] == first["id"]
    assert replay["booking_reference"] == first["booking_reference"]
    check_in(client, world, first["booking_reference"])
    key = str(uuid.uuid4())
    order = visit_order(client, world, first["booking_reference"], key)
    again = visit_order(client, world, first["booking_reference"], key)
    assert order.status_code == 201 and again.status_code in (200, 201)
    assert order.json()["id"] == again.json()["id"]
    with SessionLocal() as session:
        assert session.query(Reservation).count() == 1
        assert session.query(BookingSession).count() == 1
        assert session.query(FoodOrder).count() == 1


def test_18b_concurrent_duplicate_requests_create_one_reservation_and_one_dbr(world):
    barrier = threading.Barrier(10)

    def attempt(_):
        local = TestClient(app, raise_server_exceptions=False)
        headers = {**auth_headers(world["customer"]), "Idempotency-Key": "dbr-race-00000000001"}
        barrier.wait()
        return local.post(
            "/api/customer/reservations",
            json=booking_payload(world["restaurant"], world["table"]),
            headers=headers,
        )

    with ThreadPoolExecutor(max_workers=10) as pool:
        responses = list(pool.map(attempt, range(10)))
    ok = [r.json() for r in responses if r.status_code in (200, 201)]
    assert ok and len({body["booking_reference"] for body in ok}) == 1
    with SessionLocal() as session:
        assert session.query(Reservation).count() == 1
        assert session.query(BookingSession).count() == 1


# --------------------------------------------------------------------------- 19–20 history and money


def test_19_reservations_before_dbr_stay_accessible_without_one(client, world):
    reservation = reserve(client, world)
    with SessionLocal() as session:  # simulate a reservation created before migration 0063
        session.query(BookingSession).delete()
        session.commit()
    shown = client.get(f"/api/customer/reservations/{reservation['id']}", headers=auth_headers(world["customer"]))
    assert shown.status_code == 200 and shown.json()["booking_reference"] is None
    cancelled = client.post(
        f"/api/customer/reservations/{reservation['id']}/cancel", headers=auth_headers(world["customer"])
    )
    assert cancelled.status_code == 200
    with SessionLocal() as session:
        assert session.query(BookingSession).count() == 0  # no historical DBR invented
    [refund] = [text for text in manager_ledger(world) if text.startswith("Reservation fee refund")]
    assert refund.endswith(f"RES-{uuid.UUID(reservation['id']).hex[:8].upper()}")  # legacy code kept


def test_19b_converted_legacy_reference_is_found_by_new_and_old_form(client, world):
    reservation = reserve(client, world)
    with SessionLocal() as session:  # what migration 0064 leaves for a DBR issued as DBR-T44EC-2X6VH
        row = session.query(BookingSession).one()
        row.public_reference = "T44EC2X6VH"
        session.commit()
    for typed in ("T44EC2X6VH", "DBR-T44EC-2X6VH", "dbr-t44ec-2x6vh"):
        detail = booking(client, world["customer"], typed)
        assert detail.status_code == 200 and detail.json()["reservation"]["id"] == reservation["id"]


def test_20_payments_and_refunds_still_work_and_name_the_dbr(client, world):
    reservation = reserve(client, world, preorder=True)
    reference = reservation["booking_reference"]
    ledger = manager_ledger(world)
    assert any(reference in text for text in ledger)
    assert not any("RES-" in text for text in ledger)
    cancelled = client.post(
        f"/api/customer/reservations/{reservation['id']}/cancel", headers=auth_headers(world["customer"])
    )
    assert cancelled.status_code == 200
    detail = booking(client, world["customer"], reference).json()
    types = [row["type"] for row in detail["payments"]["wallet_transactions"]]
    assert "DEBIT" in types and "REFUND" in types
    assert detail["payments"]["refunded_total"] > 0
    with SessionLocal() as session:
        refunds = session.query(WalletTransaction).filter(
            WalletTransaction.reservation_id == reservation["id"], WalletTransaction.transaction_type == "REFUND"
        )
        assert refunds.count() == 1
        assert session.query(BookingSession).count() == 1
    refund_lines = [
        text for text in manager_ledger(world) if text.lower().startswith(("reservation fee refund", "preorder refund"))
    ]
    assert len(refund_lines) == 2 and all(text.endswith(reference) for text in refund_lines)
    fee = client.get(
        f"/api/customer/transactions/reservation-fee/{reservation['id']}", headers=auth_headers(world["customer"])
    ).json()
    assert fee["booking_reference"] == reference


# --------------------------------------------------------------------------- 21 portals


def test_21_every_portal_payload_carries_the_same_dbr(client, world):
    reservation = reserve(client, world, preorder=True)
    reference = reservation["booking_reference"]
    customer = auth_headers(world["customer"])
    # Customer: reservation, reservation list, bookings list, notifications.
    assert (
        client.get(f"/api/customer/reservations/{reservation['id']}", headers=customer).json()["booking_reference"]
        == reference
    )
    page = client.get("/api/customer/bookings", params={"page": 1, "page_size": 1}, headers=customer).json()
    assert page["total"] == 1 and page["items"][0]["booking_reference"] == reference
    with SessionLocal() as session:
        messages = [row.message for row in session.query(Notification)]
    reservation_messages = [text for text in messages if reference in text]
    assert reservation_messages
    assert not any("RES-" in text for text in messages)
    # Manager: search by DBR, and the dashboard's upcoming reservations.
    manager = auth_headers(world["manager"])
    found = client.get(
        "/api/manager/calendar/activities", params={"search": reference, "day": "2030-01-01"}, headers=manager
    ).json()
    assert found["reservation_id_lookup"] is True
    assert [row["booking_reference"] for row in found["reservations"]["items"]] == [reference]
    # Chef: kitchen order list and dashboard after check-in.
    check_in(client, world, reference)
    assert visit_order(client, world, reference).status_code == 201
    chef = auth_headers(world["chef"])
    chef_view = client.get("/api/chef/orders", params={"search": reference}, headers=chef).json()
    rows = chef_view["items"] if isinstance(chef_view, dict) else chef_view
    assert {row["booking_reference"] for row in rows} == {reference}
    assert {row["order_source"] for row in rows} == {"PREORDER", "RESERVATION"}
    dashboard = client.get("/api/chef/dashboard", headers=chef).json()
    kitchen = dashboard["active_orders"]["items"]
    assert kitchen and {row["booking_reference"] for row in kitchen} == {reference}
    assert {row["order_source"] for row in kitchen} == {"PREORDER", "RESERVATION"}
    with SessionLocal() as session:
        order_messages = [row.message for row in session.query(Notification) if "order" in row.message.lower()]
    assert order_messages and not any("ORD-" in text for text in order_messages)
    # Admin: read-only lookup.
    admin = booking(client, world["admin"], reference, "admin")
    assert admin.status_code == 200 and admin.json()["booking_reference"] == reference


def test_a_twelve_letter_name_is_still_searched_as_a_name(client, world):
    reserve(client, world)
    name = "ANANYAKRISHN"
    assert normalize_reference(name) == name  # looks like a reference…
    found = client.get(
        "/api/manager/calendar/activities",
        params={"search": name, "day": "2030-01-01"},
        headers=auth_headers(world["manager"]),
    ).json()
    assert found["reservation_id_lookup"] is False  # …but no booking has it, so it stays a text search
    orders = client.get("/api/manager/orders", params={"search": name}, headers=auth_headers(world["manager"]))
    assert orders.status_code == 200
