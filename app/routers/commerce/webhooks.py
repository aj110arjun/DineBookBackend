"""Razorpay webhook receiver: signature check, idempotent receipts and payment reconciliation."""

import json
import logging
import uuid
from datetime import datetime, timezone
from decimal import Decimal

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request, status
from starlette.concurrency import run_in_threadpool
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import reveal, settings
from app.db.database import SessionLocal
from app.models.notifications import NotificationCategory, NotificationPriority, NotificationType
from app.models.realtime import RealtimeEvent, WebhookReceipt
from app.models.user import User, UserRole
from app.models.payment_values import PaymentMethod, PaymentStatus
from app.models.wallet import WalletAccount, WalletTopUp, WalletTransaction, WalletTransactionType
from app.models.reservation import Reservation, ReservationFulfillmentType, ReservationStatus
from app.services.notifications import create_notification, notify_wallet_transaction
from app.services import razorpay
from app.services.reservation_booking import apply_captured_payment, cancel_reservation_record
from app.tasks.dispatch import dispatch_reservation_confirmation

router = APIRouter(prefix="/api/webhooks", tags=["webhooks"])
logger = logging.getLogger(__name__)
MAX_WEBHOOK_BYTES = 1_048_576


_signature_matches_configured_secrets = razorpay.webhook_signature_matches_configured_secrets


async def _read_bounded_body(request: Request) -> bytes:
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > MAX_WEBHOOK_BYTES:
                raise HTTPException(status_code=413, detail="Webhook payload is too large.")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid content length.") from exc
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_WEBHOOK_BYTES:
            raise HTTPException(status_code=413, detail="Webhook payload is too large.")
        chunks.append(chunk)
    return b"".join(chunks)


@router.post("/razorpay", status_code=status.HTTP_200_OK)
async def razorpay_webhook(request: Request, background_tasks: BackgroundTasks) -> dict[str, str]:
    """Verify a Razorpay webhook signature, store the receipt once and reconcile the payment in the background."""
    if not reveal(settings.razorpay_webhook_secret):
        raise HTTPException(status_code=503, detail="Webhook integration is not configured.")

    body = await _read_bounded_body(request)
    signature = request.headers.get("x-razorpay-signature", "")
    if not _signature_matches_configured_secrets(body, signature):
        raise HTTPException(status_code=401, detail="Webhook signature verification failed.")

    provider_event_id = request.headers.get("x-razorpay-event-id", "").strip()
    if not provider_event_id or len(provider_event_id) > 100:
        raise HTTPException(status_code=400, detail="Webhook event identifier is missing or invalid.")
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail="Webhook payload is malformed.") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("event"), str):
        raise HTTPException(status_code=400, detail="Webhook payload is malformed.")

    # The synchronous database work (row locks, ledger writes) runs in the
    # threadpool so it never blocks the event loop; the confirmation e-mail is
    # enqueued after the response (Celery worker, or in-process when disabled).
    # The e-mail never proves payment: only the verified event above does.
    result, confirmed_reservation_id = await run_in_threadpool(process_razorpay_event, provider_event_id, payload)
    if confirmed_reservation_id is not None:
        background_tasks.add_task(dispatch_reservation_confirmation, confirmed_reservation_id)
    return result


def process_razorpay_event(provider_event_id: str, payload: dict) -> tuple[dict[str, str], uuid.UUID | None]:
    """Apply one verified Razorpay event idempotently in its own transaction.

    Returns the response body and, when a reservation was just confirmed, its id
    so the caller can send the confirmation e-mail after responding.
    """
    with SessionLocal() as db:
        return _process_event(db, provider_event_id, payload)


def _process_event(db: Session, provider_event_id: str, payload: dict) -> tuple[dict[str, str], uuid.UUID | None]:
    event_type = payload["event"][:100]
    if db.query(WebhookReceipt.event_id).filter(WebhookReceipt.event_id == provider_event_id).first():
        return {"status": "duplicate"}, None

    receipt = WebhookReceipt(event_id=provider_event_id, provider="razorpay", event_type=event_type, outcome="IGNORED")
    db.add(receipt)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        if db.query(WebhookReceipt.event_id).filter(WebhookReceipt.event_id == provider_event_id).first():
            return {"status": "duplicate"}, None
        raise HTTPException(status_code=503, detail="Webhook could not be recorded. Please retry.")

    if event_type == "payment.failed":
        try:
            payment_entity = payload["payload"]["payment"]["entity"]
            order_id = payment_entity["order_id"]
            payment_id = payment_entity["id"]
        except (KeyError, TypeError):
            receipt.outcome = "IGNORED"
            db.commit()
            return {"status": "ignored"}, None
        if (
            not isinstance(order_id, str)
            or not order_id
            or len(order_id) > 80
            or not isinstance(payment_id, str)
            or not payment_id
            or len(payment_id) > 80
        ):
            db.rollback()
            raise HTTPException(status_code=400, detail="Failed payment data is invalid.")
        failed_reservation = (
            db.query(Reservation).filter(Reservation.razorpay_order_id == order_id).with_for_update().first()
        )
        if failed_reservation and failed_reservation.payment_status not in {PaymentStatus.PAID, PaymentStatus.REFUNDED}:
            cancel_reservation_record(db, failed_reservation, None, "Reservation payment failed.")
            failed_reservation.payment_status = PaymentStatus.FAILED
            if failed_reservation.preorder_payment_method == PaymentMethod.RAZORPAY:
                failed_reservation.preorder_payment_status = PaymentStatus.FAILED
            customer = db.query(User).filter_by(id=failed_reservation.user_id).first()
            if customer:
                create_notification(
                    db,
                    customer,
                    notification_type=NotificationType.PAYMENT_FAILED,
                    category=NotificationCategory.PAYMENT,
                    title="Reservation payment failed",
                    message="Your reservation payment could not be completed.",
                    restaurant_id=failed_reservation.restaurant_id,
                    entity_type="reservation",
                    entity_id=failed_reservation.id,
                    action_url=f"/customer/profile/reservations/{failed_reservation.id}",
                    priority=NotificationPriority.HIGH,
                    dedupe_key=f"payment:reservation:{failed_reservation.id}:failed",
                )
            db.add(
                RealtimeEvent(
                    user_id=failed_reservation.user_id,
                    event_type="payment.status_changed",
                    resource_id=str(failed_reservation.id),
                    data={"status": PaymentStatus.FAILED, "resource_type": "reservation"},
                )
            )
            receipt.outcome = "PROCESSED"
        else:
            failed_topup = (
                db.query(WalletTopUp).filter(WalletTopUp.razorpay_order_id == order_id).with_for_update().first()
            )
            if failed_topup and failed_topup.status != PaymentStatus.PAID:
                failed_topup.status = PaymentStatus.FAILED
                failed_topup.razorpay_payment_id = payment_id
                customer = db.query(User).filter_by(id=failed_topup.user_id).first()
                if customer:
                    wallet_url = (
                        "/customer/profile/wallet"
                        if customer.role.value == UserRole.CUSTOMER
                        else "/manager/revenue"
                        if customer.role.value == UserRole.MANAGER
                        else "/chef/revenue"
                        if customer.role.value == UserRole.CHEF
                        else "/admin/revenue"
                    )
                    create_notification(
                        db,
                        customer,
                        notification_type=NotificationType.WALLET_TOPUP_FAILED,
                        category=NotificationCategory.PAYMENT,
                        title="Wallet top-up failed",
                        message="Your wallet could not be topped up. Please try again.",
                        entity_type="wallet_topup",
                        entity_id=failed_topup.id,
                        action_url=wallet_url,
                        priority=NotificationPriority.HIGH,
                        dedupe_key=f"wallet-topup:{failed_topup.id}:failed",
                    )
                db.add(
                    RealtimeEvent(
                        user_id=failed_topup.user_id,
                        event_type="payment.status_changed",
                        resource_id=str(failed_topup.id),
                        data={"status": PaymentStatus.FAILED, "resource_type": "wallet_topup"},
                    )
                )
                receipt.outcome = "PROCESSED"
            else:
                receipt.outcome = "IGNORED"
        try:
            db.commit()
        except Exception:
            db.rollback()
            logger.exception("Razorpay failed-payment event processing failed for event %s", provider_event_id)
            raise HTTPException(status_code=503, detail="Webhook processing failed. Please retry.")
        return {"status": "processed" if receipt.outcome == "PROCESSED" else "ignored"}, None

    if event_type != "payment.captured":
        receipt.outcome = "IGNORED"
        db.commit()
        return {"status": "ignored"}, None

    try:
        payment_entity = payload["payload"]["payment"]["entity"]
        order_id = payment_entity["order_id"]
        payment_id = payment_entity["id"]
        amount = payment_entity["amount"]
        currency = payment_entity["currency"]
        payment_status = payment_entity["status"]
    except (KeyError, TypeError) as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail="Captured payment data is malformed.") from exc

    if (
        not isinstance(order_id, str)
        or not order_id
        or len(order_id) > 80
        or not isinstance(payment_id, str)
        or not payment_id
        or len(payment_id) > 80
        or not isinstance(amount, int)
        or isinstance(amount, bool)
        or currency != "INR"
        or payment_status != "captured"
    ):
        db.rollback()
        raise HTTPException(status_code=400, detail="Captured payment data is invalid.")

    topup = db.query(WalletTopUp).filter(WalletTopUp.razorpay_order_id == order_id).with_for_update().first()
    if topup is None:
        reservation = db.query(Reservation).filter(Reservation.razorpay_order_id == order_id).with_for_update().first()
        if reservation is None:
            # A valid event for an unrelated Razorpay order is acknowledged but not applied.
            receipt.outcome = "IGNORED"
            db.commit()
            return {"status": "ignored"}, None
        expected_amount = Decimal(reservation.fee_amount)
        if (
            reservation.fulfillment_type == ReservationFulfillmentType.PREORDER
            and reservation.preorder_payment_method == PaymentMethod.RAZORPAY
        ):
            expected_amount += Decimal(reservation.preorder_total)
        if amount != int(expected_amount * 100):
            db.rollback()
            logger.warning("Razorpay captured event amount mismatch for event %s", provider_event_id)
            raise HTTPException(status_code=400, detail="Captured payment does not match the reservation.")
        already_captured = reservation.payment_status == PaymentStatus.PAID or (
            reservation.payment_status == PaymentStatus.REFUNDED and reservation.razorpay_payment_id == payment_id
        )
        if not already_captured:
            if reservation.status not in (ReservationStatus.PENDING_PAYMENT, ReservationStatus.EXPIRED):
                receipt.outcome = "REVIEW"
                db.commit()
                return {"status": "review_required"}, None
            # Confirms within the hold; after it, only if the tables are still free,
            # otherwise refunds the captured amount to the customer's wallet.
            outcome = apply_captured_payment(db, reservation, payment_id, actor=None)
            db.add(
                RealtimeEvent(
                    user_id=reservation.user_id,
                    restaurant_id=reservation.restaurant_id,
                    event_type="payment.status_changed",
                    resource_id=str(reservation.id),
                    data={
                        "status": PaymentStatus.PAID if outcome == "confirmed" else PaymentStatus.REFUNDED,
                        "resource_type": "reservation",
                    },
                )
            )
            customer = db.query(User).filter_by(id=reservation.user_id).first()
            if customer and outcome == "confirmed":
                create_notification(
                    db,
                    customer,
                    notification_type=NotificationType.PAYMENT_SUCCESS,
                    category=NotificationCategory.PAYMENT,
                    title="Reservation payment successful",
                    message="Your reservation payment was received.",
                    restaurant_id=reservation.restaurant_id,
                    entity_type="reservation",
                    entity_id=reservation.id,
                    action_url=f"/customer/profile/reservations/{reservation.id}",
                    dedupe_key=f"payment:reservation:{reservation.id}:paid",
                )
            receipt.outcome = "PROCESSED"
        else:
            receipt.outcome = "DUPLICATE_PAYMENT"
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            logger.info("Razorpay event %s was already applied", provider_event_id)
            return {"status": "duplicate"}, None
        except Exception:
            db.rollback()
            logger.exception("Razorpay event processing failed for event %s", provider_event_id)
            raise HTTPException(status_code=503, detail="Webhook processing failed. Please retry.")
        if reservation.status == ReservationStatus.CONFIRMED and reservation.payment_status == PaymentStatus.PAID:
            return {"status": "processed"}, reservation.id
        return {"status": "processed"}, None

    expected_amount = int(Decimal(topup.amount) * 100)
    if amount != expected_amount:
        db.rollback()
        logger.warning("Razorpay captured event amount mismatch for event %s", provider_event_id)
        raise HTTPException(status_code=400, detail="Captured payment does not match the pending top-up.")

    if topup.status != PaymentStatus.PAID:
        # Serialize first-wallet creation and concurrent top-ups for one user.
        db.query(User.id).filter(User.id == topup.user_id).with_for_update().first()
        account = db.query(WalletAccount).filter(WalletAccount.user_id == topup.user_id).with_for_update().first()
        if account is None:
            account = WalletAccount(user_id=topup.user_id, balance=Decimal("0.00"))
            db.add(account)
            db.flush()
        account.balance = Decimal(account.balance) + Decimal(topup.amount)
        topup.status = PaymentStatus.PAID
        topup.razorpay_payment_id = payment_id
        topup.paid_at = datetime.now(timezone.utc)
        wallet_transaction = WalletTransaction(
            user_id=topup.user_id,
            amount=topup.amount,
            transaction_type=WalletTransactionType.CREDIT,
            description="Wallet top-up",
            reference=payment_id,
        )
        db.add(wallet_transaction)
        notify_wallet_transaction(db, wallet_transaction)
        db.add(
            RealtimeEvent(
                user_id=topup.user_id,
                event_type="payment.status_changed",
                resource_id=str(topup.id),
                data={"status": PaymentStatus.PAID, "resource_type": "wallet_topup"},
            )
        )
        receipt.outcome = "PROCESSED"
    else:
        receipt.outcome = "DUPLICATE_PAYMENT"

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        # Unique payment ID / concurrent delivery already applied this payment.
        logger.info("Razorpay event %s was already applied", provider_event_id)
        return {"status": "duplicate"}, None
    except Exception:
        db.rollback()
        logger.exception("Razorpay event processing failed for event %s", provider_event_id)
        raise HTTPException(status_code=503, detail="Webhook processing failed. Please retry.")

    return {"status": "processed"}, None
