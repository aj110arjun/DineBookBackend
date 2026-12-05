# Backend cleanup report

**Date:** 5 December 2026
**Scope:** `DineBookBackend/` (FastAPI). This is pass 2 of the full-stack audit. The frontend and integration results are in `../DineBook/FRONTEND_CLEANUP_REPORT.md` and `../DineBook/FULLSTACK_INTEGRATION_REPORT.md`.

## How this was run

- Source, tests and every Alembic migration were copied from the local working tree, including uncommitted work, into an isolated workspace. Dependencies were installed from `requirements.txt` and `requirements-dev.txt` (Python 3.13).
- A **throwaway local PostgreSQL 16** (`dinebook_test` on `127.0.0.1:55432`, the setup described in `CLAUDE.md`) was migrated to head by the test suite's own fixture. No developer or production database was touched.
- Baseline and post-cleanup runs used the project's own tools: `pytest`, `ruff check`, `ruff format --check`, `mypy app`, `bandit` and `pip-audit`.
- Dead code was found with an AST import graph rooted at `app.main` plus the CLI entry points (`reconcile_commissions`, `customer_ai_maintenance`, `scripts/create_admin`), plus a reference scan of app, test and migration code. `vulture` was run as a cross-check; it mostly flags decorator-registered route handlers, which are false positives.
- Git status and the branch could not be checked: this session has no shell on the machine that holds the repo. Nothing was committed or pushed.

## Results

| Check | Before | After |
| --- | --- | --- |
| `pytest` (real PostgreSQL) | 340 passed, 2 skipped | 340 passed, 2 skipped |
| `ruff check app tests` | pass | pass |
| `ruff format --check .` | pass | pass |
| `mypy app` | 107 errors (legacy debt) | 107 errors, none new |
| `bandit -r app` | no issues | no issues |
| `pip-audit -r requirements.txt` | no known vulnerabilities | — |

`tests/test_manager_dashboard_api.py` could not run in either case: its fixture `tests/fixtures/manager_dashboard_response.json` is missing from the local checkout (see Remaining issues). It was excluded from both runs, so the numbers above compare like with like.

Extra verification: a temporary test called the changed `GET /api/admin/orders/offers` and today's coupon-only rules (customer list returns coupons only, the manager `application_mode` filter, and `AUTOMATIC` rejected with 422). It passed on both the original and the cleaned code and was then deleted.

## Files analysed

All 156 modules under `app/` (main, middleware, core, db, dependencies, models, schemas, routers, services, scripts), 22 test modules plus fixtures, `alembic/env.py` and the 77 migration files (read only), `pyproject.toml`, the requirements files, `.env.example`, `.gitignore` and `CLAUDE.md`.

## Files deleted (1)

| File | Reason |
| --- | --- |
| `app/services/customer_email.py` | `send_customer_notification_email` has no caller in the app, the tests or the migrations. Customer emails are sent through `core.email` and `services/notifications.py`. |

## Files modified (5)

| File | Change |
| --- | --- |
| `app/routers/commerce/orders.py` | **N+1 query fixed** in `GET /api/admin/orders/offers`: the restaurant name was fetched with one query per offer (up to 200 a page); now one `IN` query per page. Same response. |
| `app/routers/commerce/webhooks.py` | Removed the unused alias `verify_razorpay_signature`. Webhook verification is unchanged: it still checks current and previous secrets via `razorpay.webhook_signature_matches_configured_secrets`, and receipt idempotency is untouched. |
| `app/services/seating_allocation.py` | Removed the unused `OUTCOMES` tuple. The outcome constants and labels that are used stay. |
| `app/models/orders.py` | Removed the unused `TERMINAL_ORDER_STATUSES` tuple. It is not a column or a constraint, so no migration is needed. |
| `app/schemas/ai_chat.py` | Removed the unused `AIMessageView` schema and its now-unused import. |

Earlier today, before this pass, `orders.py`, `restaurants/reservations.py` and `services/cart_discounts.py` were also changed to remove automatic offers (coupons only). Those changes were already in the baseline above and are described in `FULLSTACK_INTEGRATION_REPORT.md`.

## Dependencies

**None removed.** Every direct dependency is imported or required by the framework:
- `fastapi`, `uvicorn` (plus `uvloop`, `httptools`, `watchfiles`, `websockets` and `PyYAML` from its standard extras), `sqlalchemy`, `psycopg`, `alembic` (plus `Mako`).
- `pydantic` and `pydantic-settings`, `email-validator` (plus `dnspython`), `python-multipart` (uploads).
- `pwdlib` and `argon2-cffi` (password hashing), `httpx` (Ollama and Google), `cloudinary`, `qrcode` and `pillow` (passes).

The remaining entries are pinned transitive dependencies of these (`anyio`, `h11`, `certifi` and so on). `pip-audit` reports no known vulnerabilities.

## Security review

No issues requiring a change:
- No raw SQL built from strings. Queries use the SQLAlchemy expression API; `text()` appears only in fixed index and constraint definitions.
- The auth cookie is `HttpOnly` and `SameSite=Lax`, with `Secure` from `AUTH_COOKIE_SECURE`. JWTs carry issuer, audience and expiry checks, and sessions issued before a password change are rejected.
- CORS lists explicit frontend origins (never `*`). Non-GET requests from untrusted origins get a 403.
- Razorpay webhooks: HMAC-SHA256 with constant-time comparison, current and previous secret, 1 MB body cap, idempotent receipts.
- Rate limits cover login, password reset, AI and payment routes. Uploads are capped by `MAX_IMAGE_UPLOAD_SIZE_MB`.
- No `print`, `breakpoint` or `pdb` in app code outside the CLIs. No tokens, passwords or signatures are logged.

## Business logic preserved

The following were not changed: reservation booking and holds, the state machine, the overlap exclusion constraint, matrix seating and smart allocation, the table queue, pre-orders, walk-in and kitchen order flows, wallets, commission, Razorpay checkout and webhooks, auth for all four roles, notifications and SSE, campaigns, coupons, AI support, and ledgers. All migrations, models, columns and constraints were left as they are.

## Remaining issues and recommendations (not executed)

1. **Missing test fixture.** `tests/fixtures/manager_dashboard_response.json` is allow-listed in `.gitignore` but absent from the working tree, so `test_manager_dashboard_api.py` fails to load. Restore it from git (`git checkout -- tests/fixtures/manager_dashboard_response.json`) or regenerate it.
2. **Blocking calls in `async` routes.** `register_manager` (`routers/auth/manager_auth.py`) and `upload_food_image` (`routers/manager/manager_menu.py`) are `async def` but use the synchronous SQLAlchemy session. Each database call blocks the event loop for every user while it runs. Fix: read the upload with `await file.read()`, then do the database work in a sync helper via `run_in_threadpool`, or turn the routes into plain `def`. Not changed here because `register_manager` is a 460-line flow with no direct test.
3. **Database default for `food_order_offers.application_mode`** is still `'AUTOMATIC'` (`server_default`). The API now always writes `COUPON`, so this only matters for rows inserted outside the API. Changing it needs a new migration. If you also want the legacy automatic rows marked inactive (not deleted, since past orders reference them), that should be a separate, reviewed migration.
4. **mypy debt:** 107 errors in 23 legacy files, as already tracked in `pyproject.toml`.
5. **Loops that query per item:** 49 sites were found. They were reviewed and are bounded (a single reservation's items, a page of notifications, one restaurant's offers), so they were left alone. The commission reconciliation in `commerce/revenue.py` loads every `PlatformCommission` key into memory on each run; fine now, but it should become a keyed query as volume grows.
6. **Stale bytecode on disk.** `app/__pycache__/seed_demo…pyc`, `app/services/__pycache__/google_calender…pyc` and the old flat-router `.pyc` files in `app/routers/__pycache__/` belong to modules that no longer exist. They are git-ignored and harmless; `find app tests -name __pycache__ -type d -exec rm -rf {} +` clears them.
7. **Endpoints with no frontend caller** are listed in `FULLSTACK_INTEGRATION_REPORT.md`. None were removed. The `/api/manager/staff/members` and `/api/manager/floors/tables` routes look like older duplicates; check the access logs before deciding.
