"""Razorpay REST client and signature helpers shared by bookings, wallets and webhooks.

All calls go to the fixed ``https://api.razorpay.com/v1`` origin with HTTP basic
auth. Callers pass the user-facing ``detail`` texts so existing API messages stay
unchanged. Never call these functions while holding database row locks.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from fastapi import HTTPException

from app.core.config import reveal, settings

logger = logging.getLogger(__name__)

API_BASE = "https://api.razorpay.com/v1/"
REQUEST_TIMEOUT_SECONDS = 15
_HEX_SHA256 = re.compile(r"[a-fA-F0-9]{64}")


def is_configured() -> bool:
    """Return whether Razorpay credentials are configured."""
    return bool(settings.razorpay_key_id and reveal(settings.razorpay_key_secret))


def to_minor_units(amount: Decimal | int | float | str) -> int:
    """Convert rupees to paise, rounding half-up to the nearest paisa."""
    return int((Decimal(str(amount)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def api_request(
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    *,
    unavailable_detail: str = "Online payments are not configured.",
    failure_detail: str = "The payment provider could not complete this request.",
    unreachable_detail: str | None = None,
) -> dict[str, Any]:
    """Call the Razorpay REST API and return the decoded JSON body.

    Raises ``HTTPException`` 503 when keys are missing and 502 on provider or
    network failure (``unreachable_detail`` overrides the message for network
    errors when given).
    """
    if not is_configured():
        raise HTTPException(status_code=503, detail=unavailable_detail)
    credentials = f"{settings.razorpay_key_id}:{reveal(settings.razorpay_key_secret)}".encode()
    request = Request(  # noqa: S310 - fixed https origin  # nosec B310
        API_BASE + path.lstrip("/"),
        data=json.dumps(body).encode() if body is not None else None,
        method=method,
        headers={
            "Authorization": f"Basic {base64.b64encode(credentials).decode()}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:  # noqa: S310 - fixed https origin  # nosec B310
            return json.loads(response.read())
    except HTTPError as exc:
        logger.warning("Razorpay %s %s failed with HTTP %s", method, path.split("/")[0], exc.code)
        raise HTTPException(status_code=502, detail=failure_detail) from exc
    except (URLError, TimeoutError, ValueError) as exc:
        logger.warning("Razorpay %s %s unreachable: %s", method, path.split("/")[0], type(exc).__name__)
        raise HTTPException(status_code=502, detail=unreachable_detail or failure_detail) from exc


def checkout_signature_valid(order_id: str, payment_id: str, signature: str) -> bool:
    """Verify the ``razorpay_signature`` returned by Checkout for an order payment."""
    secret = reveal(settings.razorpay_key_secret)
    if not secret:
        return False
    expected = hmac.new(secret.encode(), f"{order_id}|{payment_id}".encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def webhook_signature_valid(body: bytes, signature: str, secret: str | None) -> bool:
    """Verify an ``X-Razorpay-Signature`` header against one webhook secret."""
    if not secret or not _HEX_SHA256.fullmatch(signature or ""):
        return False
    expected = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature.lower())


def webhook_signature_matches_configured_secrets(body: bytes, signature: str) -> bool:
    """Accept the current or the previous (rotation) webhook secret."""
    return any(
        webhook_signature_valid(body, signature, reveal(secret))
        for secret in (settings.razorpay_webhook_secret, settings.razorpay_webhook_previous_secret)
    )


def payment_matches(payment: dict[str, Any], *, order_id: str, amount: Decimal) -> bool:
    """Return True when a fetched payment is captured, INR and for the expected order/amount."""
    return (
        payment.get("order_id") == order_id
        and payment.get("amount") == to_minor_units(amount)
        and payment.get("currency") == "INR"
        and payment.get("status") == "captured"
    )
