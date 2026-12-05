"""Kitchen-only projections; customer identities and payment data are excluded."""

from datetime import date, datetime
from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field

from app.models.orders import OrderStatus


class KitchenOrderFilter(str, Enum):
    """Filter for the kitchen order queue."""

    ACTIVE = "ACTIVE"
    PLACED = OrderStatus.PLACED.value
    ACCEPTED = OrderStatus.ACCEPTED.value
    PREPARING = OrderStatus.PREPARING.value
    READY = OrderStatus.READY.value


class ChefDashboardQuery(BaseModel):
    """Query parameters for the chef dashboard."""

    period: Literal["today", "last7", "last30"] = "today"
    status: KitchenOrderFilter = KitchenOrderFilter.ACTIVE
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=8, ge=1, le=50)


class KitchenItem(BaseModel):
    """One line of a kitchen order."""

    food_name: str
    variant_name: str | None = None
    quantity: int


class KitchenTable(BaseModel):
    """The table a kitchen order is served at."""

    id: str
    table_number: str
    floor_name: str | None = None


class KitchenOrder(BaseModel):
    """An order as shown in the kitchen queue."""

    id: str
    # Reservation journey orders carry the booking's DBR; walk-in/spot orders have none.
    booking_reference: str | None = None
    order_source: str | None = None  # PREORDER | RESERVATION (during the visit) | SPOT | WALK_IN
    status: str
    service_type: str
    created_at: datetime
    accepted_at: datetime | None
    preparation_started_at: datetime | None
    ready_at: datetime | None
    elapsed_seconds: int
    age_rank: int
    items: list[KitchenItem]
    item_count: int
    tables: list[KitchenTable]
    customer_note: str | None
    allowed_actions: list[str]


class KitchenQueue(BaseModel):
    """A page of the kitchen order queue."""

    items: list[KitchenOrder]
    total: int
    page: int
    page_size: int


class KitchenReservation(BaseModel):
    """An upcoming reservation shown on the kitchen dashboard."""

    id: str
    booking_reference: str | None = None  # DBR; None only for bookings made before DBRs existed
    arrival_at: datetime
    number_of_guests: int
    status: str
    tables: list[KitchenTable]
    preorder_items: list[KitchenItem]


class KitchenSummary(BaseModel):
    """Headline order counts for the kitchen dashboard."""

    today_orders: int
    yesterday_orders: int
    orders_change_percent: float | None
    pending_orders: int
    preparing_orders: int
    ready_orders: int
    completed_orders: int
    average_preparation_minutes: float | None


class VolumePoint(BaseModel):
    """Order volume for one day."""

    date: str
    total: int


class KitchenStatusCount(BaseModel):
    """Number of kitchen orders in one status."""

    status: str
    count: int


class PreparationPoint(BaseModel):
    """Average preparation time for one day."""

    date: date
    prepared_orders: int
    measured_orders: int
    average_minutes: float | None


class KitchenPerformance(BaseModel):
    """Preparation-time performance and delays for the kitchen dashboard."""

    prepared_today: int
    measured_today: int
    average_preparation_minutes: float | None
    longest_active_seconds: int | None
    delayed_orders: int | None
    delay_threshold_minutes: int | None


class KitchenActivity(BaseModel):
    """One event in the kitchen activity feed."""

    id: str
    order_id: str
    booking_reference: str | None = None
    status: str
    description: str
    occurred_at: datetime


class ChefDashboardResponse(BaseModel):
    """Response body of the chef dashboard."""

    as_of: datetime
    timezone: str
    today: date
    start_date: date
    end_date: date
    group_by: Literal["hour", "day"]
    summary: KitchenSummary
    order_volume: list[VolumePoint]
    status_distribution: list[KitchenStatusCount]
    preparation_performance: list[PreparationPoint]
    active_orders: KitchenQueue
    upcoming_reservations: list[KitchenReservation]
    performance: KitchenPerformance
    recent_activity: list[KitchenActivity]
    notes: list[str]
