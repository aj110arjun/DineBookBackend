# Reservation lifecycle

See also [SMART_SEATING.md](SMART_SEATING.md): allocation engine, Flexi Seating, Table Queue,
status history and the capacity outbox.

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

An optional promotional campaign (`campaign_id`/`campaign_code`) discounts the
fee after that check: the campaign row is locked before the tables, the
discount is computed on the server-priced fee, and `fee_amount` stores the net
amount charged (`fee_before_discount` keeps the gross). See
[../campaigns.md](../campaigns.md).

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

1. Validates input and prices the preorder (offer row lock if a coupon is used),
   then locks and validates the campaign, if any.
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
* 10 customers (`tests/test_booking_engine.py`): one table → one `201`, nine
  `409`, no leftover rows; each wanting the shared table plus a table of
  their own → only the winner holds anything (no partial holds); ten
  different tables → ten `201`; one wallet debited once.
* Deterministic interleaving: a request blocked on the table row lock sees the
  booking committed by the lock holder and returns `409`.
* Mutation check: with the `FOR UPDATE` removed, the Razorpay variant produced
  eight `201` responses (eight confirmed holds on one table). The test catches it.

### Database-level guarantee (migration `0061_reservation_overlap_guard`)

Row locks protect every code path that goes through `lock_tables()`; the
database now also refuses a double booking from any other path (future code,
scripts, manual SQL):

* `reservation_tables.booked_during` — the slot as a local wall-clock
  `tsrange [start, end)` (crosses midnight correctly) — and
  `reservation_tables.blocks_table` are filled by triggers from the parent
  reservation (`trg_reservation_tables_fill_slot` on insert,
  `trg_reservations_sync_table_slots` when status, date, times or
  `hold_expires_at` change). Application code never writes `booked_during`.
* `ex_reservation_tables_no_overlap EXCLUDE USING gist (table_id WITH =,
  booked_during WITH &&) WHERE (blocks_table)` — i.e. no two blocking rows
  with `existing_start < requested_end AND existing_end > requested_start`.
* A violation surfaces as `409 "A selected table is no longer available."`
  (handled in `create_reservation` and by a global `IntegrityError` handler in
  `app/main.py`), never as a 500.
* Lapsed holds: the constraint cannot see the clock, so a lapsed but
  not-yet-expired `PENDING_PAYMENT` row would still be flagged.
  `release_lapsed_holds()` clears the flag for the locked tables inside
  `create_reservation` and `tables_still_free()` (late payment, desk confirm)
  before availability is re-read. The reservation row is untouched; reviving
  it (`EXPIRED`/lapsed → `CONFIRMED`) re-flags it through the trigger, and the
  constraint refuses that if the table was rebooked meanwhile.
* The turnover buffer (below) is an application rule; the constraint enforces
  the raw interval.
* Migration safety: additive only; bookings that ended before yesterday are
  back-filled as non-blocking; if *current or future* blocking bookings
  already overlap, the migration stops with their ids and changes nothing
  (verified: refusal rolls back completely, upgrade succeeds after the
  conflict is resolved, downgrade works). Needs `btree_gist`.

## Lifecycle as a state machine

`app/services/reservation_state.py` holds the allowed transitions
(`RESERVATION_TRANSITIONS`) and the manager subset
(`MANAGER_STATUS_TRANSITIONS`); every status write in
`reservation_booking.py` goes through `transition()`, which raises on an
illegal move. A `ck_reservations_status` CHECK constraint rejects unknown
status strings. No new statuses were added — the booking-engine vocabulary
maps onto the existing ones:

| Booking-engine term | Stored as |
| --- | --- |
| AVAILABLE | no blocking reservation for the table and slot |
| HELD / PAYMENT_PENDING | `PENDING_PAYMENT` with `hold_expires_at` in the future (the Razorpay order is created with the hold, so these are one state) |
| CONFIRMED | `CONFIRMED` (→ `SEATED` → `COMPLETED`, or `NO_SHOW`) |
| EXPIRED | `PENDING_PAYMENT` past `hold_expires_at` (stops blocking at once), stamped `EXPIRED` by the worker |
| RELEASED | `CANCELLED` by the customer while `PENDING_PAYMENT` |
| PAYMENT_FAILED | `CANCELLED` with `payment_status = FAILED` |

## Hold API (countdown and resume)

* Every reservation payload and checkout payload now carries
  `hold_expires_at`, `hold_active`, `hold_seconds_remaining` and `server_now`
  (additive). Clients compute the countdown from `hold_expires_at` and a
  clock offset derived from `server_now`; refreshing never resets it.
* `GET /api/customer/reservations/{id}/hold` — owner-only hold status (404
  for anyone else).
* `POST /api/customer/reservations/{id}/payment/checkout` — reopens Razorpay
  for an active hold with the order created at hold time (no provider call,
  same amount). Refused with 409 when the hold has less than 15 s left or has
  lapsed, when already paid, or when the booking is not online-paid.
* Releasing a hold is the existing `POST …/{id}/cancel` (owner-only).
* The customer floor plan reports an active hold as `"held"` (no owner or
  booking detail); the manager floor view still reports `"reserved"`.

## Idempotent booking

`POST /api/customer/reservations` accepts an optional `Idempotency-Key`
header (8–64 chars, `[A-Za-z0-9_-:.]`). The key is stored in
`reservations.client_request_key` (unique per customer). A repeat with the
same key returns the original booking with `200` and
`Idempotent-Replayed: true` (and the same checkout while the hold is active);
reusing a key for a different restaurant/date/time is a 422. Concurrent
duplicates are resolved under the table lock or by the unique index.

## Turnover buffer

`RESERVATION_TURNOVER_BUFFER_MINUTES` (default `0`, max 120) keeps a
cleaning gap after every booking of a table:
`existing_start < requested_end + b AND existing_end + b > requested_start`.
With the default, back-to-back bookings stay allowed exactly as before.

## Ledger locks (deadlock fix)

Concurrent wallet bookings of *different* tables at one restaurant used to
deadlock (500) — reproduced on the code before this change. Inserting a
reservation (and its notifications) takes `FOR KEY SHARE` locks on the
restaurant and manager/admin user rows; the ledger then asked for
`FOR UPDATE` on the same rows. `locked_restaurant()` and `locked_wallets()`
now use `FOR NO KEY UPDATE`, which still serializes ledger writers but does
not conflict with foreign-key share locks. Verified: 10 simultaneous bookings
of different tables all succeed, zero deadlocks over repeated runs.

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
* A Razorpay capture that arrives for a booking the customer already
  *released* (cancelled) is parked as `REVIEW` rather than refunded
  automatically. Less likely now (closing the payment sheet no longer
  cancels), but an automatic wallet refund for that case needs a product decision.
* The turnover buffer and table-combination policy are global settings;
  per-restaurant values would need a schema change.
