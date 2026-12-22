"""Manager menu: creating a dish with an image in the same request."""

from __future__ import annotations

import json

import pytest

from app.models.menu import Category, Food
from app.models.user import UserRole
from app.routers.manager import manager_menu
from tests.factories import auth_headers, make_restaurant, make_user

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


@pytest.fixture
def menu(db):
    manager = make_user(db, UserRole.MANAGER)
    restaurant = make_restaurant(db, manager)
    category = Category(restaurant_id=restaurant.id, name="Starters")
    db.add(category)
    db.commit()
    return manager, category


def create_dish(client, manager, category, files=None):
    payload = json.dumps({"category_id": str(category.id), "name": "Paneer Tikka"})
    return client.post("/api/manager/menu/food", data={"payload": payload}, files=files, headers=auth_headers(manager))


def test_create_dish_with_image_stores_and_returns_its_url(client, menu, monkeypatch):
    manager, category = menu
    monkeypatch.setattr(
        manager_menu,
        "upload_file",
        lambda content, folder, resource_type: {"public_id": "dish-1", "secure_url": "https://img.test/dish-1.png"},
    )
    response = create_dish(client, manager, category, files={"image": ("dish.png", PNG, "image/png")})
    assert response.status_code == 201
    assert response.json()["image_url"] == "https://img.test/dish-1.png"
    listing = client.get("/api/manager/menu", headers=auth_headers(manager)).json()
    assert "https://img.test/dish-1.png" in json.dumps(listing)


def test_create_dish_without_image_still_works(client, menu):
    manager, category = menu
    response = create_dish(client, manager, category)
    assert response.status_code == 201
    assert response.json()["image_url"] is None


def test_create_dish_rejects_spoofed_image_without_saving_the_dish(client, db, menu):
    manager, category = menu
    response = create_dish(client, manager, category, files={"image": ("dish.png", b"not an image", "image/png")})
    assert response.status_code == 400
    assert db.query(Food).filter(Food.category_id == category.id).count() == 0
