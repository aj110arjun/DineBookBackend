"""DineBook Booking Reference (DBR) APIs: one view of a reservation journey.

A booking groups the reservation, its pre-order, the orders placed during the
visit, payments/refunds and check-in into one record addressed by its DBR.
Walk-in and spot orders never belong to a booking.

Access (a DBR is a reference, not a credential — every lookup checks who asks
and answers 404 otherwise, so references cannot be probed):

* customer: only their own bookings;
* manager / chef: only bookings of their own restaurant;
* admin: any booking, read-only.

Routers (registered in ``app/main.py``):
``/api/customer/bookings``, ``/api/manager/bookings``, ``/api/chef/bookings``,
``/api/admin/bookings``.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.db.database import get_db
from app.models.booking import BookingSession, BookingStatus
from app.models.orders import FoodOrder, OrderStatus
from app.models.payment_values import PaymentStatus
from app.models.reservation import Reservation
from app.models.restaurant import Restaurant
from app.models.user import User
from app.models.wallet import WalletTransaction, WalletTransactionType
from app.routers.auth.admin_auth import current_admin
from app.routers.auth.chef_auth import current_chef
from app.routers.auth.customer_auth import current_customer
from app.routers.auth.manager_auth import current_manager
from app.routers.commerce.orders import CheckoutInput, create_reserved_order
from app.routers.restaurants.reservations import (
    ManagerReservationStatus,
    manager_update_reservation_status,
    reservation_data,
    reservation_timeline,
    restaurant_for_staff,
)
from app.services.booking_reference import normalize_reference
from app.services.reservation_booking import preorder_order_key

customer_router = APIRouter(prefix="/api/customer/bookings", tags=["bookings"])
manager_router = APIRouter(prefix="/api/manager/bookings", tags=["manager bookings"])
chef_router = APIRouter(prefix="/api/chef/bookings", tags=["chef bookings"])
admin_router = APIRouter(prefix="/api/admin/bookings", tags=["admin bookings"])

NOT_FOUND = "Booking not found."
BOOKING_STATUS_LABELS = {
    BookingStatus.AWAITING_PAYMENT.value: "Awaiting payment",
    BookingStatus.BOOKED.value: "Booked",
    BookingStatus.CHECKED_IN.value: "Checked in",
    BookingStatus.COMPLETED.value: "Visit completed",
    BookingStatus.CANCELLED.value: "Cancelled",
    BookingStatus.NO_SHOW.value: "No-show",
    BookingStatus.EXPIRED.value: "Expired",
}
ORDER_KIND_LABELS = {"PREORDER": "Pre-order", "DINE_IN": "Ordered during visit"}
ORDER_EVENT_LABELS = (
    ("created_at", "PLACED", "placed"),
    ("accepted_at", "ACCEPTED", "accepted by the kitchen"),
    ("preparation_started_at", "PREPARING", "being prepared"),
    ("ready_at", "READY", "ready"),
    ("completed_at", "COMPLETED", "completed"),
)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _money(value) -> float:
    return float(Decimal(value or 0))


def _find(db: Session, reference: str, **scope) -> BookingSession:
    """Resolve a DBR inside the caller's scope; any miss (bad format, other owner) is a 404."""
    canonical = normalize_reference(reference)
    if canonical is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    query = db.query(BookingSession).filter(BookingSession.public_reference == canonical)
    for column, value in scope.items():
        query = query.filter(getattr(BookingSession, column) == value)
    session = query.one_or_none()
    if session is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    return session


def _order_payload(order: FoodOrder, preorder_key: uuid.UUID) -> dict:
    # Same rule as the order API: the kitchen copy of a reservation's pre-order
    # carries the deterministic pre-order key; every other linked order was placed during the visit.
    kind = "PREORDER" if order.idempotency_key == preorder_key else "DINE_IN"
    return {
        # Internal UUID (links and actions). Orders in a journey have no public code
        # of their own: the booking's DBR identifies them all.
        "id": str(order.id),
        "source": kind,
        "source_label": ORDER_KIND_LABELS[kind],
        "status": order.status,
        "service_type": order.service_type,
        "items": order.items,
        "subtotal": _money(order.subtotal),
        "discount_amount": _money(order.discount_amount),
        "tax_amount": _money(order.tax_amount),
        "total": _money(order.total),
        "payment_method": order.payment_method,
        "payment_status": order.payment_status,
        "paid_at": _iso(order.paid_at),
        "created_at": _iso(order.created_at),
        "accepted_at": _iso(order.accepted_at),
        "ready_at": _iso(order.ready_at),
        "completed_at": _iso(order.completed_at),
        "status_reason": order.status_reason,
    }


def booking_detail(db: Session, session: BookingSession, *, for_staff: bool) -> dict:
    """Full booking record with a fixed number of queries (no per-order lookups)."""
    reservation = db.get(Reservation, session.reservation_id)
    restaurant = db.get(Restaurant, session.restaurant_id)
    if reservation is None or restaurant is None:  # FK-guaranteed; defensive for type checkers
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    reservation_payload = reservation_data(
        reservation, db, include_orders=False, audience="staff" if for_staff else "customer"
    )
    preorder_key = preorder_order_key(reservation.id)
    orders = (
        db.query(FoodOrder)
        .filter(FoodOrder.reservation_id == reservation.id, FoodOrder.restaurant_id == session.restaurant_id)
        .order_by(FoodOrder.created_at.asc(), FoodOrder.id)
        .all()
    )
    order_rows = [_order_payload(order, preorder_key) for order in orders]
    visit_number = 0
    for row in order_rows:
        if row["source"] == "PREORDER":
            row["display_name"] = "Pre-order"
        else:
            visit_number += 1
            row["display_name"] = f"Visit order {visit_number}"
    wallet_rows = (
        db.query(WalletTransaction)
        .filter(WalletTransaction.reservation_id == reservation.id, WalletTransaction.user_id == session.customer_id)
        .order_by(WalletTransaction.created_at.asc())
        .all()
    )
    # The pre-order is paid and reported under "preorder"; its kitchen copy is not counted twice.
    active_orders = [
        row
        for row in order_rows
        if row["status"] not in (OrderStatus.CANCELLED, OrderStatus.REJECTED) and row["source"] == "DINE_IN"
    ]
    orders_paid = sum(row["total"] for row in active_orders if row["payment_status"] == PaymentStatus.PAID)
    orders_total = sum(row["total"] for row in active_orders)
    refunds = sum(
        _money(row.amount)
        for row in wallet_rows
        if str(getattr(row.transaction_type, "value", row.transaction_type)) == WalletTransactionType.REFUND.value
    )
    payments = {
        "reservation_fee": {
            "amount": _money(reservation.fee_amount),
            "method": reservation.payment_method,
            "status": reservation.payment_status,
            "paid_at": _iso(reservation.paid_at),
            **({"razorpay_payment_id": reservation.razorpay_payment_id} if for_staff else {}),
        },
        "preorder": (
            {
                "amount": _money(reservation.preorder_total),
                "method": reservation_payload.get("preorder_payment_method"),
                "status": reservation_payload.get("preorder_payment_status"),
                "paid_at": _iso(reservation.preorder_paid_at),
            }
            if reservation.preorder_items
            else None
        ),
        "orders": {
            "count": len(active_orders),
            "total": round(orders_total, 2),
            "paid": round(orders_paid, 2),
            "outstanding": round(orders_total - orders_paid, 2),
        },
        "wallet_transactions": [
            {
                "id": str(row.id),
                "type": str(getattr(row.transaction_type, "value", row.transaction_type)),
                "amount": _money(row.amount),
                "description": row.description,
                "created_at": _iso(row.created_at),
            }
            for row in wallet_rows
        ],
        "refunded_total": round(refunds, 2),
    }
    timeline = [
        {**event, "kind": "reservation"} for event in reservation_timeline(db, reservation, for_staff=for_staff)
    ]
    for row, order in zip(order_rows, orders):
        for rank, (attribute, status, verb) in enumerate(ORDER_EVENT_LABELS):
            when = getattr(order, attribute)
            if when:
                timeline.append(
                    {
                        "_rank": rank,
                        "kind": "order",
                        "status": status,
                        "label": f"{row['display_name']} {verb}",
                        "order_id": row["id"],
                        "at": when.isoformat(),
                    }
                )
        if order.status in (OrderStatus.CANCELLED, OrderStatus.REJECTED):
            timeline.append(
                {
                    "kind": "order",
                    "status": order.status,
                    "label": f"{row['display_name']} "
                    f"{'cancelled' if order.status == OrderStatus.CANCELLED else 'declined'}",
                    "order_id": row["id"],
                    "reason": order.status_reason,
                    "at": order.updated_at.isoformat(),
                }
            )
    # Chronological; events stamped in the same second keep their natural order
    # (an order is placed before it is accepted, prepared, ready, completed).
    timeline.sort(key=lambda event: ((event.get("at") or "")[:19], event.get("_rank", 0)))
    for event in timeline:
        event.pop("_rank", None)
    result = {
        "booking_reference": session.public_reference,
        "status": session.status,
        "status_label": BOOKING_STATUS_LABELS.get(session.status, session.status),
        "created_at": _iso(session.created_at),
        "restaurant": {
            "id": str(restaurant.id),
            "name": restaurant.name,
            "address": getattr(restaurant, "address", None),
        },
        "visit": {
            "status": session.status,
            "checked_in_at": _iso(reservation.checked_in_at),
            "completed_at": _iso(reservation.completed_at),
            "no_show_at": _iso(reservation.no_show_at),
        },
        "reservation": reservation_payload,
        "orders": order_rows,
        "payments": payments,
        "timeline": timeline,
    }
    if for_staff:
        customer = db.get(User, session.customer_id)
        result["customer"] = {
            "id": str(session.customer_id),
            "name": customer.name if customer else None,
            "email": customer.email if customer else None,
        }
    return result


def booking_summaries(db: Session, sessions: list[BookingSession]) -> list[dict]:
    """Card data for booking lists (three queries for any page size)."""
    if not sessions:
        return []
    reservations = {
        row.id: row for row in db.query(Reservation).filter(Reservation.id.in_([s.reservation_id for s in sessions]))
    }
    restaurants = {
        row.id: row for row in db.query(Restaurant).filter(Restaurant.id.in_({s.restaurant_id for s in sessions}))
    }
    order_counts: dict[uuid.UUID | None, int] = {}
    for reservation_id, status in db.query(FoodOrder.reservation_id, FoodOrder.status).filter(
        FoodOrder.reservation_id.in_(list(reservations))
    ):
        if status not in (OrderStatus.CANCELLED, OrderStatus.REJECTED):
            order_counts[reservation_id] = order_counts.get(reservation_id, 0) + 1
    items = []
    for session in sessions:
        reservation = reservations.get(session.reservation_id)
        restaurant = restaurants.get(session.restaurant_id)
        if reservation is None:
            continue
        items.append(
            {
                "booking_reference": session.public_reference,
                "status": session.status,
                "status_label": BOOKING_STATUS_LABELS.get(session.status, session.status),
                "restaurant": {"id": str(session.restaurant_id), "name": restaurant.name if restaurant else None},
                "reservation_id": str(reservation.id),
                "reservation_status": reservation.status,
                "reservation_date": reservation.reservation_date.isoformat(),
                "start_time": reservation.start_time.strftime("%H:%M"),
                "end_time": reservation.end_time.strftime("%H:%M"),
                "number_of_guests": reservation.number_of_guests,
                "has_preorder": bool(reservation.preorder_items),
                "order_count": order_counts.get(reservation.id, 0),
                "payment_status": reservation.payment_status,
                "created_at": _iso(session.created_at),
            }
        )
    return items


# --------------------------------------------------------------------------- customer


@customer_router.get("")
def my_bookings(
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=50),
    customer: User = Depends(current_customer),
    db: Session = Depends(get_db),
) -> dict:
    """List the signed-in customer's bookings, newest first, paginated."""
    query = db.query(BookingSession).filter(BookingSession.customer_id == customer.id)
    total = query.count()
    rows = (
        query.order_by(BookingSession.created_at.desc(), BookingSession.id)
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return {"items": booking_summaries(db, rows), "page": page, "page_size": page_size, "total": total}


@customer_router.get("/{reference}")
def my_booking(reference: str, customer: User = Depends(current_customer), db: Session = Depends(get_db)) -> dict:
    """Return one of the customer's bookings by its booking reference."""
    return booking_detail(db, _find(db, reference, customer_id=customer.id), for_staff=False)


@customer_router.post("/{reference}/orders", status_code=201)
def order_during_visit(
    reference: str,
    payload: CheckoutInput,
    customer: User = Depends(current_customer),
    db: Session = Depends(get_db),
) -> dict:
    """Place a dine-in order on the customer's own checked-in booking.

    The reservation comes from the booking (never from the request), and the
    existing order rules apply: seated reservation, same restaurant, and the
    per-customer idempotency key, so a retried request returns the same order.
    """
    session = _find(db, reference, customer_id=customer.id)
    if payload.reservation_id and payload.reservation_id != session.reservation_id:
        raise HTTPException(status_code=400, detail="The order must belong to this booking's reservation.")
    if payload.restaurant_id and payload.restaurant_id != session.restaurant_id:
        raise HTTPException(status_code=400, detail="The order restaurant must match the booking restaurant.")
    order = create_reserved_order(session.reservation_id, payload, customer, db)
    order["booking_reference"] = session.public_reference
    return order


# --------------------------------------------------------------------------- staff


@manager_router.get("/{reference}")
def manager_booking(reference: str, manager: User = Depends(current_manager), db: Session = Depends(get_db)) -> dict:
    """Look up a booking at the manager's restaurant by its booking reference."""
    restaurant = restaurant_for_staff(manager, db)
    return booking_detail(db, _find(db, reference, restaurant_id=restaurant.id), for_staff=True)


@manager_router.post("/{reference}/check-in")
def manager_check_in(
    reference: str,
    background_tasks: BackgroundTasks,
    manager: User = Depends(current_manager),
    db: Session = Depends(get_db),
) -> dict:
    """Check the guest in (reservation → SEATED) through the existing status workflow."""
    restaurant = restaurant_for_staff(manager, db)
    session = _find(db, reference, restaurant_id=restaurant.id)
    manager_update_reservation_status(
        session.reservation_id,
        ManagerReservationStatus(status="SEATED"),
        background_tasks,
        manager=manager,
        db=db,
    )
    db.expire_all()
    return booking_detail(db, _find(db, reference, restaurant_id=restaurant.id), for_staff=True)


@chef_router.get("/{reference}")
def chef_booking(reference: str, chef: User = Depends(current_chef), db: Session = Depends(get_db)) -> dict:
    """Look up a booking at the chef's restaurant by its booking reference."""
    restaurant = restaurant_for_staff(chef, db)
    return booking_detail(db, _find(db, reference, restaurant_id=restaurant.id), for_staff=True)


@admin_router.get("/{reference}")
def admin_booking(reference: str, admin: User = Depends(current_admin), db: Session = Depends(get_db)) -> dict:
    """Read-only platform oversight of one booking."""
    return booking_detail(db, _find(db, reference), for_staff=True)
