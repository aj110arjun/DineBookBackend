"""Admin analytics contract. Monetary values are Decimal strings, never floats."""

from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.manager_dashboard import StatusCount, TrendPoint
from app.services.table_availability import RESTAURANT_TIMEZONE


class AdminPeriodQuery(BaseModel):
    """Query parameters for an admin dashboard reporting period."""

    model_config = ConfigDict(extra="forbid")
    start_date: date | None = None
    end_date: date | None = None
    group_by: Literal["auto", "day", "week", "month", "year"] = "auto"

    @model_validator(mode="after")
    def validate_dates(self):
        if (self.start_date is None) != (self.end_date is None):
            raise ValueError("Provide both start_date and end_date.")
        if self.start_date is None:
            self.end_date = datetime.now(RESTAURANT_TIMEZONE).date()
            self.start_date = self.end_date - timedelta(days=29)
        if not date(2000, 1, 1) <= self.start_date <= self.end_date <= date(2099, 12, 31):
            raise ValueError("Use an ordered date range between 2000 and 2099.")
        days = (self.end_date - self.start_date).days + 1
        if days > 3660 or (self.group_by == "day" and days > 366):
            raise ValueError("Use at most 3660 days, or 366 days for daily charts.")
        return self


class AdminPeriod(BaseModel):
    """The resolved reporting period echoed in admin dashboard responses."""

    start_date: date
    end_date: date
    timezone: str
    group_by: str


class RestaurantQuery(AdminPeriodQuery):
    """Query parameters for the admin restaurant performance table."""

    q: str = Field(default="", max_length=120)
    sort: Literal["gross", "orders", "completed", "reservations", "commission", "outstanding", "name"] = "gross"
    direction: Literal["asc", "desc"] = "desc"
    page: int = Field(default=1, ge=1, le=100000)
    page_size: int = Field(default=10, ge=1, le=100)


class ActivityQuery(AdminPeriodQuery):
    """Query parameters for the admin activity feed."""

    page: int = Field(default=1, ge=1, le=100000)
    page_size: int = Field(default=10, ge=1, le=100)


class KPIs(BaseModel):
    """Headline platform counts for the admin dashboard."""

    restaurants: int
    active_restaurants: int
    pending_approvals: int
    customers: int
    managers: int
    reservations: int
    orders: int
    completed_orders: int
    gross: Decimal
    earned_commission: Decimal
    outstanding_commission: Decimal


class RevenuePoint(BaseModel):
    """Revenue and commission figures for one point on the admin trend chart."""

    date: date
    gross: Decimal = Decimal(0)
    refunds: Decimal = Decimal(0)
    generated: Decimal = Decimal(0)
    reversed: Decimal = Decimal(0)
    collected: Decimal = Decimal(0)
    collection_reversals: Decimal = Decimal(0)
    earned: Decimal = Decimal(0)
    collected_net: Decimal = Decimal(0)
    outstanding: Decimal = Decimal(0)


class RevenueSummary(BaseModel):
    """Revenue and commission totals for the admin dashboard period."""

    gross: Decimal
    refunds: Decimal
    net_transaction_value: Decimal
    generated: Decimal
    reversed: Decimal
    earned: Decimal
    collected: Decimal
    collection_reversals: Decimal
    collected_net: Decimal
    outstanding_start: Decimal
    outstanding_end: Decimal


class RevenueAnalytics(BaseModel):
    """Admin revenue totals and trend."""

    summary: RevenueSummary
    trend: list[RevenuePoint]


class OrderAnalytics(BaseModel):
    """Order counts by outcome for the admin dashboard."""

    total: int
    pending: int
    preparing: int
    completed: int
    cancelled: int
    refunded: int
    statuses: list[StatusCount]
    trend: list[TrendPoint]


class ReservationAnalytics(BaseModel):
    """Reservation counts by outcome for the admin dashboard."""

    total: int
    upcoming: int
    completed: int
    cancelled: int
    no_show: int
    statuses: list[StatusCount]
    trend: list[TrendPoint]


class RegistrationPoint(BaseModel):
    """New customer registrations for one point on the trend chart."""

    date: date
    new: int


class CustomerAnalytics(BaseModel):
    """Customer totals, activity and registration trend for the admin dashboard."""

    total: int
    new: int
    active: int
    repeat: int
    activity_definition: str
    trend: list[RegistrationPoint]


class PaymentChannel(BaseModel):
    """Payment count and amount for one payment method."""

    method: str
    count: int
    amount: Decimal


class PaymentState(BaseModel):
    """Count and amount of payments in one state."""

    count: int
    amount: Decimal


class WalletBalance(BaseModel):
    """Totals of wallet balances for one role."""

    role: str
    accounts: int
    balance: Decimal
    positive_balances: Decimal
    negative_balances: Decimal


class PaymentAnalytics(BaseModel):
    """Payment channel, state and wallet breakdowns for the admin dashboard."""

    channels: list[PaymentChannel]
    pending: PaymentState
    failed: PaymentState
    unledgered_paid: PaymentState
    refunded: Decimal
    wallets: list[WalletBalance]
    commission_receivables: Decimal
    commission_settlements: Decimal
    bank_settlement_amount: Decimal | None = None
    bank_settlement_note: str


class RestaurantPerformance(BaseModel):
    """One restaurant's row in the admin performance table."""

    id: str
    name: str
    manager_name: str
    status: str
    orders: int
    completed: int
    reservations: int
    gross: Decimal
    commission: Decimal
    outstanding: Decimal


class RestaurantPage(BaseModel):
    """A page of restaurant performance rows plus the period leaders."""

    items: list[RestaurantPerformance]
    total: int
    page: int
    page_size: int
    period: AdminPeriod
    leaders: list[RestaurantPerformance]


class ActivityItem(BaseModel):
    """One event in the admin activity feed."""

    id: str
    event_type: str
    title: str
    subject: str | None = None
    occurred_at: datetime


class ActivityPage(BaseModel):
    """A page of the admin activity feed."""

    items: list[ActivityItem]
    total: int
    page: int
    page_size: int


class AdminDashboardResponse(BaseModel):
    """Response body of the admin dashboard overview."""

    admin_name: str
    as_of: datetime
    period: AdminPeriod
    kpis: KPIs
    revenue: RevenueAnalytics
    orders: OrderAnalytics
    reservations: ReservationAnalytics
    customers: CustomerAnalytics
    payments: PaymentAnalytics
    notes: list[str]
