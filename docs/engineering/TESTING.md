# Testing

## Isolated test database

Database tests need a **throwaway** PostgreSQL database. `tests/conftest.py`
refuses any `TEST_DATABASE_URL` that is not on localhost or whose database name
does not contain `test`, and always overrides `DATABASE_URL`, so `.env` or a
shell variable can never point the suite at a real database. Each test
truncates all application tables first.

A disposable cluster that needs no root access (PostgreSQL server binaries
under `/usr/lib/postgresql/<version>/bin`):

```bash
PGBIN=/usr/lib/postgresql/18/bin
$PGBIN/initdb -D /tmp/dinebook-pg -U dinebook_test --auth=trust
$PGBIN/pg_ctl -D /tmp/dinebook-pg -o "-p 55432 -c unix_socket_directories='' -c listen_addresses=127.0.0.1" -l /tmp/dinebook-pg.log start
psql -h 127.0.0.1 -p 55432 -U dinebook_test -d postgres -c "create database dinebook_test"
export TEST_DATABASE_URL=postgresql+psycopg://dinebook_test@127.0.0.1:55432/dinebook_test
# stop: $PGBIN/pg_ctl -D /tmp/dinebook-pg stop
```

The first database test migrates the database to head with Alembic (so the
suite also validates the migration chain).

## Commands

```bash
venv/bin/python -m pip install -r requirements.txt -r requirements-dev.txt
venv/bin/ruff check app tests                     # lint (config: pyproject.toml)
venv/bin/ruff format --check .                    # formatting
venv/bin/mypy app                                 # types (strict for refactored modules)
venv/bin/bandit -c pyproject.toml -r app          # security lint
venv/bin/pip-audit -r requirements.txt            # dependency advisories
venv/bin/python -m pytest --cov                   # tests + coverage
DINEBOOK_FRONTEND_SRC=../DineBook/src venv/bin/python -m pytest tests/test_frontend_api_contract.py
```

Without `TEST_DATABASE_URL`, database tests are skipped and the contract,
security-setting and AI unit tests still run.

## Suite map

| File | Covers |
| --- | --- |
| `test_auth_roles.py` | login/session/logout for all four roles, tampered tokens, cross-role 401/403, suspended restaurant, password-change revocation, chef temporary password |
| `test_reservations.py` | availability, wallet booking, overlaps, back-to-back, multi-table, capacity, price change, hours, refunds, IDOR, manager transitions, no-show cooldown, list pagination |
| `test_reservation_concurrency.py` | 8 parallel overlapping bookings (wallet and Razorpay) → exactly one succeeds; deterministic lock-wait interleaving |
| `test_reservation_payments.py` | Razorpay checkout, provider failure, signature and amount checks, idempotent verify, hold expiry, late payment confirm/refund, desk confirmation |
| `test_razorpay_webhooks.py` | signature (current + rotation secret), event id, idempotent replay, amount mismatch, late capture refund, top-up credited once, payment.failed |
| `test_seating_layout.py` | floor matrix (empty/multi-floor/missing/duplicate/invalid positions, moves), table map, adjacency graph, knapsack DP vs brute force, ranking, large floors (no DB) |
| `test_table_recommendations.py` | availability recommendations, slot overlap, maintenance, lapsed holds, revalidation 409, concurrent booking of one recommendation, legacy coordinates |
| `test_floors_tables.py` | floor/zone/table CRUD, duplicates, tenant isolation, out-of-service guard, admin/chef views |
| `test_ai_failure.py` | Ollama down, slow, malformed/oversized responses, context budget, friendly API errors |
| `test_security_controls.py` | route contract snapshot, CSRF origin guard, CORS, headers, body limit, method allow-list, production settings, manual top-up guard |
| `test_promotional_campaigns.py` | campaign status/discount maths, validation, admin/manager permissions and tenant isolation, public visibility (active/upcoming/expired, global vs restaurant, suspended), timezone normalisation, booking discount (wallet, Razorpay, full cover, limits, cancellation release, expired/upcoming/foreign codes), quote, concurrent redemption limit |
| `test_booking_engine.py` | DB exclusion constraint (overlap, back-to-back, overnight, status trigger, unknown status), lapsed-hold release, held/available/reserved floor states, hold status + resume checkout (owner-only, expiry margin), release frees table, turnover buffer, Idempotency-Key replay/reuse/concurrent duplicates, 10-customer races (one table, multi-table no partial holds, different tables no contention, single wallet debit) |
| `test_smart_allocation.py` | Table Confirmed / Flexi Seating / Table Queue / Fully Booked outcomes, held tables, queue admission (limit, duplicates, idempotency, leave), promotion after cancellation, unfit-entry skip (+ STRICT), offer expiry/decline/wallet + Razorpay acceptance, 20-thread races (promotion, outbox, last table, flexi limit, queue joins), overlap, turnover buffer, duplicate cancellation, refund failure rollback, manager seating assignment, refresh during offer, queue disabled with entries, manager queue/policy APIs |
| `test_seating_allocation_unit.py` | allocation planner (smallest table, joined groups, flexi limit, held tables), queue order/positions, queue state machine, slot overlap (no DB) |
| `test_reservation_state.py` | lifecycle transition table, manager subset, terminal states, recommendation reasons (no DB) |
| `test_celery_tasks.py` | Celery config/timezone, task registration, Beat schedule + switches, settings validation, e-mail success/retry/backoff/max retries/permanent errors/invalid args, OTP redaction, inline fallback on broker failure (real closed port) and 503 contract, task session commit/rollback/close, hold expiry task, confirmation sent once + retry, recovery sweep, reminder window + once-only, cleanup rules, read-only payment reconciliation (no Redis needed) |
| `test_manager_dashboard_api.py`, `test_frontend_api_contract.py` | existing dashboard contract and frontend path checks |

External services are faked: `fake_razorpay` (conftest) replaces the Razorpay
REST client; SMTP is unconfigured (e-mail tasks fail quietly); Ollama points at
a closed local port or an `httpx.MockTransport`.

## Adding tests

* New test files must be added to the `.gitignore` allow-list (`!tests/<file>`).
* Prefer factories in `tests/factories.py`; authenticate with `auth_headers(user)`.
* `tests/fixtures/api_routes.json` is the route contract; update it only for a
  deliberate API change.
