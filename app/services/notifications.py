"""Create notifications and realtime events for order, reservation and wallet changes."""

import uuid
from urllib.parse import urlsplit

from decimal import Decimal
from sqlalchemy.orm import Session

from app.models.notifications import (
    Notification,
    NotificationCategory,
    NotificationChannel,
    NotificationPreference,
    NotificationPriority,
    NotificationType,
)
from app.models.realtime import RealtimeEvent
from app.models.restaurant import Restaurant
from app.models.user import User, UserRole
from app.models.wallet import WalletTransaction, WalletTransactionType
from app.services.customer_settings import customer_notification_allowed
from app.services.manager_settings import manager_notification_allowed
from app.services.chef_settings import chef_notification_allowed
from app.services.admin_settings import admin_notification_allowed
from app.services.booking_reference import customer_reference, order_code

ALLOWED_CATEGORIES = frozenset(category.value for category in NotificationCategory)
MANDATORY_TYPES = frozenset(
    {
        NotificationType.PAYMENT_FAILED.value,
        NotificationType.PAYMENT_SUCCESS.value,
        NotificationType.WALLET_TOPUP_SUCCESS.value,
        NotificationType.WALLET_TOPUP_FAILED.value,
        NotificationType.RESTAURANT_SUSPENDED.value,
        NotificationType.SYSTEM_INCIDENT.value,
        NotificationType.RESERVATION_REMINDER.value,
        NotificationType.REVIEW_MODERATED.value,
        NotificationType.WALLET_TRANSACTION.value,
        NotificationType.WALLET_CREDIT_ISSUED.value,
    }
)
ALLOWED_ACTIONS = {
    "/customer/profile/orders",
    "/customer/profile/reservations",
    "/customer/profile/wallet",
    "/customer/profile/reviews",
    "/customer/profile/table-queue",
    "/manager/table-queue",
    "/manager/orders",
    "/manager/reservations",
    "/manager/reviews",
    "/manager/dashboard",
    "/manager/pending",
    "/chef/orders",
    "/admin/reviews",
    "/admin/requests",
    "/manager/revenue",
    "/chef/revenue",
    "/admin/revenue",
}


def _safe_action_url(value: str | None) -> str | None:
    if not value:
        return None
    parsed = urlsplit(value)
    path = parsed.path
    allowed = path in ALLOWED_ACTIONS or (path.startswith("/customer/profile/reservations/") and path.count("/") == 4)
    if parsed.scheme or parsed.netloc or ".." in path.split("/") or not allowed:
        return None
    return value[:500]


def create_notification(
    db: Session,
    recipient: User,
    *,
    notification_type: str,
    category: str,
    title: str,
    message: str,
    restaurant_id: uuid.UUID | None = None,
    entity_type: str | None = None,
    entity_id: uuid.UUID | None = None,
    action_url: str | None = None,
    priority: str = NotificationPriority.NORMAL.value,
    dedupe_key: str | None = None,
    metadata: dict | None = None,
) -> Notification | None:
    """Persist a safe notification and a recipient scoped wake-up in the caller's transaction."""
    category = category.upper()
    if category not in ALLOWED_CATEGORIES:
        raise ValueError("Unsupported notification category")
    action_url = _safe_action_url(action_url)
    if dedupe_key and db.query(Notification.id).filter_by(recipient_id=recipient.id, dedupe_key=dedupe_key).first():
        return None
    if recipient.role == UserRole.CUSTOMER:
        if not customer_notification_allowed(
            db,
            recipient,
            notification_type=notification_type,
            category=category,
            channel=NotificationChannel.IN_APP.value,
            metadata=metadata,
        ):
            return None
    elif recipient.role == UserRole.MANAGER:
        if not manager_notification_allowed(
            db, recipient, notification_type=notification_type, category=category, metadata=metadata
        ):
            return None
    elif recipient.role == UserRole.CHEF:
        if not chef_notification_allowed(
            db, recipient, notification_type=notification_type, category=category, metadata=metadata
        ):
            return None
    elif recipient.role == UserRole.ADMIN:
        if not admin_notification_allowed(
            db,
            recipient,
            notification_type=notification_type,
            category=category,
            metadata=metadata,
        ):
            return None
    else:
        pref = db.query(NotificationPreference).filter_by(user_id=recipient.id, category=category).first()
        if pref is not None and not pref.enabled and notification_type not in MANDATORY_TYPES:
            return None
    item = Notification(
        recipient_id=recipient.id,
        restaurant_id=restaurant_id,
        notification_type=notification_type[:80],
        category=category,
        title=title.strip()[:160],
        message=message.strip()[:2000],
        entity_type=entity_type[:60] if entity_type else None,
        entity_id=entity_id,
        action_url=action_url,
        priority=priority,
        dedupe_key=dedupe_key[:160] if dedupe_key else None,
        metadata_json=metadata or {},
    )
    db.add(item)
    db.flush()
    # Notification wake-ups are strictly user scoped. Restaurant scope here would
    # make the SSE fan-out include the user's notification event for other staff.
    db.add(
        RealtimeEvent(
            user_id=recipient.id,
            event_type="notification.created",
            resource_id=str(item.id),
            data={"notification_id": str(item.id)},
        )
    )
    return item


def status_value(status) -> str:
    """The raw value of a status: ``OrderStatus.ACCEPTED`` -> ``"ACCEPTED"``.

    ``str()`` of a str-Enum member is ``"OrderStatus.ACCEPTED"`` on Python 3.11+,
    which used to leak into notifications as "orderstatus.accepted".
    """
    return str(getattr(status, "value", status))


# Customer- and staff-readable wording for order notifications.
ORDER_STATUS_TEXT = {
    "PLACED": ("Order placed", "Your order {code} has been placed.", "New order {code} was placed."),
    "ACCEPTED": (
        "Order accepted",
        "The restaurant accepted your order {code}.",
        "Order {code} was accepted.",
    ),
    "PREPARING": (
        "Order being prepared",
        "Your order {code} is being prepared.",
        "Order {code} is being prepared.",
    ),
    "READY": ("Order ready", "Your order {code} is ready.", "Order {code} is ready to serve."),
    "SERVED": ("Order served", "Your order {code} has been served. Enjoy!", "Order {code} was served."),
    "COMPLETED": ("Order completed", "Your order {code} is complete.", "Order {code} is complete."),
    "CANCELLED": ("Order cancelled", "Your order {code} was cancelled.", "Order {code} was cancelled."),
    "REJECTED": (
        "Order declined",
        "The restaurant could not accept your order {code}.",
        "Order {code} was declined.",
    ),
}

# Customer- and staff-readable wording for reservation notifications.
RESERVATION_STATUS_TEXT = {
    "PENDING_PAYMENT": (
        "Reservation awaiting payment",
        "Your table is held for {code}. Complete the payment to confirm it.",
        "Reservation {code} is awaiting payment.",
    ),
    "CONFIRMED": ("Reservation confirmed", "Your reservation {code} is confirmed.", "Reservation {code} is confirmed."),
    "SEATED": ("You're seated", "Welcome! You are checked in for reservation {code}.", "Guests for {code} are seated."),
    "COMPLETED": (
        "Reservation completed",
        "Thanks for dining with us. Reservation {code} is complete.",
        "Reservation {code} is complete.",
    ),
    "CANCELLED": (
        "Reservation cancelled",
        "Your reservation {code} was cancelled.",
        "Reservation {code} was cancelled.",
    ),
    "REJECTED": (
        "Reservation declined",
        "The restaurant could not accept reservation {code}.",
        "Reservation {code} was declined.",
    ),
    "NO_SHOW": (
        "Reservation marked as no-show",
        "Reservation {code} was marked as a no-show.",
        "Reservation {code} was marked as a no-show.",
    ),
    "EXPIRED": (
        "Reservation hold expired",
        "The table hold for {code} expired because payment was not completed.",
        "The hold for reservation {code} expired.",
    ),
}


def _status_text(table: dict, status: str, noun: str) -> tuple[str, str, str]:
    """(title, customer message, staff message) with a readable fallback for unknown statuses."""
    if status in table:
        return table[status]
    readable = status.replace("_", " ").lower()
    return (
        f"{noun} {readable}",
        f"Your {noun.lower()} {{code}} is now {readable}.",
        f"{noun} {{code}} is now {readable}.",
    )


def notify_order_status(db: Session, order, previous_status: str | None = None) -> None:
    """Notify the customer and staff about an order status change."""
    restaurant = db.query(Restaurant).filter_by(id=order.restaurant_id).first()
    customer = db.query(User).filter_by(id=order.customer_id).first()
    status = status_value(order.status)
    # Orders in a reservation journey are named by its DBR; walk-ins keep ORD-….
    code = order_code(order, db)
    if code.startswith("booking "):
        code = f"for {code}"
    title, customer_message, staff_message = _status_text(ORDER_STATUS_TEXT, status, "Order")
    if customer:
        create_notification(
            db,
            customer,
            notification_type=f"order.{status.lower()}",
            category=NotificationCategory.ORDER,
            title=title,
            message=customer_message.format(code=code),
            restaurant_id=order.restaurant_id,
            entity_type="order",
            entity_id=order.id,
            action_url="/customer/profile/orders",
            dedupe_key=f"order:{order.id}:{status}",
        )
    if restaurant:
        recipients = db.query(User).filter(User.id == restaurant.manager_id).all()
        recipients += db.query(User).filter(User.manager_id == restaurant.manager_id, User.role == UserRole.CHEF).all()
        for recipient in recipients:
            create_notification(
                db,
                recipient,
                notification_type=f"order.{status.lower()}",
                category=NotificationCategory.ORDER,
                title=title,
                message=staff_message.format(code=code),
                restaurant_id=order.restaurant_id,
                entity_type="order",
                entity_id=order.id,
                action_url="/chef/orders" if recipient.role == UserRole.CHEF else "/manager/orders",
                dedupe_key=f"order:{order.id}:{status}:staff:{recipient.id}",
            )


def notify_reservation_status(db: Session, reservation) -> None:
    """Notify the customer and staff about a reservation status change."""
    status = status_value(reservation.status)
    code = customer_reference(reservation, db)
    title, customer_message, staff_message = _status_text(RESERVATION_STATUS_TEXT, status, "Reservation")
    customer = db.query(User).filter_by(id=reservation.user_id).first()
    if customer:
        create_notification(
            db,
            customer,
            notification_type=f"reservation.{status.lower()}",
            category=NotificationCategory.RESERVATION,
            title=title,
            message=customer_message.format(code=code),
            restaurant_id=reservation.restaurant_id,
            entity_type="reservation",
            entity_id=reservation.id,
            action_url=f"/customer/profile/reservations/{reservation.id}",
            dedupe_key=f"reservation:{reservation.id}:{status}",
        )
    restaurant = db.query(Restaurant).filter_by(id=reservation.restaurant_id).first()
    manager = db.query(User).filter_by(id=restaurant.manager_id).first() if restaurant else None
    if manager:
        create_notification(
            db,
            manager,
            notification_type=f"reservation.{status.lower()}",
            category=NotificationCategory.RESERVATION,
            title=title,
            message=staff_message.format(code=code),
            restaurant_id=reservation.restaurant_id,
            entity_type="reservation",
            entity_id=reservation.id,
            action_url="/manager/reservations",
            dedupe_key=f"reservation:{reservation.id}:{status}:manager",
        )


def notify_wallet_transaction(
    db: Session,
    transaction: WalletTransaction,
) -> None:
    """Notify a user about a wallet credit or debit."""
    recipient = db.query(User).filter(User.id == transaction.user_id).first()

    if recipient is None:
        return

    # Ensure the transaction has an ID before constructing the notification.
    db.flush()

    action_urls = {
        UserRole.CUSTOMER: "/customer/profile/wallet",
        UserRole.MANAGER: "/manager/revenue",
        UserRole.CHEF: "/chef/revenue",
        UserRole.ADMIN: "/admin/revenue",
    }

    amount = abs(Decimal(transaction.amount))
    is_refund = transaction.transaction_type == WalletTransactionType.REFUND
    is_credit = transaction.transaction_type in {WalletTransactionType.CREDIT, WalletTransactionType.REFUND}
    movement = "credited to" if is_credit else "debited from"
    title = "Wallet refund received" if is_refund else ("Wallet credited" if is_credit else "Wallet debited")
    message = (
        f"₹{amount:,.2f} was refunded to your wallet. {transaction.description}"
        if is_refund
        else f"₹{amount:,.2f} was {movement} your wallet. {transaction.description}"
    )

    create_notification(
        db,
        recipient,
        notification_type=NotificationType.WALLET_TRANSACTION,
        category=NotificationCategory.PAYMENT,
        title=title,
        message=message,
        entity_type="wallet_transaction",
        entity_id=transaction.id,
        action_url=action_urls.get(recipient.role),
        dedupe_key=f"wallet-transaction:{transaction.id}",
        metadata={
            "transaction_id": str(transaction.id),
            "amount": str(transaction.amount),
            "transaction_type": transaction.transaction_type,
        },
    )
