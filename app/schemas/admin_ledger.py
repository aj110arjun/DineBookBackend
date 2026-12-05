"""Response schemas for the admin platform ledger."""

from datetime import date, datetime
from decimal import Decimal
import uuid

from pydantic import BaseModel

from app.models.payment_values import LedgerEntryType
from app.schemas.manager_ledger import LedgerExportQuery, LedgerQuery  # noqa: F401 - re-exported


class AdminLedgerEntry(BaseModel):
    """One entry in the admin platform ledger."""

    id: str
    occurred_at: datetime
    kind: LedgerEntryType
    restaurant_id: uuid.UUID | None
    restaurant_name: str
    source_type: str
    reference: str
    gross: Decimal
    refunds: Decimal
    earned: Decimal
    collected_net: Decimal
    net: Decimal
    balance: Decimal


class AdminLedgerSummary(BaseModel):
    """Totals for the admin platform ledger period."""

    opening_balance: Decimal
    gross: Decimal
    refunds: Decimal
    generated: Decimal
    reversed: Decimal
    earned: Decimal
    collected: Decimal
    collection_reversals: Decimal
    collected_net: Decimal
    net: Decimal
    closing_balance: Decimal


class AdminLedgerReport(BaseModel):
    """The admin platform ledger report for a period."""

    start_date: date
    end_date: date
    timezone: str = "Asia/Kolkata"
    currency: str = "INR"
    as_of: datetime
    summary: AdminLedgerSummary
    items: list[AdminLedgerEntry]
    total: int
    page: int
    page_size: int
