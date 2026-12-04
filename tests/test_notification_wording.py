"""Status notifications use readable wording, never raw enum text such as "orderstatus.accepted"."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from app.models.notifications import Notification
from app.models.orders import OrderStatus
from app.models.reservation import ReservationStatus
from app.models.user import UserRole
from app.services.notifications import notify_order_status, notify_reservation_status
from tests.factories import make_restaurant, make_user


@pytest.fixture
def people(db):
    manager = make_user(db, UserRole.MANAGER)
    restaurant = make_restaurant(db, manager)
    chef = make_user(db, UserRole.CHEF, manager_id=manager.id)
    customer = make_user(db, UserRole.CUSTOMER)
    return manager, restaurant, chef, customer


def texts(db, user):
    return [(n.title, n.message) for n in db.query(Notification).filter(Notification.recipient_id == user.id)]


@pytest.mark.parametrize("status", list(OrderStatus))
def test_order_notifications_are_readable(db, people, status):
    manager, restaurant, chef, customer = people
    order = SimpleNamespace(id=uuid.uuid4(), restaurant_id=restaurant.id, customer_id=customer.id, status=status)
    notify_order_status(db, order)
    db.commit()
    code = f"ORD-{order.id.hex[:8].upper()}"
    for user in (customer, manager, chef):
        [(title, message)] = texts(db, user)
        combined = f"{title} {message}".lower()
        assert "orderstatus" not in combined and "_" not in combined
        assert code in message
        assert title[0].isupper()


def test_accepted_order_wording(db, people):
    manager, restaurant, chef, customer = people
    order = SimpleNamespace(
        id=uuid.uuid4(), restaurant_id=restaurant.id, customer_id=customer.id, status=OrderStatus.ACCEPTED
    )
    notify_order_status(db, order)
    db.commit()
    code = f"ORD-{order.id.hex[:8].upper()}"
    assert texts(db, customer) == [("Order accepted", f"The restaurant accepted your order {code}.")]
    assert texts(db, manager) == [("Order accepted", f"Order {code} was accepted.")]


@pytest.mark.parametrize("status", list(ReservationStatus))
def test_reservation_notifications_are_readable(db, people, status):
    manager, restaurant, _, customer = people
    reservation = SimpleNamespace(id=uuid.uuid4(), restaurant_id=restaurant.id, user_id=customer.id, status=status)
    notify_reservation_status(db, reservation)
    db.commit()
    code = f"RES-{reservation.id.hex[:8].upper()}"
    for user in (customer, manager):
        [(title, message)] = texts(db, user)
        combined = f"{title} {message}".lower()
        assert "reservationstatus" not in combined and "_" not in combined
        assert code in message
