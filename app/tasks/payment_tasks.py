"""Payment reconciliation (read-only).

Detects Razorpay orders whose payment was **captured at Razorpay** while the
DineBook reservation never recorded it (for example a webhook that never
arrived and a customer who closed the tab). It changes no payment, wallet or
reservation state: confirmation stays with the signed Checkout verify endpoint
and the signature-checked webhook. Findings are logged and raised to platform
admins as a ``system.incident`` notification for manual review.

Disabled unless ``PAYMENT_RECONCILIATION_ENABLED=true``.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import HTTPException

from app.core.celery_app import celery_app
from app.models.notifications import NotificationCategory, NotificationPriority, NotificationType
from app.models.payment_values import PaymentMethod, PaymentStatus
from app.models.reservation import Reservation
from app.models.user import AccountStatus, User, UserRole
from app.services import razorpay
from app.services.booking_reference import customer_reference
from app.services.notifications import create_notification
from app.tasks.base import claim_once, single_run, task_session

logger = logging.getLogger("app.tasks")

# Expired holds old enough for any webhook retry to have arrived, young enough to act on.
MIN_AGE = timedelta(minutes=15)
MAX_AGE = timedelta(hours=6)
BATCH = 25
CHECKED_TTL_SECONDS = 7 * 24 * 3600


@celery_app.task(name="dinebook.payments.reconcile_expired_razorpay_holds", soft_time_limit=300, time_limit=330)
def reconcile_expired_razorpay_holds() -> dict[str, int]:
    """Compare recently lapsed Razorpay holds with Razorpay's own record of the order."""
    if not razorpay.is_configured():
        return {"checked": 0, "mismatches": 0}
    now = datetime.now(timezone.utc)
    checked = mismatches = 0
    with single_run("reconcile-expired-razorpay-holds", ttl_seconds=400) as acquired:
        if not acquired:
            return {"checked": 0, "mismatches": 0}
        with task_session() as db:
            candidates = [
                (row.id, row.razorpay_order_id)
                for row in db.query(Reservation.id, Reservation.razorpay_order_id)
                .filter(
                    Reservation.payment_method == PaymentMethod.RAZORPAY,
                    Reservation.razorpay_order_id.is_not(None),
                    Reservation.payment_status.not_in([PaymentStatus.PAID, PaymentStatus.REFUNDED]),
                    Reservation.hold_expires_at.is_not(None),
                    Reservation.hold_expires_at <= now - MIN_AGE,
                    Reservation.hold_expires_at >= now - MAX_AGE,
                )
                .order_by(Reservation.hold_expires_at)
                .limit(BATCH * 4)
                .all()
            ]
        # No database transaction or row lock is open while Razorpay is called.
        for reservation_id, order_id in candidates:
            if checked >= BATCH:
                break
            if not claim_once(f"payment-reconciled:{reservation_id}", CHECKED_TTL_SECONDS):
                continue
            checked += 1
            try:
                response = razorpay.api_request("GET", f"orders/{order_id}/payments")
            except HTTPException:
                continue  # provider unreachable: logged by the client; checked again next week at most
            if _report_if_captured(reservation_id, order_id, response):
                mismatches += 1
    if mismatches:
        logger.warning("event=payment_reconciliation checked=%s mismatches=%s", checked, mismatches)
    return {"checked": checked, "mismatches": mismatches}


def _report_if_captured(reservation_id: uuid.UUID, order_id: str, response: dict[str, Any]) -> bool:
    from app.routers.restaurants.reservations import online_payment_total

    with task_session() as db:
        item = db.get(Reservation, reservation_id)
        if item is None or item.payment_status in {PaymentStatus.PAID, PaymentStatus.REFUNDED}:
            return False  # applied meanwhile (webhook or verify)
        expected = online_payment_total(item)
        captured = [
            payment
            for payment in (response.get("items") or [])
            if isinstance(payment, dict) and razorpay.payment_matches(payment, order_id=order_id, amount=expected)
        ]
        if not captured:
            return False
        reference = customer_reference(item)
        logger.warning(
            "event=payment_captured_not_applied reservation_id=%s order_id=%s status=%s",
            item.id,
            order_id,
            item.status,
        )
        admins = db.query(User).filter(User.role == UserRole.ADMIN, User.status == AccountStatus.ACTIVE).all()
        for admin in admins:
            create_notification(
                db,
                admin,
                notification_type=NotificationType.SYSTEM_INCIDENT.value,
                category=NotificationCategory.SYSTEM.value,
                title="Captured payment needs review",
                message=(
                    f"Razorpay shows a captured payment for booking {reference} (order {order_id}) "
                    "that DineBook has not applied. Review it in the Razorpay dashboard."
                ),
                restaurant_id=item.restaurant_id,
                entity_type="reservation",
                entity_id=item.id,
                action_url="/admin/revenue",
                priority=NotificationPriority.HIGH.value,
                dedupe_key=f"payment:reservation:{item.id}:unapplied-capture",
            )
        return True
