# Architecture

DineBook's backend is a single FastAPI application serving four portals
(customer, manager, chef, platform admin) from one PostgreSQL database.

```
Browser (React SPA) ──HTTPS──▶ Nginx ──▶ Uvicorn workers ──▶ FastAPI app ──▶ PostgreSQL
                                                   │
                                                   ├─▶ Razorpay REST (orders, payments)
Razorpay ──webhook──▶ /api/webhooks/razorpay ──────┤
                                                   ├─▶ SMTP (verification codes, confirmations)
                                                   ├─▶ Cloudinary (images, documents)
                                                   ├─▶ Google OAuth (customer sign-in)
                                                   ├─▶ Ollama (customer/manager AI support)
                                                   └─▶ Redis ──▶ Celery worker(s) ◀── Celery Beat
                                                         (optional; e-mail, reminders, holds, queue, cleanup)
```

## Layers

| Package | Responsibility |
| --- | --- |
| `app/main.py` | App factory: lifespan (expiry worker, Ollama client), middleware, router registration |
| `app/middleware.py` | `RequestGuardMiddleware`: method allow-list, PostgreSQL-backed rate limits, body-size limits, request log, generic 500 |
| `app/core/` | Settings (`config.py`), JWT/password primitives (`security.py`), e-mail, Cloudinary, OTP/phone helpers |
| `app/db/` | Engine (pooled), `SessionLocal`, `get_db()` request dependency, `session_scope()` for background work |
| `app/dependencies/` | Shared FastAPI dependencies; `auth.py` holds the four portal session dependencies |
| `app/models/` | SQLAlchemy 2 typed models, one module per domain |
| `app/schemas/` | Pydantic v2 request/response models |
| `app/routers/<area>/` | HTTP layer, grouped by domain; one module may expose several audience routers |
| `app/services/` | Business logic and integration clients |

Key services:

* `reservation_booking.py` — table locking, holds, payment application,
  cancellation/refund, expiry (see [RESERVATIONS.md](RESERVATIONS.md)).
* `reservation_expiry.py` — periodic hold expiry loop started in the lifespan.
* `razorpay.py` — REST client, Checkout and webhook signature verification,
  paise conversion, payment validation.
* `table_availability.py` — computed table status for a date/time window.
* `restaurant_wallet.py` / `commission.py` — restaurant ledger and platform commission.
* `ollama_service.py` — bounded async client for local inference.

## Request flow and middleware order

Outer → inner: `CORSMiddleware` → `RequestGuardMiddleware` → `GZipMiddleware`
→ `security_middleware` (Content-Length check, Origin/`Sec-Fetch-Site` CSRF
guard for non-GET, security headers, `Cache-Control`) → router.

Each request gets one SQLAlchemy session from `get_db()`; the handler commits
explicitly. `get_db()` rolls back and closes the session on exit.

## Background work

* **Celery (optional, `CELERY_ENABLED`)** — `app/core/celery_app.py` +
  `app/tasks/`. The API enqueues through `app/tasks/dispatch.py` after commit;
  if Celery is off or Redis is unreachable the same work runs in-process.
  Celery Beat (`CELERY_BEAT_ENABLED`) then owns the periodic jobs. See
  [CELERY.md](CELERY.md).
* **Reservation hold expiry** — `run_expiry_loop()` runs in every worker
  (interval `RESERVATION_EXPIRY_INTERVAL_SECONDS`, default 60 s, `0` disables)
  unless Celery Beat owns it. Rows are claimed with `FOR UPDATE SKIP LOCKED`,
  so workers never collide.
* **E-mail after commit** — confirmation e-mails are dispatched as FastAPI
  background tasks after the response (`dispatch_reservation_confirmation`):
  a Celery task when enabled, otherwise sent in-process with their own session.
* **Realtime** — the DB-backed SSE stream (`/api/events/stream`) polls
  `realtime_events`; events are written in the same transaction as the change.
* Anything that must survive a restart is driven from the database (holds,
  capacity events, `confirmation_email_sent_at`, receipts); the Celery queue
  only speeds it up, and periodic sweeps recover a lost task.

## Known structural debt

* Several router modules are large (`reservations.py`, `orders.py`,
  `manager_auth.py`); new logic goes to services, existing logic moves out
  incrementally with re-exports left behind.
* `reservations.py` still imports helpers from `routers/commerce/orders.py`
  (preorder → kitchen order). Moving those helpers into a service removes the
  last router-to-router dependency on the booking path.
