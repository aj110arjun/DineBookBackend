# Smart seating allocation — Table Confirmed, Flexi Seating, Table Queue, Fully Booked

This feature borrows its reservation logic from rail booking: confirmed seats, shared/flexible
seats, a waiting queue, automatic upgrades and a "no seats" answer. DineBook uses its own
restaurant words and its own rules. Railway terms never appear in the customer interface (a
frontend test enforces this).

| Outcome | Meaning | Stored as |
| --- | --- | --- |
| **Table Confirmed** | Specific free tables seat the party. | `reservations.allocation_type = 'TABLE'` (every pre-existing booking) |
| **Flexi Seating** | A confirmed booking whose seat is guaranteed by a *provisional* table assignment. The restaurant finalises (or moves) the table. | `allocation_type = 'FLEXI'`, `seating_assigned_at` set once a manager assigns |
| **Table Queue** | The customer waits for capacity. This is **not** a reservation and nothing is charged. | `table_queue_entries` row |
| **Fully Booked** | A real availability decision. Nothing is created or charged. | nothing |

## 1. Existing architecture this builds on (analysis)

* FastAPI + SQLAlchemy 2 (sync) + PostgreSQL. `reservations` holds one booking. `reservation_tables`
  holds its tables, plus a trigger-maintained `booked_during tsrange` / `blocks_table`.
* Double booking is prevented in two layers:
  * `lock_tables()` (`SELECT … FOR UPDATE` in id order), followed by a re-read.
  * The `ex_reservation_tables_no_overlap` exclusion constraint (migration 0061).
* Lifecycle: `PENDING_PAYMENT → CONFIRMED → SEATED → COMPLETED`, with `CANCELLED / REJECTED /
  NO_SHOW / EXPIRED`. Transitions go through `reservation_state.transition()`.
* Holds: Razorpay bookings hold their tables until `hold_expires_at`. The expiry worker marks
  them `EXPIRED`.
* Refunds go to the DineBook wallet, inside the cancellation transaction. They are idempotent:
  there is one REFUND wallet transaction per reservation.
* Floor matrix, compatibility graph and knapsack/graph ranking: `seating_layout.py`.

**Reused, not duplicated:** the table locks, the exclusion constraint, `table_statuses` (blocking
statuses, active holds, turnover buffer), `recommend_table_combinations`, `transition()`, the
hold-expiry worker, Razorpay verify/webhook, wallet refunds, notifications and SSE events.

## 2. Architecture

```
            ┌───────────── GET /api/customer/reservations/availability ─────────────┐
            │  floor + statuses (1 query) ─▶ seating_allocation.allocation_summary   │
            │  → TABLE_CONFIRMED | FLEXI_SEATING | TABLE_QUEUE | FULLY_BOOKED        │
            └────────────────────────────────────────────────────────────────────────┘
POST /reservations (allocation_mode=AUTO) ─▶ lock policy row ─▶ allocate_tables_locked
                                             (plan → lock tables → re-validate) ─▶ booking
POST /table-queue ─▶ lock policy row ─▶ admission checks ─▶ entry (unique active per day)

cancel / expire / reject / no-show / complete / table move
   └─▶ record_reservation_event()  (same transaction)
         ├─ reservation_status_events  (history / timeline)
         ├─ capacity_events            (transactional outbox, dedupe_key)
         └─ linked queue entry status  (OFFERED → ACCEPTED / DECLINED / EXPIRED / REMOVED)

capacity_events ─▶ worker (lifespan loop, SKIP LOCKED) or an inline BackgroundTask
   └─▶ promote_waiting_entries(): lock policy row → waiting entries → tables
         └─ offer = PENDING_PAYMENT booking held until the deadline (inventory secured first)
customer accepts (wallet now, or Razorpay → existing verify/webhook) → CONFIRMED → ACCEPTED
```

The allocation engine (`app/services/seating_allocation.py`) is the single source of truth.
Availability, AUTO booking, queue admission, promotion and the manager capacity monitor all call
it. It evaluates checks in this order:

1. Restaurant.
2. Date (at least one day ahead).
3. Time slot (operating hours, 30-minute grid).
4. Guest count (1–16).
5. Floors and tables.
6. Existing reservations in blocking statuses.
7. Active holds (a lapsed hold frees its table at once).
8. Turnover buffer.
9. Table combinations (adjacency + combination policy).
10. Flexi Seating commitment.
11. Queue admission.

## 3. Business rules

* **Preference order:** Table Confirmed > Flexi Seating > Table Queue > Fully Booked. This is a
  preference, never permission to overbook. Every allocation is backed by real
  `reservation_tables` rows.
* **Flexi Seating** exists only when the restaurant enables it *and* holds back tables
  (`dining_tables.reserved_for_flexi`). While it is on:
  * Customers cannot pick held tables (409 from the booking API). The floor plan shows those
    tables as "Flexi Seating".
  * The engine may give a party any free table, held tables included. It still prefers public
    tables.
  * The guests of overlapping Flexi Seating bookings may not exceed `flexi_max_guests`. The sum
    over every overlapping booking is a safe upper bound of the peak commitment. The check runs
    under the per-restaurant policy-row lock.
  * The provisional tables go through the exclusion constraint, so a Flexi Seating seat is a
    physical guarantee.
  * Customers see "assigned by the restaurant" and no table number until a manager assigns
    (`POST /api/manager/reservations/{id}/seating`). Assigning re-validates under locks and
    notifies the customer. Released tables feed the queue.
  * The fee is priced from the provisional tables and does not change on reassignment.
  * Turning Flexi Seating off never cancels existing Flexi Seating bookings.
* **AUTO allocation** never splits a party across tables that the combination policy does not
  allow to be joined. Customers can still pick scattered tables themselves, which is the existing
  multi-table contract.
* **Table Queue:**
  * Allowed only when there is no table and no Flexi Seating, the queue is enabled and open
    (`queue_cutoff_minutes` before the visit), and below `queue_max_entries` active entries for
    that date.
  * One active entry per customer, restaurant and date. This is a partial unique index, so it
    also holds under races. `Idempotency-Key` replays the original entry.
  * Order is `sequence` (FIFO), or `(-priority, sequence)` in PRIORITY mode, where managers set
    priorities. Positions are computed when read.
  * Waiting time is never estimated (`estimated_wait_minutes: null`) because there is no reliable
    history yet.
  * Entries expire at the cut-off.
  * Disabling the queue refuses new entries. Customers already waiting keep their place and are
    still promoted.
* **Fairness when the first party does not fit:**
  * `SKIP_UNFIT` (default) offers the capacity to the next party that fits. Each bypassed earlier
    entry with an overlapping time gets a `SKIPPED` row with the reason.
  * `STRICT` lets nobody be served ahead of an earlier unfit party for an overlapping time.
  * A manager's manual promotion records `SKIPPED` rows for the earlier entries, naming the manual
    decision.
* **Offers:**
  * Capacity is secured *before* the customer is notified. The offer is a `PENDING_PAYMENT`
    booking held until `min(now + promotion_window_minutes, visit start)`.
  * The customer accepts with the wallet (confirmed at once) or with Razorpay. Razorpay uses the
    existing verify endpoint and webhook, including the late-payment rules.
  * The customer can decline.
  * An expired offer releases the tables through the existing hold expiry. That writes a capacity
    event, so the queue moves on.
  * One entry can receive at most one offer (`uq_reservations_queue_entry`), which makes
    promotion idempotent.

## 4. State machines (kept separate)

```
Reservation lifecycle (unchanged)     Allocation type           Payment (unchanged)
PENDING_PAYMENT ─▶ CONFIRMED ─▶ SEATED ─▶ COMPLETED   TABLE | FLEXI      PENDING ─▶ PAID ─▶ REFUNDED
   │  └▶ EXPIRED ─▶ CONFIRMED/CANCELLED                (FLEXI: seating      └▶ FAILED
   ├▶ CANCELLED   └ CONFIRMED ─▶ NO_SHOW / CANCELLED     PENDING_ASSIGNMENT
   └▶ REJECTED                                           ─▶ ASSIGNED)

Table Queue entry (validated by table_queue.QUEUE_TRANSITIONS)
WAITING ──offer──▶ OFFERED ──pay──▶ ACCEPTED*
   │                 ├─decline/payment failed─▶ DECLINED*
   │                 ├─deadline─▶ EXPIRED* ──late payment, tables still free──▶ ACCEPTED*
   │                 └─restaurant─▶ REMOVED*
   ├─leave─▶ WITHDRAWN*      ├─cut-off─▶ EXPIRED*      └─restaurant─▶ REMOVED*      (* terminal)
```

The suggested `HELD`, `PAYMENT_PENDING` and `PROMOTED` statuses were not added. `HELD` and
`PAYMENT_PENDING` are the existing `PENDING_PAYMENT` with an active hold. `PROMOTED` is
`OFFERED`.

## 5. Data model (migration `0062_smart_seating_allocation`, additive only)

```
restaurants 1─1 restaurant_reservation_policies (flexi_enabled, flexi_max_guests, queue_enabled,
           │       queue_max_entries, promotion_window_minutes, queue_cutoff_minutes,
           │       queue_priority_mode, queue_skip_policy)
           ├─< dining_tables (+ reserved_for_flexi)
           ├─< table_queue_entries ─< table_queue_promotions >─ capacity_events
           │        ▲  (sequence, party_size, requested_date, start_time, duration, priority, status, offer_expires_at)
           │        └──────────── reservations.queue_entry_id (unique when not null)
           ├─< reservations (+ allocation_type, seating_assigned_at/by, queue_entry_id)
           │        ├─< reservation_tables (unchanged; exclusion constraint)
           │        └─< reservation_status_events (previous → new, trigger, actor, reason, metadata)
           └─< capacity_events (outbox: service_date, reason, dedupe_key unique, status, attempts)
```

Existing rows get defaults only: `allocation_type='TABLE'`, `reserved_for_flexi=false`, and no
policy row (both features off). Downgrade removes exactly what the migration added. Upgrade,
downgrade, re-upgrade and `alembic check` (models equal the schema) were verified on PostgreSQL 16.

## 6. Algorithms and complexity

n = tables, k = most tables joined (3), d = matrix degree (4), r = bookings in the date window,
q = active queue entries for one restaurant and date, f = Flexi Seating bookings that day.

| Step | Structure | Cost |
| --- | --- | --- |
| Slot statuses | one indexed query → `dict[table_id] → status` | O(r + n) |
| Public/held partition, seat sums | sets / dict lookups | O(n) |
| Feasibility bound | knapsack DP (`fewest_tables_for`) | O(n·S), S = guests + largest table |
| Smallest suitable table / joinable group | bounded connected-set search on the adjacency graph, best-1 via heap | O(n·d^(k-1)) |
| Flexi commitment | indexed scan of the day's FLEXI bookings | O(f) |
| Queue position | sort by `(−priority?, sequence)` | O(q log q) |
| Promotion run | ≤ `TABLE_QUEUE_SCAN_LIMIT` entries × one allocation each | O(m·(r + n·d^(k-1))) |
| Suggestions | ≤ 24 nearby slots, one status query each | O(24·(r + n)) |

The greedy preference is: fewest tables, then fewest empty seats, then lowest fee, then table
number. That ordering favours the smallest suitable table and minimises unused capacity.
Adjacency, zone, shape and diagonal rules come from the combination policy. Irregular and
multi-floor layouts are supported by the existing per-floor matrix.

## 7. Concurrency protection

Lock order (no cycles): reservation row → queue entry row → restaurant policy row → table rows
→ wallet rows → restaurant row.

| Threat | Guard |
| --- | --- |
| Two customers take one table | Table row locks plus re-validation; exclusion constraint |
| Flexi Seating overcommitted | Policy-row lock around the commitment check; tables still exclusion-guarded |
| Queue over its limit / duplicate entries | Policy-row lock on admission; partial unique index `uq_table_queue_active_customer_day`; Idempotency-Key |
| Two entries offered the same capacity | Policy-row lock (promotions serialised per restaurant); table locks; exclusion constraint |
| Duplicate promotion | Outbox rows claimed `FOR UPDATE SKIP LOCKED` and marked PROCESSED in the promotion's transaction; `uq_reservations_queue_entry`; conditional state transitions |
| Duplicate cancellation / refund | Status check under the row lock (second call: 409); one REFUND wallet transaction per reservation (existing) |
| Duplicate payment callback | Existing webhook receipt idempotency; duplicate wallet accept returns the confirmed booking without charging |
| Lost promotion after a crash | Outbox row stays PENDING until committed; worker retries with back-off, then FAILED after 5 attempts |
| Expired holds blocking forever | Existing: a lapsed hold stops blocking at once; the worker stamps EXPIRED and emits a capacity event |

Tested with 17–20 simultaneous threads on PostgreSQL:

* Last-table AUTO bookings: exactly one 201.
* Flexi Seating limit: never exceeded. With the policy lock removed the test fails every time,
  which shows it catches the bug.
* Queue joins with a limit of 7: exactly 7 admitted. With the lock removed, 15 were admitted.
* Duplicate joins by one customer: exactly 1.
* 20 parallel promoters: exactly one offer and one hold on the table.
* 20 parallel outbox processors: the event is processed once.

## 8. Cancellation and refunds

Cancellation, inventory release, the history row and the capacity event commit in **one
transaction**. If the refund step fails, the whole cancellation rolls back: no orphan promotion,
and the tables stay blocked (tested).

The cancellation itself is accepted at once. Promotion runs right after the commit, as a
background task, and the worker picks up anything it misses.

Refunds keep the current DineBook policy, credited instantly to the wallet:

* Customer cancellation: the fee is refunded within 24 hours of booking; paid preorders are always
  refunded.
* Manager cancellation: always a full refund.

The refund amount and destination are recorded on the timeline. No bank refund through Razorpay
was added, because that changes money flows and needs the owner's decision.

## 9. APIs

New:

* Customer queue:
  * `POST /api/customer/table-queue` (with `Idempotency-Key`)
  * `GET /api/customer/table-queue[?scope=all]`
  * `GET /api/customer/table-queue/{id}`
  * `POST /api/customer/table-queue/{id}/leave`
  * `POST /api/customer/table-queue/{id}/accept` with `{payment_method: WALLET|RAZORPAY}`
  * `POST /api/customer/table-queue/{id}/decline`
  * `PATCH /api/customer/table-queue/{id}/notifications`
* Timelines:
  * `GET /api/customer/reservations/{id}/timeline`
  * `GET /api/manager/reservations/{id}/timeline`
* Manager:
  * `POST /api/manager/reservations/{id}/seating`
  * `GET /api/manager/table-queue[?date&scope]`
  * `GET /api/manager/table-queue/promotions`
  * `POST /api/manager/table-queue/{id}/promote`
  * `POST /api/manager/table-queue/{id}/remove`
  * `PATCH /api/manager/table-queue/{id}/priority`
  * `GET|PUT /api/manager/seating/policy`
  * `GET /api/manager/seating/capacity?date=`

Changed (additive, backward compatible):

* `GET …/reservations/availability` adds `allocation`. `available` excludes held tables only
  when Flexi Seating is on.
* `POST /api/customer/reservations` accepts `allocation_mode: "AUTO"`. A Fully Booked answer is
  409 with `{code: "FULLY_BOOKED", message}`.
* Reservation payloads add `allocation_type`, `allocation_label`, `seating_status`,
  `seating_assigned_at` and `queue_entry_id`.
* Table payloads and CRUD add `reserved_for_flexi`.

`tests/fixtures/api_routes.json` was updated deliberately. No route was removed.

## 10. Notifications

These go through the existing `create_notification` (in-app plus SSE wake-up) in the business
transaction, with dedupe keys:

* Booking status (existing).
* `table_queue.joined`, `.position_changed`, `.offer`, `.accepted`, `.offer_expired`, `.expired`.
* `reservation.seating_assigned`.
* Wallet debit/refund (existing).

Offers and offer expiry are always delivered, because they need a response. The queue entry
stores an e-mail preference, but nothing is e-mailed yet. Queue e-mail needs SMTP templates and
was left for later.

Also fixed: status notifications showed `reservationstatus.confirmed`, because `str()` of a
str-Enum member includes the class name on Python 3.11+. They now use the value.

## 11. Configuration

| Setting | Default | Meaning |
| --- | --- | --- |
| `TABLE_QUEUE_INTERVAL_SECONDS` | 30 | Worker loop (outbox + stale entries); 0 disables it (inline processing still runs) |
| `TABLE_QUEUE_EVENT_BATCH` | 20 | Events per worker pass |
| `TABLE_QUEUE_SCAN_LIMIT` | 50 | Most entries considered per capacity event |
| `FULLY_BOOKED_SUGGESTION_LIMIT` | 4 | Alternative start times offered |

Per-restaurant rules are set in the manager portal at **Seating & queue**.

## 12. Deployment

**Backend (AWS EC2):**

1. Back up the database.
2. Deploy the code.
3. Run `venv/bin/alembic upgrade head` with the API's `DATABASE_URL`. Migration 0062 is
   additive.
4. Restart the API workers.

The queue worker starts in each worker's lifespan; `SKIP LOCKED` makes several workers safe. No
new infrastructure is needed (no Redis or broker). Rollback is `alembic downgrade
0061_reservation_overlap_guard`, which drops only the new structures. Run it only with the
owner's approval.

**Frontend (Vercel):** deploy as usual. There are no new environment variables. The new routes
are `/customer/profile/table-queue` and `/manager/table-queue`.

Both features stay off until a manager enables them, so deploying changes nothing for existing
restaurants.

## 13. Known limitations

* Flexi Seating is priced from the provisional tables. Booking-fee campaigns are not quoted in
  the Flexi Seating checkout, because campaign quotes need table ids.
* Queue entries are for one exact slot. Customers cannot yet say "any time between 19:00 and
  21:00".
* Queue e-mail and SMS are not sent; see section 10.
* The Flexi Seating limit uses the sum of overlapping bookings. That is safe, but slightly
  conservative when commitments only partly overlap.
