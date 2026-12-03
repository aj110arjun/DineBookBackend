"""Small builders for database tests. Every helper flushes and commits."""

from __future__ import annotations

import uuid
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import create_access_token, hash_password
from app.dependencies.auth import ACCESS_COOKIE
from app.models.dining import DiningTable, RestaurantFloor
from app.models.restaurant import Restaurant, RestaurantStatus
from app.models.restaurant_hours import RestaurantHours
from app.models.user import AccountStatus, User, UserRole
from app.models.wallet import WalletAccount

PASSWORD = "Test-pass-123"
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_password_hash: str | None = None


def password_hash() -> str:
    global _password_hash
    if _password_hash is None:
        _password_hash = hash_password(PASSWORD)
    return _password_hash


def make_user(
    db: Session, role: UserRole, *, email: str | None = None, manager_id: uuid.UUID | None = None, **overrides
) -> User:
    fields = {
        "name": f"{role.value.title()} User",
        "status": AccountStatus.ACTIVE,
        "is_active": True,
        "email_verified": True,
        **overrides,
    }
    user = User(
        email=email or f"{role.value.lower()}-{uuid.uuid4().hex[:8]}@example.com",
        password_hash=password_hash(),
        role=role,
        manager_id=manager_id,
        **fields,
    )
    db.add(user)
    db.commit()
    return user


def make_restaurant(
    db: Session,
    manager: User,
    *,
    status: RestaurantStatus = RestaurantStatus.APPROVED,
    opens: time = time(10, 0),
    closes: time = time(23, 0),
) -> Restaurant:
    restaurant = Restaurant(
        manager_id=manager.id,
        name=f"Restaurant {uuid.uuid4().hex[:6]}",
        address="1 Test Street",
        city="Kochi",
        state="Kerala",
        status=status,
    )
    db.add(restaurant)
    db.flush()
    for day in WEEKDAYS:
        db.add(
            RestaurantHours(
                restaurant_id=restaurant.id, day_of_week=day, enabled=True, open_time=opens, close_time=closes
            )
        )
    db.commit()
    return restaurant


def make_floor(db: Session, restaurant: Restaurant, number: int = 1) -> RestaurantFloor:
    floor = RestaurantFloor(restaurant_id=restaurant.id, floor_number=number, floor_name=f"Floor {number}")
    db.add(floor)
    db.commit()
    return floor


def make_table(
    db: Session,
    floor: RestaurantFloor,
    number: str = "T1",
    *,
    capacity: int = 4,
    fee: Decimal = Decimal("250.00"),
    row: int | None = None,
    col: int | None = None,
    **overrides,
) -> DiningTable:
    table = DiningTable(
        restaurant_id=floor.restaurant_id,
        floor_id=floor.id,
        table_number=number,
        capacity=capacity,
        reservation_fee=fee,
        grid_row=row,
        grid_col=col,
        **overrides,
    )
    db.add(table)
    db.commit()
    return table


def fund_wallet(db: Session, user: User, amount: Decimal) -> WalletAccount:
    account = db.query(WalletAccount).filter(WalletAccount.user_id == user.id).first()
    if account is None:
        account = WalletAccount(user_id=user.id, balance=amount)
        db.add(account)
    else:
        account.balance = amount
    db.commit()
    return account


def login_cookie(user: User, *, auth_method: str | None = "password") -> dict[str, str]:
    token, _ = create_access_token(str(user.id), auth_method=auth_method)
    return {ACCESS_COOKIE: token}


def future_day(days: int = 3) -> date:
    return (datetime.now(settings.restaurant_tz) + timedelta(days=days)).date()


def booking_payload(
    restaurant: Restaurant,
    table: DiningTable,
    *,
    day: date | None = None,
    start: str = "19:00",
    guests: int = 2,
    method: str = "WALLET",
    **extra,
) -> dict:
    return {
        "restaurant_id": str(restaurant.id),
        "reservation_date": (day or future_day()).isoformat(),
        "start_time": start,
        "number_of_guests": guests,
        "table_ids": [str(table.id)],
        "payment_method": method,
        **extra,
    }


def auth_headers(user: User, *, auth_method: str | None = "password") -> dict[str, str]:
    token, _ = create_access_token(str(user.id), auth_method=auth_method)
    return {"Cookie": f"{ACCESS_COOKIE}={token}"}
