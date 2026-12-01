"""Restaurant floor, zone and table management with tenant isolation."""

from __future__ import annotations

from decimal import Decimal

import pytest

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


@pytest.fixture
def owners(db):
    make_user(db, UserRole.ADMIN)
    owner = make_user(db, UserRole.MANAGER)
    other = make_user(db, UserRole.MANAGER)
    return {
        "owner": owner,
        "restaurant": make_restaurant(db, owner),
        "other": other,
        "other_restaurant": make_restaurant(db, other),
    }


def test_floor_zone_table_crud(client, owners):
    headers = auth_headers(owners["owner"])
    floor = client.post(
        "/api/manager/floors",
        json={"floor_number": 1, "floor_name": "  Ground   floor ", "zones": ["Patio"]},
        headers=headers,
    )
    assert floor.status_code == 201, floor.text
    floor_id = floor.json()["id"]
    assert floor.json()["floor_name"] == "Ground floor"
    zone_id = floor.json()["zones"][0]["id"]
    table = client.post(
        "/api/manager/tables",
        json={
            "floor_id": floor_id,
            "zone_id": zone_id,
            "table_number": "A1",
            "capacity": 4,
            "grid_row": 0,
            "grid_col": 0,
        },
        headers=headers,
    )
    assert table.status_code == 201, table.text
    table_id = table.json()["id"]
    assert table.json()["zone_name"] == "Patio"
    updated = client.patch(
        f"/api/manager/tables/{table_id}", json={"capacity": 6, "reservation_fee": "300.00"}, headers=headers
    )
    assert updated.status_code == 200 and updated.json()["capacity"] == 6
    assert client.get("/api/manager/tables", headers=headers).json()[0]["reservation_fee"] == 300.0
    assert client.delete(f"/api/manager/floors/{floor_id}", headers=headers).status_code == 409  # tables remain
    assert client.delete(f"/api/manager/tables/{table_id}", headers=headers).status_code == 200
    assert client.delete(f"/api/manager/tables/{table_id}", headers=headers).status_code == 409
    assert client.delete(f"/api/manager/floors/{floor_id}", headers=headers).status_code == 200


def test_duplicates_are_409(client, owners):
    headers = auth_headers(owners["owner"])
    floor_id = client.post("/api/manager/floors", json={"floor_number": 1, "floor_name": "G"}, headers=headers).json()[
        "id"
    ]
    assert (
        client.post("/api/manager/floors", json={"floor_number": 1, "floor_name": "Dup"}, headers=headers).status_code
        == 409
    )
    body = {"floor_id": floor_id, "table_number": "A1", "capacity": 2, "grid_row": 0, "grid_col": 0}
    assert client.post("/api/manager/tables", json=body, headers=headers).status_code == 201
    assert client.post("/api/manager/tables", json={**body, "grid_col": 1}, headers=headers).status_code == 409
    assert client.post("/api/manager/tables", json={**body, "table_number": "A2"}, headers=headers).status_code == 409


def test_managers_cannot_see_or_change_other_restaurants_floors(client, db, owners):
    floor = make_floor(db, owners["other_restaurant"])
    table = make_table(db, floor, "X1")
    headers = auth_headers(owners["owner"])
    assert client.get(f"/api/manager/floors/{floor.id}", headers=headers).status_code == 404
    assert (
        client.patch(f"/api/manager/floors/{floor.id}", json={"floor_name": "Mine"}, headers=headers).status_code == 404
    )
    assert client.get(f"/api/manager/tables/{table.id}", headers=headers).status_code == 404
    assert client.patch(f"/api/manager/tables/{table.id}", json={"capacity": 9}, headers=headers).status_code == 404
    assert client.delete(f"/api/manager/tables/{table.id}", headers=headers).status_code == 404
    own_floor = make_floor(db, owners["restaurant"])
    own_table = make_table(db, own_floor, "A1")
    assert (
        client.patch(
            f"/api/manager/tables/{own_table.id}", json={"floor_id": str(floor.id)}, headers=headers
        ).status_code
        == 404
    )  # cannot move a table onto another tenant's floor
    assert (
        client.post(
            "/api/manager/tables",
            json={"floor_id": str(floor.id), "table_number": "Z", "capacity": 2, "grid_row": 0, "grid_col": 0},
            headers=headers,
        ).status_code
        == 404
    )


def test_table_with_upcoming_booking_cannot_be_taken_out_of_service(client, db, owners):
    table = make_table(db, make_floor(db, owners["restaurant"]), "A1")
    customer = make_user(db, UserRole.CUSTOMER)
    fund_wallet(db, customer, Decimal("1000.00"))
    assert (
        client.post(
            "/api/customer/reservations",
            json=booking_payload(owners["restaurant"], table),
            headers=auth_headers(customer),
        ).status_code
        == 201
    )
    headers = auth_headers(owners["owner"])
    assert client.delete(f"/api/manager/tables/{table.id}", headers=headers).status_code == 409
    assert (
        client.patch(f"/api/manager/tables/{table.id}", json={"status": "maintenance"}, headers=headers).status_code
        == 409
    )
    assert client.patch(f"/api/manager/tables/{table.id}", json={"capacity": 5}, headers=headers).status_code == 200


def test_customer_floor_view_hides_unapproved_restaurants(client, db, owners):
    from app.models.restaurant import RestaurantStatus

    pending_manager = make_user(db, UserRole.MANAGER)
    pending = make_restaurant(db, pending_manager, status=RestaurantStatus.PENDING)
    assert client.get(f"/api/customer/restaurants/{pending.id}/floors").status_code == 404
    assert client.get(f"/api/customer/restaurants/{owners['restaurant'].id}/floors").status_code == 200


def test_admin_can_view_any_restaurants_floors_and_chef_sees_own(client, db, owners):
    make_floor(db, owners["restaurant"])
    admin = make_user(db, UserRole.ADMIN)
    chef = make_user(db, UserRole.CHEF, manager_id=owners["owner"].id)
    assert (
        len(client.get(f"/api/admin/restaurants/{owners['restaurant'].id}/floors", headers=auth_headers(admin)).json())
        == 1
    )
    assert len(client.get("/api/chef/floors", headers=auth_headers(chef)).json()) == 1
