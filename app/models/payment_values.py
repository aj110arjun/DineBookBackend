"""Shared payment, refund and ledger enums used across orders, reservations and wallets."""

from enum import Enum


class PaymentStatus(str, Enum):
    """Payment state of an order, reservation or top-up."""

    PENDING = "PENDING"
    PAID = "PAID"
    FAILED = "FAILED"
    REFUNDED = "REFUNDED"
    CANCELLED = "CANCELLED"


class PaymentMethod(str, Enum):
    """How a payment was made (wallet, Razorpay or pay at desk)."""

    WALLET = "WALLET"
    RAZORPAY = "RAZORPAY"
    PAY_AT_DESK = "PAY_AT_DESK"


class PaymentSource(str, Enum):
    """What a payment was for."""

    RESERVATION_FEE = "RESERVATION_FEE"
    FOOD_ORDER = "FOOD_ORDER"
    PREORDER = "PREORDER"


class TransactionFilterType(str, Enum):
    """Filters available in the customer transaction history."""

    RESERVATION_FEE = "RESERVATION_FEE"
    FOOD_ORDER = "FOOD_ORDER"
    WALLET = "WALLET"


class RefundStatus(str, Enum):
    """State of a refund."""

    NONE = "NONE"
    REFUNDED = "REFUNDED"


class WalletEntryStatus(str, Enum):
    """State of a wallet ledger entry."""

    CREDITED = "CREDITED"
    DEBITED = "DEBITED"
    FAILED = "FAILED"
    REFUNDED = "REFUNDED"


class LedgerEntryType(str, Enum):
    """Type of a wallet ledger entry."""

    COLLECTION = "COLLECTION"
    REFUND = "REFUND"
    SETTLEMENT = "SETTLEMENT"
