# Database

PostgreSQL (tested on 18) via SQLAlchemy 2 (sync sessions, psycopg 3).

## Conventions

* Typed models (`Mapped[...]`, `mapped_column`), UUID primary keys,
  `DateTime(timezone=True)` in UTC, `str` enums stored as strings or native enums.
* Money is `Numeric(10, 2)` / `Decimal`; convert to `float` only in JSON output.
* Constraints and indexes are named (`uq_<table>_<cols>`, `ix_<table>_<cols>`).
* Soft delete via `deleted_at` on menu entities; partial unique indexes use
  `postgresql_where=text("deleted_at IS NULL")`.
* Notification and realtime event rows are written in the same transaction as
  the change they describe.

## Core booking tables

| Table | Notes |
| --- | --- |
| `restaurants` | `manager_id` → owning manager; `status` (PENDING/APPROVED/SUSPENDED/…) |
| `restaurant_floors` | unique `(restaurant_id, floor_number)` |
| `floor_zones` | case-insensitive unique name per floor |
| `dining_tables` | composite FK `(floor_id, restaurant_id)` keeps a table on its restaurant's floor; unique table number and grid cell per floor; `status` available/reserved/occupied/maintenance/inactive |
| `reservations` | local `reservation_date`/`start_time`/`end_time`, `status`, payment fields, `hold_expires_at`, preorder snapshot (JSON) |
| `reservation_tables` | reservation ↔ table assignment (multi-table bookings); index on `table_id` |
| `wallet_accounts`, `wallet_transactions`, `wallet_topups` | customer/staff wallets; unique `razorpay_order_id` on top-ups |
| `webhook_receipts` | unique provider event id → webhook idempotency |
| `rate_limit_buckets` | unique `(bucket_key, window_start)` counters |
| `promotional_campaigns` | time-boxed campaigns; optional reservation-fee discount; see [../campaigns.md](../campaigns.md) |

## Session handling

* `get_db()` yields one session per request; on an exception it rolls back,
  and it always closes. Handlers commit explicitly.
* `session_scope()` is for background work: commit on success, rollback on error.
* Pool sizing per worker: `DB_POOL_SIZE` (5) + `DB_MAX_OVERFLOW` (10),
  `DB_POOL_RECYCLE_SECONDS` (1800), `DB_POOL_TIMEOUT_SECONDS` (30),
  `pool_pre_ping` on. With *W* Uvicorn workers the API can open up to
  *W* × 15 connections — keep that below PostgreSQL's `max_connections`.
* Lock order (deadlock avoidance): reservation → offers → campaign → tables (by id) →
  wallet → restaurant (ledger). No network I/O while holding row locks.

## Migration guidelines

1. One head: `venv/bin/alembic heads` must print a single revision. New files
   use `00NN_short_description.py` and `down_revision` = current head
   (currently `0061_reservation_overlap_guard`).
2. Never edit or delete a revision that has run anywhere shared; add a new one.
3. Write additive, backwards-compatible steps first (new nullable column,
   backfill, then constraint) so old and new code can run during a deploy.
4. Keep models and migrations in sync: `venv/bin/alembic check` must report
   "No new upgrade operations detected" against a freshly migrated database.
5. Test on a throwaway database: `alembic upgrade head`, `alembic check`, and
   for the new revision `alembic downgrade -1` + `upgrade head`.
6. Production: back up first, apply with the same `DATABASE_URL` as the API,
   before switching traffic to code that needs the new schema.

## Validation performed (2026-12-01, isolated PostgreSQL 18)

* `alembic upgrade head` from empty: OK (70 revisions, single head).
* `alembic check`: initially reported drift on `food_orders.reservation_id`
  (model said `ON DELETE SET NULL`, migrations created `RESTRICT`). The model
  now matches the migrated schema; `alembic check` is clean. No migration added.
* `alembic downgrade base`: **fails** at `85172d83670f` because the head
  revision `3389cfbd9f40`'s downgrade re-adds `google_calender_event_id`
  without its unique constraint, so the next downgrade cannot drop it.
  PostgreSQL rolled the attempt back (transactional DDL). Applied migrations
  are not edited; if downgrades are ever needed, add a corrective revision.

## 0061_reservation_overlap_guard (2026-12-03)

Adds the `ex_reservation_tables_no_overlap` exclusion constraint (+ slot
triggers), `reservations.client_request_key` with a unique per-customer
index, `ix_reservations_open_holds`, `ix_reservation_tables_reservation` and
`ck_reservations_status` (NOT VALID, validated when existing rows allow).
Details and rollout behaviour: [RESERVATIONS.md](RESERVATIONS.md). Validated
on a throwaway PostgreSQL 16: upgrade from `0060` with existing data,
pre-flight refusal on live overlaps (full rollback), `alembic check` clean,
`downgrade -1` + `upgrade head`.

## Proposed migrations (not created — need owner approval)

| Proposal | Why | Notes |
| --- | --- | --- |
| `email_verification_codes.attempts` (int, default 0) | Lock a 6-digit code after ~5 wrong guesses | Additive; code change in verify/reset endpoints |

Existing indexes already cover the other hot paths checked: SSE polling
(`realtime_events (user_id, id)` and `(restaurant_id, id)`), Razorpay lookups
(unique `razorpay_order_id`/`razorpay_payment_id` on reservations and top-ups),
manager day views (`reservations (restaurant_id, reservation_date, status)`).
