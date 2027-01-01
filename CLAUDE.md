# DineBook Backend — Claude Code guide

FastAPI API serving four portals (customer, manager, chef, platform admin) for restaurant discovery, table reservations, preorders/food orders, wallets, payments (Razorpay), reviews, notifications and AI support (Ollama). Frontend lives in the sibling repo `../DineBook`.

## Stack
- Python 3.12+, FastAPI, Pydantic v2 + pydantic-settings, Uvicorn
- PostgreSQL via SQLAlchemy 2.x (sync `Session`, `psycopg` 3 driver), Alembic migrations
- Auth: argon2 password hashing (`pwdlib`), self-signed JWT in an HTTP-only cookie, Google OAuth (customers only)
- Integrations: SMTP email, media storage (images/documents): AWS S3 via boto3, or Cloudinary when `DEBUG=true`, Razorpay (payments + webhooks), Ollama (`httpx.AsyncClient`) for customer/manager AI
- Optional Celery + Redis background tasks (`CELERY_ENABLED`, default off → in-process); no WebSockets: realtime is DB-backed SSE (`/api/events/stream`). See `docs/engineering/CELERY.md`

## Commands (run from this directory)
```bash
venv/bin/python -m uvicorn app.main:app --reload     # API on :8000, docs at /docs
venv/bin/celery -A app.core.celery_app.celery_app worker -l info -Q default,email   # needs Redis + CELERY_ENABLED=true
venv/bin/celery -A app.core.celery_app.celery_app beat -l info                      # ONE instance only
venv/bin/alembic current                             # read-only
venv/bin/alembic upgrade head                        # LOCAL DB ONLY
venv/bin/alembic revision -m "describe change"       # new migration
TEST_DATABASE_URL=postgresql+psycopg://dinebook_test@127.0.0.1:55432/dinebook_test venv/bin/python -m pytest   # tests (see Testing)
venv/bin/ruff check app tests && venv/bin/ruff format --check . && venv/bin/mypy app && venv/bin/bandit -c pyproject.toml -r app
```
The virtualenv is `venv/` (git-ignored). Starting the API does **not** create tables — schema is migration-driven.

## Layout
```
app/
  main.py          # FastAPI app, security-header/origin middleware, CORS, router registration, /api/health
  middleware.py    # RequestGuardMiddleware: per-IP DB-backed rate limiting + request log
  core/            # config.py (Settings from .env), security.py (hash/JWT), email, storage (facade) + s3 / cloudinary backends, otp, phone
  db/database.py   # engine, SessionLocal, Base, get_db() dependency
  models/          # SQLAlchemy models, one module per domain
  schemas/         # Pydantic request/response models
  routers/<area>/  # auth, admin, manager, chef, customer, restaurants, commerce, events
  services/        # business logic called by routers
  tasks/           # Celery tasks; enqueue only via tasks/dispatch.py, after commit
  scripts/         # create_admin.py
alembic/versions/  # migrations
docs/              # per-feature notes (read the relevant one before changing that feature)
```
Every new router must be imported and `app.include_router(...)`'d in `app/main.py`.

## API conventions
- All routes live under `/api/...`, prefixed by portal: `/api/customer/...`, `/api/manager/...`, `/api/chef/...`, `/api/admin/...`, auth under `/api/auth/...`, webhooks at `/api/webhooks/razorpay`.
- One module often exposes several routers by audience (`customer_router`, `manager_router`, `chef_router`, `admin_router`, `public_router`) — follow that pattern rather than mixing audiences in one router.
- Declare `response_model=` with a schema from `app/schemas/`; parse partial updates with `payload.model_dump(exclude_unset=True)`.
- Keep routers thin where a service exists (see `routers/manager/manager_settings.py` → `services/manager_settings.py`).
- Allowed methods: GET/HEAD/POST/PUT/PATCH/DELETE. Non-GET requests from untrusted origins are rejected with 403 by `security_middleware` — trusted origins are `FRONTEND_URL` and `FRONTEND_PUBLIC_URL`.
- `/api/*` responses default to `Cache-Control: no-store`; only public `/api/customer/restaurants*` GETs get a short private cache.

## Auth & authorization
- Session cookie: `dinebook_access_token` (HTTP-only, `secure` from `AUTH_COOKIE_SECURE`). JWT created/validated in `app/core/security.py` (issuer/audience/expiry from settings); `session_is_current()` invalidates tokens issued before a password change.
- Roles: `UserRole` = `CUSTOMER | CHEF | MANAGER | ADMIN` (`app/models/user.py`); account state via `AccountStatus`.
- Use the portal dependency, never hand-roll token parsing: `current_customer`, `current_manager`, `current_chef`, `require_admin`/`current_admin`, defined in `app/dependencies/auth.py` and re-exported from the old `routers/auth/*_auth.py` modules (overrides work on either path).
- Reservation rules (table locks, holds, payment application, refunds, expiry) live in `app/services/reservation_booking.py`; allowed status transitions in `app/services/reservation_state.py` (use `transition()`); Razorpay calls/signatures in `app/services/razorpay.py`. The `ex_reservation_tables_no_overlap` constraint is the database backstop against double booking. See `docs/engineering/RESERVATIONS.md`.
- Always scope queries to the caller's own restaurant/resources (managers own one restaurant via `restaurants.manager_id`; chefs are linked staff). Return 404 rather than leaking existence of other tenants' data.
- Google OAuth: `/api/auth/customer/google/login` → callback; state + parent-origin kept in short-lived HTTP-only cookies. Google-auth customers cannot change passwords (403).
- Passwords: validate with `validate_new_password()`, hash with `hash_password()`.

## Database conventions
- Models: SQLAlchemy 2 typed style — `Mapped[...]` + `mapped_column(...)`, UUID primary keys (`UUID(as_uuid=True), default=uuid.uuid4`), `DateTime(timezone=True)` timestamps in UTC, `str, enum.Enum` enums.
- Name constraints/indexes explicitly (`uq_<table>_<cols>`, `ix_<table>_<cols>`) in `__table_args__`.
- Soft delete via `deleted_at` (menu categories/foods/variants); partial unique indexes use `postgresql_where=text("deleted_at IS NULL")`. Filter `deleted_at IS NULL` in reads.
- Money uses `Numeric`/`Decimal`, never float.
- Sessions come from `Depends(get_db)` (`autoflush=False`, `expire_on_commit=False`). Commit explicitly; notification + SSE event rows must be written in the **same transaction** as the business change.
- Migrations: newer files use the `00NN_description.py` scheme (latest numbered: `0061`); some autogenerated hash-named files also exist. There is currently a single head — check `venv/bin/alembic heads` before adding one and keep `down_revision` pointing at the current head. Review autogenerated diffs by hand (`compare_type=True` is on). Never edit a migration that has already run in production; add a new one.

## Error handling
- Raise `HTTPException(status_code, detail="Human readable sentence.")`. Codes in use: 400 bad input, 401 unauthenticated, 403 forbidden, 404 not found / not yours, 409 state conflict, 422 validation, 429 rate-limited, 503 integration not configured/unavailable (e.g. Google, Ollama).
- `detail` strings are shown to users by the frontend (`requestJson` in `../DineBook/src/lib/authApi.js`) — write them as user-facing sentences; never include internal exceptions, SQL or secrets.

## Logging
- Use `logging.getLogger(__name__)`; request logs are written by `RequestGuardMiddleware._write_request_log` with request id, method, route, status, duration. Every response carries `X-Request-ID`.
- Never log tokens, passwords, OTPs, cookies, Razorpay signatures or full payment payloads. `print` is only acceptable in CLI scripts (`reconcile_commissions.py`, `customer_ai_maintenance.py`).

## Testing
- pytest; config in `pyproject.toml`. Database tests need `TEST_DATABASE_URL` pointing at a local throwaway database whose name contains `test` (the suite refuses anything else and never uses `DATABASE_URL`/`.env`). Without it they skip. Setup: `docs/engineering/TESTING.md`.
- Factories in `tests/factories.py`; Razorpay is faked with the `fake_razorpay` fixture.
- `.gitignore` ignores `tests/` except an allow-list; add `!tests/<file>` for every new test file.

## Security rules
- Never read, print or commit `.env`; use `.env.example` for variable names. Settings are defined in `app/core/config.py`.
- Never run `alembic downgrade`, `DROP`, `TRUNCATE`, or bulk `DELETE/UPDATE` against anything except a local dev DB, and never against production without explicit approval.
- Razorpay webhooks must keep signature verification (current + previous secret) and receipt idempotency.
- Keep rate limits (`middleware.rate_limit_for`) when adding auth, payment or AI endpoints.
- Uploads go through `app/core/storage.py` (S3, or Cloudinary when `DEBUG=true`); respect `MAX_IMAGE_UPLOAD_SIZE_MB` and body-size limits. Use `upload_public_file` for images shown to users and `upload_private_file` for documents; never return private keys or URLs, only presign after a restaurant-scoped auth check (`services/restaurant_documents.py`). See `docs/engineering/S3_STORAGE.md`.

## Deployment
- Runs on AWS EC2 behind Nginx (per project owner); reference systemd units (API, Celery worker, Celery Beat, Flower) and Redis settings are in `deploy/` — compare with the live units before changing anything.
- Any deploy needs migrations applied with the same `DATABASE_URL` the API uses. Do **not** deploy, SSH to servers, or change AWS resources without explicit approval.
- Never commit or push without the owner's permission.
