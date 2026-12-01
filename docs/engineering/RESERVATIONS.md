# Reservation lifecycle

## States

```
                 wallet / desk-confirm                    manager          manager
  (create) ──────────────────────────────▶ CONFIRMED ──────────▶ SEATED ─────────▶ COMPLETED
     │                                      │   │  ▲
     │ Razorpay                              │   │  └── payment verified / webhook (tables still free)
     ▼                                      │   └────▶ NO_SHOW (manager)
  PENDING_PAYMENT ──hold lapses──▶ EXPIRED   │
     │   │                           │       └────▶ CANCELLED (customer, manager)
     │   └─ manager ─▶ REJECTED      └─ late payment: CONFIRMED if tables free,
     └─ customer/manager cancel, payment.failed ─▶ CANCELLED     else CANCELLED + wallet refund
```

Blocking statuses (hold tables): `CONFIRMED`, `SEATED`, and `PENDING_PAYMENT`
while `hold_expires_at` is in the future.

| Transition | Who | Endpoint |
| --- | --- | --- |
| create → CONFIRMED (wallet) / PENDING_PAYMENT (Razorpay) | customer | `POST /api/customer/reservations` |
| PENDING_PAYMENT/EXPIRED → CONFIRMED | customer, Razorpay | `POST …/{id}/payment/verify`, `POST /api/webhooks/razorpay` |
| PENDING_PAYMENT → CONFIRMED (desk) | manager | `POST /api/manager/reservations/{id}/confirm-payment` |
| PENDING_PAYMENT → REJECTED | manager | `PATCH /api/manager/reservations/{id}/status` |
| CONFIRMED → SEATED → COMPLETED, CONFIRMED → NO_SHOW | manager | `PATCH …/status` |
| PENDING_PAYMENT/CONFIRMED → CANCELLED | customer, manager | `POST …/{id}/cancel` |
| PENDING_PAYMENT → EXPIRED | expiry worker | — |

## Time and timezone

* All restaurants use `RESTAURANT_TIMEZONE` (default `Asia/Kolkata`).
  `reservation_date`, `start_time`, `end_time` are **local** wall-clock values;
  timestamps (`created_at`, `hold_expires_at`, `paid_at`, …) are UTC.
* Bookings must be for a future local date, start on a 30-minute boundary of
  an operating period, last 30–720 minutes (default 90) and end inside it.
* Overlap is half-open: a booking ending at 20:30 does not conflict with one
  starting at 20:30. Bookings crossing midnight are compared on a
  date+time axis (`table_statuses`).

## Pricing

Server-side only: first hour = sum of table `reservation_fee`; each started
extra hour = sum of `extra_hour_fee`. If the client sends
`expected_fee_amount` and it differs, the API returns 409 so the user can
review the new price. Preorders are priced from current menu variants, with
the best automatic offer or a coupon (row-locked), then tax.

## Multi-table bookings

`table_ids` may list several tables of the same restaurant. All are locked,
all must be free, and their combined capacity must seat the party (422 with
"N more seats needed" otherwise).

## Floor matrix and table recommendations

`GET /api/customer/reservations/availability` also returns
`requested_guests` and `recommendations` (additive; existing fields unchanged).
Algorithms live in `app/services/seating_layout.py` (pure, unit-tested in
`tests/test_seating_layout.py`); `app/services/table_recommendation.py` loads the
floor plan once per request and feeds them.

* **Floor matrix** — one 2D grid per floor from `grid_row`/`grid_col`; tables
  without (or with invalid/duplicate) coordinates are laid out four per row
  below the plan and flagged `layout_source: "automatic"`. Positions are never
  written back to the database.
* **Compatibility graph** — edges join tables in touching cells (4-neighbourhood;
  diagonals optional) on the same floor, in the same zone, whose shapes are
  joinable. Automatically placed tables are never joined.
* **Ranking** — knapsack DP checks feasibility and bounds each connected
  component; connected groups of ≤ `TABLE_COMBINATION_MAX_TABLES` tables are
  enumerated (memoised, minimal sets only) and sorted by tables used, empty
  seats, fee, table number. Single tables are always candidates.
* Policy settings: `TABLE_COMBINATION_MAX_TABLES` (3),
  `TABLE_COMBINATION_ALLOW_DIAGONAL` (false), `TABLE_COMBINATION_SAME_ZONE_ONLY`
  (true), `TABLE_COMBINATION_JOINABLE_SHAPES` (`square,rectangle`),
  `TABLE_RECOMMENDATION_LIMIT` (5). They are global today; per-restaurant rules
  would need a schema change.
* Recommendations are advisory. Manual multi-table selection keeps its existing
  contract (any free tables of the restaurant with enough seats), and booking
  always re-locks and re-validates the submitted `table_ids` (below), so a
  recommendation taken by someone else returns 409.

## Concurrency guarantee

`create_reservation`:

1. Validates input and prices the preorder (offer row lock if a coupon is used).
2. `lock_tables()` — `SELECT … FROM dining_tables WHERE id IN (…) ORDER BY id
   FOR UPDATE`. Concurrent bookings of any shared table queue here; the id
   ordering prevents deadlocks between multi-table bookings.
3. Re-reads availability **after** the lock (READ COMMITTED gives each
   statement a fresh snapshot, so the waiter sees the winner's committed rows).
4. Debits the wallet (row lock), inserts the reservation and its
   `reservation_tables` rows, writes events/notifications, commits.
5. Only then, for Razorpay, creates the provider order (no locks held). If the
   provider fails, the hold is expired immediately and 502 is returned.

Evidence (isolated PostgreSQL 18, `tests/test_reservation_concurrency.py`):

* 8 simultaneous overlapping requests for one table → exactly one `201`,
  seven `409`, one blocking reservation row — for both wallet and Razorpay
  payment methods. Repeated runs are stable.
* Deterministic interleaving: a request blocked on the table row lock sees the
  booking committed by the lock holder and returns `409`.
* Mutation check: with the `FOR UPDATE` removed, the Razorpay variant produced
  eight `201` responses (eight confirmed holds on one table). The test catches it.

### Database-level guarantee (proposed, not applied)

Row locks protect every code path that goes through `lock_tables()`. A
database constraint would also protect future code paths and manual SQL. The
recommended design, **awaiting owner approval** (it needs a migration):

```sql
CREATE EXTENSION IF NOT EXISTS btree_gist;

ALTER TABLE reservation_tables
  ADD COLUMN booked_during tstzrange,        -- [start, end) in restaurant local time as timestamptz
  ADD COLUMN blocking boolean NOT NULL DEFAULT true;

-- Backfill from reservations (local date+time interpreted in Asia/Kolkata),
-- blocking = status IN ('PENDING_PAYMENT','CONFIRMED','SEATED').

ALTER TABLE reservation_tables
  ADD CONSTRAINT ex_reservation_tables_no_overlap
  EXCLUDE USING gist (table_id WITH =, booked_during WITH &&) WHERE (blocking);
```

Migration strategy:

1. Check production data first with a read-only query listing overlapping
   blocking pairs; any existing conflicts must be resolved manually before the
   constraint can be added.
2. Migration A (additive): add the nullable columns and a trigger (or service
   code) keeping `booked_during`/`blocking` in sync with `reservations`;
   backfill in batches.
3. Migration B: add the exclusion constraint `NOT VALID`-free (exclusion
   constraints cannot be `NOT VALID`), during a low-traffic window, after step 1
   shows zero conflicts.
4. Expired holds complicate this: a lapsed but not-yet-expired
   `PENDING_PAYMENT` row would still be `blocking`. The expiry worker (60 s)
   plus flipping `blocking` in `expire_hold()` keeps the window short; the
   booking path would have to expire overlapping lapsed holds before insert.
5. Downgrade: drop the constraint, then the columns.

Until approved, the application lock is the guarantee and is covered by tests.

## Holds, expiry and late payments

* Razorpay bookings hold their tables for `RESERVATION_HOLD_MINUTES` (10).
* A lapsed hold stops blocking immediately; the expiry worker then marks it
  `EXPIRED`, releases offer uses, and emits `booking.updated`.
* A payment verified after the hold lapsed (`verify`, webhook) re-locks the
  booking's tables:
  * still free → `CONFIRMED` (offer uses re-claimed if it had been expired);
  * taken → the captured amount is credited to the customer's DineBook wallet,
    the booking becomes `CANCELLED` with reason *"Payment arrived after the
    booking hold expired and the table was no longer available. The amount was
    refunded to your DineBook wallet."*, and `verify` responds `409` with that
    message.
* A manager cannot desk-confirm a lapsed hold whose table was rebooked (409).

## Cancellation and refunds

* Customer cancel: fee refunded to wallet if cancelled within 24 h of booking;
  paid preorders always refunded. Refunds are idempotent (one REFUND wallet
  transaction per reservation) and reverse the restaurant ledger entry.
* Manager cancel: always a full refund.
* Bookings with active food orders cannot be cancelled (409).

## Known gaps (documented, not changed)

* `payment.failed` cancels the booking on the first failed attempt although
  Razorpay Checkout allows retrying on the same order; a later capture is then
  parked as `REVIEW`. Changing this needs a product decision.
* Managers can add preorder items to a `PENDING_PAYMENT` booking after its
  Razorpay order amount was fixed; online verification then fails on the
  amount check.
