# Backend quality refactor — final report (2026-12-01)

Branch `refactor/backend-quality-audit` (backend repo), worktree
`.claude/worktrees/elated-greider-08df7a/DineBookBackend`, based on
`test/manager-dashboard-contract` (= `main` f1490f9 + dashboard contract tests).
**Nothing is committed or pushed. No production system, database or
environment was touched. No migration was added, edited or applied anywhere
except a throwaway local PostgreSQL 18 cluster (port 55432).**

The audit written before any change is in
[AUDIT-2026-12-01.md](AUDIT-2026-12-01.md); the coding standards in
[CODING_STANDARDS.md](CODING_STANDARDS.md).

## 1. Audit findings and their status

| ID | Sev. | Finding | Status |
| --- | --- | --- | --- |
| BE-C1 | Critical | Payment holds never expired (expiry function never called) | **Fixed** — lifespan worker expires holds every 60 s (`SKIP LOCKED`), releases offer uses, emits events |
| BE-C2 | Critical | Payment after hold lapse confirmed a double booking (verify, webhook, desk confirm) | **Fixed** — late payments re-lock and re-check tables; confirm if free, else refund to wallet + cancel; desk confirm → 409 |
| BE-H1 | High | Booking held all-table locks during the Razorpay HTTP call | **Fixed** — only requested tables locked (id order); provider order created after commit; failure expires the hold |
| BE-H2 | High | Webhook ran sync DB + SMTP on the event loop | **Fixed** — processing in threadpool with its own session; e-mail as background task |
| BE-H3 | High | Unpaid "manual top-up" usable in production with test keys | **Fixed** — always 403 when `APP_ENV` is production |
| BE-H4 | High | 4N+1 queries in reservation lists | **Fixed** — batched serializer (4 queries per list); output verified byte-identical to the old code |
| BE-H5 | High | No tests for auth, bookings, payments, webhooks, concurrency | **Fixed** — 112 new tests on an isolated PostgreSQL |
| BE-M1 | Medium | No DB-level double-booking constraint | **Proposed** (exclusion constraint + rollout plan in RESERVATIONS.md) — needs approval |
| BE-M2 | Medium | `payment.failed` cancels on first failed attempt | **Documented** — product decision needed |
| BE-M3 | Medium | Manager preorder edits break online payment amount | **Documented** |
| BE-M4 | Medium | Tables with upcoming bookings could be deactivated | **Fixed** — 409 on delete / status → inactive/maintenance |
| BE-M5 | Medium | No attempt limit on 6-digit e-mail codes | **Proposed** (migration needed) |
| BE-M6 | Medium | Auth dependencies duplicated in router modules (AUD-006) | **Fixed** — `app/dependencies/auth.py`, old paths re-export |
| BE-M7 | Medium | Razorpay client/signature code duplicated ×4 | **Fixed** — `app/services/razorpay.py` |
| BE-M8 | Medium | Rate limiting needs proxy-header config behind Nginx | **Documented** (DEPLOYMENT.md, AUTH.md) |
| BE-M9 | Medium | Model/migration FK drift on `food_orders.reservation_id` | **Fixed** in model; `alembic check` clean |
| BE-M10 | Medium | certifi / dnspython advisories; no dev requirements | **Fixed** — bumped; `requirements-dev.txt` |
| BE-M11 | Medium | `get_db` no rollback, pool not configurable | **Fixed** |
| BE-M12 | Medium | *(found during validation)* downgrade chain broken below head | **Documented** — applied migrations not edited |
| BE-L1 | Low | Secrets as plain `str` (AUD-007); prod checks outside settings | **Fixed** — `SecretStr`, `model_validator` |
| BE-L2 | Low | Hard-coded timezone ×3, server-local date in chef list | **Fixed** — `RESTAURANT_TIMEZONE` setting |
| BE-L3 | Low | `FOR UPDATE` on read-only endpoints | **Fixed** (manager detail, payment verify pre-check) |
| BE-L4 | Low | time-slots endpoint N+1 (no frontend caller) | Open |
| BE-L5 | Low | Account enumeration via verify/resend 404 and login timing | Open (would change frontend-visible behaviour) |
| BE-L6 | Low | Customer floor view of unapproved restaurants | **Fixed** — 404 |
| BE-L7 | Low | Lint findings (shadowed imports, undefined forward refs, silent `except: pass`) | **Fixed** — ruff clean; silent excepts now log |
| BE-L8 | Low | 121 mypy errors | Partially — strict modules 0; legacy 112 |
| BE-L9 | Low | No deploy/CI config; README references missing seeder | Documented |
| AUD-001 | High | Production CORS missing frontend origin | Configuration only — checklist in DEPLOYMENT.md (not touched) |
| AUD-003 | Medium | Hanging ASGI test harness | That untracked file does not exist in any branch; new suite uses `TestClient` |

## 2. Files

### Added

| File | Reason |
| --- | --- |
| `app/dependencies/__init__.py`, `app/dependencies/auth.py` | Single implementation of the four portal session dependencies |
| `app/services/reservation_booking.py` | Booking rules: table locks, holds, expiry, late payment, cancellation/refund, desk confirmation |
| `app/services/razorpay.py` | One Razorpay REST client, Checkout/webhook signature checks, paise conversion, payment validation |
| `pyproject.toml` | Ruff, mypy, pytest, coverage, Bandit configuration |
| `requirements-dev.txt` | Pinned tooling versions |
| `tests/conftest.py`, `tests/factories.py` | Isolated-DB harness with safety guard, fake Razorpay, builders |
| `tests/test_*.py` (8 files), `tests/fixtures/api_routes.json` | Coverage listed in TESTING.md; route contract snapshot (256 routes) |
| `docs/engineering/*.md` | Audit, standards, architecture, auth, reservations, database, environment, testing, deployment, this report |

### Modified

| File | Change |
| --- | --- |
| `app/core/config.py` | `SecretStr` secrets + `reveal()`, production checks as validator, pool/timezone/hold settings, `trusted_origins` |
| `app/core/security.py`, `core/email.py`, `core/cloudinary.py`, `routers/auth/customer_auth.py` | Read secrets via `reveal()` |
| `app/db/database.py` | Configurable pool, rollback in `get_db`, `session_scope()` |
| `app/main.py` | Hold-expiry worker in lifespan; shared trusted-origin set |
| `app/middleware.py` | Dead variable removed |
| `app/routers/auth/{customer,manager,chef,admin}_auth.py` | Dependencies moved out; names re-exported |
| `app/routers/restaurants/reservations.py` | Uses booking service; narrower locks; provider call after commit; late-payment handling; batched serializer; tz fixes; no read locks |
| `app/routers/commerce/webhooks.py` | Threadpool processing, shared signature code, late-capture handling, e-mail after response |
| `app/routers/commerce/wallet.py` | Shared Razorpay client; duplicated verify bodies → `verify_user_topup`; manual top-up production guard |
| `app/routers/restaurants/dining.py` | Out-of-service guard; customer floors require approved restaurant |
| `app/services/reservation_expiry.py` | Rewritten on the service + async loop |
| `app/services/table_availability.py` | `exclude_reservation_id`; timezone from settings |
| `app/models/orders.py` | FK `ondelete` aligned with migrations |
| `app/models/{orders,reservation,customer_settings}.py` | `TYPE_CHECKING` imports for forward references |
| `app/routers/{admin/admin_restaurants,auth/manager_auth,manager/manager_menu}.py` | `except: pass` now logs a warning |
| other small files | unused imports, `noqa`/`nosec` with reasons |
| `requirements.txt` | certifi 2026.10.18, dnspython 2.9.2 |
| `alembic.ini` | `path_separator = os` (silences Alembic deprecation) |
| `.gitignore` | allow-list new tests; ignore coverage/tool caches |
| `.env.example` | new optional variables |
| `README.md` | docs index, quality-check commands, layout, seeder note |
| `CLAUDE.md` (untracked in the main checkout too) | updated auth, testing and command sections |

### Removed

No files removed. Code removed: four duplicated auth implementations,
three duplicated Razorpay request/verify implementations, two duplicated
top-up verify bodies, the dead `from app import db` import.

## 3. Database, concurrency, payment, security and performance changes

* **Concurrency**: requested tables locked in id order, availability re-read
  after the lock; no network I/O under locks anywhere on the booking path.
  Proven on PostgreSQL 18: 8 parallel overlapping bookings → exactly 1 × 201,
  7 × 409 (wallet and Razorpay), plus a deterministic lock-wait test.
  Mutation check: removing the lock lets all 8 Razorpay bookings succeed.
* **Holds**: real expiry (worker), late-payment re-check, refund to wallet if
  the table was taken, provider failure releases the hold.
* **Payments**: one signature/amount validation path; webhook idempotency kept
  (receipt table + unique payment ids); verify no longer holds a row lock
  during the Razorpay call; paise conversion rounds instead of truncating.
* **Security**: production-only guard on test-mode credits; secrets hidden
  from `repr`; startup refuses unsafe production settings (now tested);
  customer floor plans of unapproved restaurants hidden.
* **Performance**: reservation lists 4N+1 → 4 queries; booking locks narrowed
  to the requested tables; webhook off the event loop.

## 4. Check results (final tree)

| Check | Result |
| --- | --- |
| `ruff check app tests` | **All checks passed** (rules E4/E7/E9/F/B/S; baseline 824 findings under the user's default rule set, 37 pyflakes/bugbear correctness findings) |
| `mypy app` | **112 errors in 23 files** (baseline 121). The 6 strict modules (`core.config`, `db.database`, `dependencies.*`, `services.razorpay`, `services.reservation_booking`, `services.reservation_expiry`) have **0** errors. Remaining errors are legacy (`Optional`/Decimal typing) |
| `bandit -c pyproject.toml -r app` | **0 issues** (8 reviewed false positives annotated `# nosec` with reasons) |
| `pip-audit -r requirements.txt` / `-r requirements-dev.txt` | **No known vulnerabilities** (baseline: 4 advisories) |
| `pytest --cov` (isolated PG 18, frontend src present) | **122 passed**, 3 consecutive runs stable; ~11 s. Coverage 44 % line+branch overall; `reservation_booking` 81 %, `dependencies/auth` 98 %, `webhooks` 68 %, `reservations` router 49 % |
| `pytest` without a test DB | 24 passed, 98 skipped; a non-local/non-test URL is refused |
| OpenAPI | **Byte-identical** to the pre-refactor schema (256 method+path pairs) |
| Serializer | Customer/manager list JSON byte-identical between old and new code on the same data |
| App start | `uvicorn app.main:app` starts, `/api/health` 200, unauthenticated `/api/customer/me` 401, expiry worker starts/stops cleanly |

## 5. Migration validation

On the throwaway database only: `alembic upgrade head` from empty OK (single
head `3389cfbd9f40`); `alembic check` reported FK drift → fixed in the model,
now clean; `alembic downgrade base` fails at `85172d83670f` (pre-existing
defect, rolled back by PostgreSQL, documented in DATABASE.md). **No new
migration was needed for the changes made.**

## 6. Behaviour changes the frontend may notice

All paths, methods, request and response schemas are unchanged. Changed
outcomes on edge paths:

* Paying after the 10-minute hold when the table was rebooked: `verify` now
  returns **409** with a wallet-refund message (previously 200 and a double booking).
* If Razorpay order creation fails, the booking row now exists as `EXPIRED`
  (previously rolled back); the response is still 502.
* Deleting a table, or setting it to maintenance/inactive, with upcoming
  bookings → **409**.
* `GET /api/customer/restaurants/{id}/floors` for a non-approved restaurant → 404.
* Webhook-confirmed bookings now also create the standard
  "reservation confirmed" notifications (de-duplicated by key).
* `manual-topup` → 403 in production.

## 7. Remaining debt and recommendations

1. **Approve or decline** the exclusion-constraint migration (RESERVATIONS.md)
   and the code-attempt counter (DATABASE.md).
2. Decide `payment.failed` semantics (retry on same order) and block manager
   preorder edits on Razorpay holds (BE-M2, BE-M3).
3. Set production CORS origins (AUD-001) and Uvicorn `--proxy-headers`.
4. Continue extracting `reservations.py` (calendar, manager actions) and
   `orders.py` into services; remove the reservations → orders router import.
5. Burn down legacy mypy errors module by module, adding each cleaned module
   to the strict list in `pyproject.toml`; then enable Ruff `I`/`UP` in a
   dedicated commit. (`ruff format` has since been applied to the whole
   codebase except applied migrations; every file's syntax tree is unchanged,
   and the suite still passes.)
6. Add CI running the checks in TESTING.md with a PostgreSQL service.
7. Raise coverage of orders, reviews, operating hours and admin routers.
8. Consider adding a corrective migration only if downgrades are ever needed.

## 8. Not done / could not be done safely

* No commit, push, deploy, or production/database access (owner rules).
* No schema change (needs approval); proposals documented instead.
* Not reviewed line by line: `orders.py`, `reviews.py`, admin/manager/chef
  portal routers beyond grep-level checks (stated in the audit).
* AUD-003's hanging test file does not exist in any branch, so it could not be repaired.
