"""FastAPI application: security headers, origin checks, CORS, background workers and router registration."""

import asyncio
import contextlib
import logging
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from sqlalchemy.exc import IntegrityError
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.gzip import GZipMiddleware

from app.core.config import Settings, settings
from app.middleware import RequestGuardMiddleware
from app.routers import (
    admin_auth_router,
    admin_managers_router,
    admin_restaurants_router,
    chef_auth_router,
    chef_session_router,
    customer_auth_router,
    customer_restaurants_router,
    manager_auth_router,
    manager_staff_router,
    manager_menu_router,
    password_recovery_router,
)
from app.routers.restaurants.dining import (
    admin_router as admin_dining_router,
    chef_router as chef_dining_router,
    customer_router as customer_dining_router,
    manager_router as manager_dining_router,
)
from app.routers.restaurants.reservations import (
    customer_router as customer_reservations_router,
    manager_router as manager_reservations_router,
    manager_calendar_router,
    chef_router as chef_reservations_router,
)
from app.routers.auth.customer_auth import session_router
from app.routers.commerce.wallet import (
    customer_router as customer_wallet_router,
    admin_router as admin_wallet_router,
    manager_router as manager_wallet_router,
    chef_wallet_router,
)
from app.routers.commerce.orders import (
    customer_router as customer_orders_router,
    customer_reservation_orders_router,
    manager_router as manager_orders_router,
    manager_reservation_orders_router,
    chef_router as chef_orders_router,
    chef_reservation_orders_router,
    admin_router as admin_orders_router,
)
from app.routers.commerce.webhooks import router as webhooks_router
from app.routers.commerce.payments import (
    manager_router as manager_payments_router,
    admin_router as admin_payments_router,
    transactions_router as admin_transactions_router,
)
from app.routers.events.realtime import router as realtime_router
from app.routers.events.notifications import router as notifications_router
from app.routers.restaurants.operating_hours import (
    admin_router as admin_operating_hours_router,
    chef_router as chef_operating_hours_router,
    customer_router as customer_operating_hours_router,
    manager_router as manager_operating_hours_router,
)
from app.routers.customer.customer_transactions import router as customer_transactions_router
from app.routers.customer.customer_profile import router as customer_profile_router
from app.routers.customer.customer_settings import router as customer_settings_router
from app.routers.restaurants.reviews import (
    customer_router as customer_reviews_router,
    public_router as public_reviews_router,
    chef_router as chef_reviews_router,
    manager_router as manager_reviews_router,
    admin_router as admin_reviews_router,
)
from app.routers.commerce.revenue import (
    admin_router as admin_revenue_router,
    manager_router as manager_revenue_router,
    chef_router as chef_revenue_router,
)
from app.routers.manager.manager_dashboard import router as manager_dashboard_router
from app.routers.manager.manager_ledger import router as manager_ledger_router
from app.routers.manager.manager_settings import router as manager_settings_router
from app.routers.manager.manager_profile import router as manager_profile_router
from app.routers.chef.chef_dashboard import router as chef_dashboard_router
from app.routers.chef.chef_settings import router as chef_settings_router
from app.routers.chef.chef_profile import router as chef_profile_router
from app.routers.admin.admin_dashboard import router as admin_dashboard_router
from app.routers.admin.admin_ledger import router as admin_ledger_router
from app.routers.admin.admin_profile import router as admin_profile_router
from app.routers.admin.admin_settings import router as admin_settings_router
from app.routers.customer.customer_ai import router as customer_ai_router
from app.routers.manager.manager_ai import router as manager_ai_router
from app.routers.customer.customer_campaigns import (
    customer_router as customer_campaigns_router,
    public_router as public_campaigns_router,
)
from app.routers.manager.manager_campaigns import router as manager_campaigns_router
from app.routers.admin.admin_campaigns import router as admin_campaigns_router
from app.services.ollama_service import ollama_service
from app.services.reservation_expiry import run_expiry_loop
from app.services.table_queue_worker import run_table_queue_loop
from app.routers.restaurants.bookings import (
    admin_router as admin_bookings_router,
    chef_router as chef_bookings_router,
    customer_router as customer_bookings_router,
    manager_router as manager_bookings_router,
)
from app.routers.restaurants.table_queue import (
    customer_router as customer_table_queue_router,
    manager_router as manager_table_queue_router,
    policy_router as manager_seating_policy_router,
)


@asynccontextmanager
async def lifespan(app):
    """Run the reservation-expiry and table-queue background workers for the lifetime of the app.

    With ``CELERY_BEAT_ENABLED=true`` these jobs run on Celery Beat/workers
    instead (``app.core.celery_app``) and the in-process loops stay off.
    """
    tasks = []
    in_process_jobs = not settings.celery_beat_enabled
    if in_process_jobs and settings.reservation_expiry_interval_seconds > 0:
        tasks.append(asyncio.create_task(run_expiry_loop(), name="reservation-hold-expiry"))
    if in_process_jobs and settings.table_queue_interval_seconds > 0:
        tasks.append(asyncio.create_task(run_table_queue_loop(), name="table-queue-promotion"))
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await ollama_service.close()


app = FastAPI(title="DineBook API", version="0.1.0", lifespan=lifespan)


@app.exception_handler(IntegrityError)
async def integrity_error_handler(request: Request, exc: IntegrityError) -> JSONResponse:
    """Turn the database double-booking guard into a user-facing 409; anything else stays a 500."""
    if "ex_reservation_tables_no_overlap" in str(getattr(exc, "orig", exc)):
        return JSONResponse({"detail": "A selected table is no longer available. Choose again."}, status_code=409)
    logging.getLogger(__name__).error(
        "Unhandled integrity error on %s (%s)", request.url.path, type(getattr(exc, "orig", exc)).__name__
    )
    return JSONResponse({"detail": "Internal Server Error"}, status_code=500)


def apply_security_headers(response, request_id: str, duration_ms: float) -> None:
    """Add security, request-id and timing headers to an outgoing response."""
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
        "base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
    )
    response.headers["X-Request-ID"] = request_id
    response.headers["X-Process-Time-Ms"] = f"{duration_ms:.2f}"


@app.middleware("http")
async def security_middleware(request: Request, call_next):
    """Reject untrusted cross-origin writes and apply security headers to every response."""
    started_at = time.perf_counter()
    request_id = getattr(request.state, "request_id", None) or str(uuid.uuid4())
    request.state.request_id = request_id
    method = request.method.upper()
    path = request.url.path

    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            request_size = int(content_length)
        except ValueError:
            response = JSONResponse({"detail": "Invalid Content-Length header."}, status_code=400)
            apply_security_headers(response, request_id, (time.perf_counter() - started_at) * 1000)
            return response
        if request_size < 0:
            response = JSONResponse({"detail": "Invalid Content-Length header."}, status_code=400)
            apply_security_headers(response, request_id, (time.perf_counter() - started_at) * 1000)
            return response
        if request_size > settings.max_request_body_bytes:
            response = JSONResponse({"detail": "Request body is too large."}, status_code=413)
            apply_security_headers(response, request_id, (time.perf_counter() - started_at) * 1000)
            return response

    if method not in {"GET", "HEAD", "OPTIONS", "TRACE"}:
        origin = request.headers.get("origin")
        site = request.headers.get("sec-fetch-site", "").lower()
        trusted_origins = settings.trusted_origins
        if site == "cross-site" or (origin and origin.rstrip("/") not in trusted_origins):
            response = JSONResponse({"detail": "Request origin is not allowed."}, status_code=403)
            apply_security_headers(response, request_id, (time.perf_counter() - started_at) * 1000)
            return response
    elif path.startswith("/api/events/"):
        origin = request.headers.get("origin")
        trusted_origins = settings.trusted_origins
        if origin and origin.rstrip("/") not in trusted_origins:
            response = JSONResponse({"detail": "Request origin is not allowed."}, status_code=403)
            apply_security_headers(response, request_id, (time.perf_counter() - started_at) * 1000)
            return response

    response = await call_next(request)
    apply_security_headers(response, request_id, (time.perf_counter() - started_at) * 1000)
    if path in {app.docs_url, app.swagger_ui_oauth2_redirect_url}:
        # FastAPI's Swagger HTML loads its bundle/styles from jsDelivr and
        # fetches the same-origin OpenAPI schema. Keep the API policy strict.
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; "
            "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
            "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
            "connect-src 'self'; img-src 'self' data: https://fastapi.tiangolo.com; "
            "font-src 'self' data:; "
            "base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
        )
    if path.startswith("/api/"):
        # Public restaurant discovery data is requested repeatedly during
        # navigation. Allow a short private browser cache while keeping all
        # account, order, payment, and manager/admin responses uncached.
        is_public_restaurant_read = method in {"GET", "HEAD"} and (
            path == "/api/customer/restaurants" or path.startswith("/api/customer/restaurants/")
        )
        if is_public_restaurant_read:
            response.headers.setdefault("Cache-Control", "private, max-age=15")
        else:
            response.headers.setdefault("Cache-Control", "no-store")
    return response


# Request headers the frontend may send cross-origin. Every non-safelisted
# header the frontend sets must be listed here, or the browser's preflight is
# answered "400 Disallowed CORS headers" and the real request never leaves it.
# Idempotency-Key: POST /api/customer/reservations (one key per booking attempt).
CORS_ALLOW_HEADERS = ["Content-Type", "Authorization", "Last-Event-ID", "Idempotency-Key"]


def cors_options(config: Settings) -> dict:
    """CORSMiddleware options: explicit frontend origins (never "*"), cookies allowed."""
    return {
        "allow_origins": [
            config.frontend_url,
            *([config.frontend_public_url] if config.frontend_public_url else []),
        ],
        "allow_credentials": True,
        "allow_methods": ["GET", "HEAD", "POST", "PUT", "OPTIONS", "PATCH", "DELETE"],
        "allow_headers": CORS_ALLOW_HEADERS,
        "expose_headers": ["Retry-After", "X-RateLimit-Limit", "X-RateLimit-Remaining", "X-Request-ID"],
    }


app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=5)
app.add_middleware(RequestGuardMiddleware)
app.add_middleware(CORSMiddleware, **cors_options(settings))

app.include_router(customer_auth_router)
app.include_router(password_recovery_router)
app.include_router(customer_restaurants_router)
app.include_router(session_router)
app.include_router(customer_profile_router)
app.include_router(customer_settings_router)
app.include_router(admin_auth_router)
app.include_router(manager_auth_router)
app.include_router(manager_staff_router)
app.include_router(manager_menu_router)
app.include_router(manager_dashboard_router)
app.include_router(manager_ledger_router)
app.include_router(manager_settings_router)
app.include_router(manager_profile_router)
app.include_router(chef_auth_router)
app.include_router(chef_session_router)
app.include_router(chef_dashboard_router)
app.include_router(chef_settings_router)
app.include_router(chef_profile_router)
app.include_router(admin_dashboard_router)
app.include_router(admin_ledger_router)
app.include_router(admin_managers_router)
app.include_router(admin_restaurants_router)
app.include_router(manager_dining_router)
app.include_router(chef_dining_router)
app.include_router(customer_dining_router)
app.include_router(admin_dining_router)
app.include_router(customer_reservations_router)
app.include_router(customer_wallet_router)
app.include_router(customer_transactions_router)
app.include_router(customer_reviews_router)
app.include_router(public_reviews_router)
app.include_router(chef_reviews_router)
app.include_router(manager_reviews_router)
app.include_router(admin_reviews_router)
app.include_router(admin_wallet_router)
app.include_router(manager_wallet_router)
app.include_router(chef_wallet_router)
app.include_router(admin_revenue_router)
app.include_router(manager_revenue_router)
app.include_router(chef_revenue_router)
app.include_router(manager_reservations_router)
app.include_router(customer_table_queue_router)
app.include_router(customer_bookings_router)
app.include_router(manager_bookings_router)
app.include_router(chef_bookings_router)
app.include_router(admin_bookings_router)
app.include_router(manager_table_queue_router)
app.include_router(manager_seating_policy_router)
app.include_router(manager_calendar_router)
app.include_router(chef_reservations_router)
app.include_router(customer_orders_router)
app.include_router(customer_reservation_orders_router)
app.include_router(manager_orders_router)
app.include_router(manager_reservation_orders_router)
app.include_router(chef_orders_router)
app.include_router(chef_reservation_orders_router)
app.include_router(admin_orders_router)
app.include_router(webhooks_router)
app.include_router(manager_payments_router)
app.include_router(admin_payments_router)
app.include_router(admin_transactions_router)
app.include_router(realtime_router)
app.include_router(notifications_router)
app.include_router(customer_operating_hours_router)
app.include_router(manager_operating_hours_router)
app.include_router(chef_operating_hours_router)
app.include_router(public_campaigns_router)
app.include_router(customer_campaigns_router)
app.include_router(manager_campaigns_router)
app.include_router(admin_campaigns_router)
app.include_router(admin_operating_hours_router)
app.include_router(admin_profile_router)
app.include_router(admin_settings_router)
app.include_router(customer_ai_router)
app.include_router(manager_ai_router)


@app.get("/api/health", tags=["health"])
def health_check() -> dict[str, str]:
    """Report that the API process is up (used by load balancers and uptime checks)."""
    return {"status": "ok"}
