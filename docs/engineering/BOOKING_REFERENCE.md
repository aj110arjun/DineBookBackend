# DineBook Booking Reference (DBR)

A DBR (for example `7K92M4X8P6QR`) is the one customer-facing reference for a reservation journey:
- the reservation;
- its pre-order;
- the orders placed during the visit;
- payments and refunds;
- check-in and completion.

Walk-in and spot orders never have one; they keep their own `ORD-…` number.

For a reservation journey the DBR is the only reference people see: the confirmation, the
reservation pages, the pass, the invoice, emails, notifications, ledger descriptions and every
portal show it. Its orders have no code of their own; they are told apart by type (Pre-order,
Visit order 1, Visit order 2…), items, quantities, status and time. Internal identifiers are
untouched: reservation, order and booking-session UUIDs, payment and refund IDs, primary and
foreign keys. The legacy `RES-…` code appears only for reservations made before DBRs existed.

## Format

- Uppercase letters and digits only: no prefix, hyphen, underscore, space or other symbol.
- New references are 12 characters, drawn with `secrets` from a 30-symbol subset of A–Z/0–9
  without look-alikes (0/O, 1/I/L, U), so they can be read aloud. That gives 30^12 ≈ 5.3 × 10^17
  values (~59 bits). With a million bookings, the chance that a new draw hits an existing one is
  about 2 × 10^-12, and the unique index plus retry handles it anyway.
- The database check is `^[A-Z0-9]{10,16}$`. That allows the converted legacy values and leaves
  room to lengthen references later without a schema change.
- Input is forgiving: lowercase, spaces and hyphens are accepted when typed, and the old
  `DBR-XXXXX-XXXXX` form still finds its converted reference. Stored and displayed values are
  always the plain form.
- Searches treat text as a DBR only if a booking with it exists in the caller's scope, so a
  12-letter name such as `ANANYAKRISHN` is still searched as a name.

## Existing architecture this builds on

The relationships were already there:

- `food_orders.reservation_id` links an order to a reservation. It is a foreign key with ON
  DELETE RESTRICT, indexed, and validated by the order endpoints: same customer, same restaurant,
  seated reservation.
- A reservation's pre-order becomes a kitchen `food_orders` row with the deterministic key
  `uuid5(PREORDER_ORDER_NAMESPACE, reservation_id)` when the guest checks in.
- Walk-in and spot orders have `reservation_id IS NULL`.
- The order API already reports `order_source`: PREORDER, RESERVATION (ordered during visit),
  SPOT or WALK_IN.
- Reservation, order and payment statuses are separate columns.

## Data model (migration `0063_booking_reference`, additive)

```
reservations 1 ──── 1 booking_sessions            food_orders * ──── 0..1 reservations
  (id, user_id, restaurant_id)  ◀── composite FK ── (reservation_id, customer_id, restaurant_id)
                                                     public_reference UNIQUE, status
```

- `booking_sessions`: `id`, `public_reference` (unique, format-checked), `customer_id`,
  `restaurant_id`, `reservation_id` (unique), `status`, `created_at`, `updated_at`.
- The composite foreign key to `reservations (id, user_id, restaurant_id)` (new unique
  constraint `uq_reservations_id_owner`) means a booking can never point at another customer's
  or restaurant's reservation. The database enforces this, and a test checks it.
- **No `booking_session_id` or `order_source` column on `food_orders`.** Orders already belong to
  the journey through `reservation_id`, and `order_source` is already derived reliably. A second
  link could disagree with the first, so it was left out deliberately.
- `status` (AWAITING_PAYMENT, BOOKED, CHECKED_IN, COMPLETED, CANCELLED, NO_SHOW, EXPIRED) is set
  from the reservation status. This happens in `record_reservation_event`, the single place every
  reservation status change goes through, in the same transaction.
- **Historical data:** reservations made before 0063 get no DBR, now or later. They keep working
  through `RES-…`. Nothing is backfilled or inferred.

## Migration `0064_simple_booking_reference` (format change)

References issued in the first format, `DBR-XXXXX-XXXXX`, are converted to their 10 characters
(`DBR-T44EC-2X6VH` → `T44EC2X6VH`). Nothing is regenerated, so customers still recognise theirs.

- Every old value has the same fixed shape, so removing the prefix and hyphens is one-to-one. The
  migration still checks this before changing any row: it stops and changes nothing if two
  converted values would collide, or if any stored value has an unexpected shape.
- Converted 10-character values cannot collide with new 12-character ones.
- Only `booking_sessions.public_reference` and its check constraint change. No UUID, key,
  reservation, order, payment or refund row is touched, and no other table stores the reference.
- Verified on a copy of a database with old-format rows: upgrade, `alembic check`, downgrade and
  re-upgrade kept every booking-session id and reservation link. A planted collision stopped the
  migration with nothing changed.
- Downgrade restores `DBR-XXXXX-XXXXX` for converted rows. A new 12-character reference cannot be
  written in the old shape, so a downgrade gives those bookings a fresh old-format reference;
  their reservations, orders and payments are unaffected.

## Generation and lifecycle

- One service, `app/services/booking_reference.py`, generates, normalises and looks up DBRs.
  It also names journeys in text: `customer_reference()` for reservations and `order_code()` for
  orders.
- It is created in the reservation's transaction, the first time that reservation is recorded.
  That covers both customer bookings and Table Queue offers. A reference collision is retried
  inside a savepoint. A concurrent creation for the same reservation returns the existing row.
- Replayed booking requests (Idempotency-Key) return the same reservation and therefore the same
  DBR. A 10-way race test confirms one reservation and one DBR.
- Cancelling keeps everything: the booking row, orders, wallet debits and refunds. Only the
  status changes.

## API

| Method & path | Who | Notes |
| --- | --- | --- |
| `GET /api/customer/bookings?page&page_size` | customer | Own bookings, paginated (3 queries per page) |
| `GET /api/customer/bookings/{dbr}` | customer | Own booking only; anything else returns 404 |
| `POST /api/customer/bookings/{dbr}/orders` | customer | Dine-in order on own checked-in booking. The reservation comes from the booking; the existing order rules and idempotency key apply |
| `GET /api/manager/bookings/{dbr}` | manager | Own restaurant only |
| `POST /api/manager/bookings/{dbr}/check-in` | manager | Runs the existing SEATED workflow (sends the pre-order and placed orders to the kitchen) |
| `GET /api/chef/bookings/{dbr}` | chef | Own restaurant only |
| `GET /api/admin/bookings/{dbr}` | admin | Read-only |

Changes to existing endpoints are additive:
- Reservation payloads gain `booking_reference`.
- Order payloads gain `booking_reference` and `order_number`. The order number is shown only
  for walk-in and spot orders.
- The orders inside a reservation payload (`food_orders`) gain `is_preorder` and `order_source`.
- Chef and manager dashboards (upcoming reservations, kitchen orders, activity) and customer
  transaction details gain `booking_reference`.
- Manager calendar search and order search accept a DBR, scoped to the caller's restaurant.

The detail response has:
- `booking_reference`, `status`, `status_label`;
- `restaurant`, `visit` (check-in and completion times);
- `reservation` (the standard reservation payload; customers don't see provisional Flexi Seating
  tables);
- `orders`: each with its UUID `id`, `source` (PREORDER or DINE_IN), `display_name`
  (Pre-order, Visit order 1, …), items, status, payment and timestamps, and no public code of
  its own;
- `payments`: reservation fee, pre-order, visit-order totals and amount still to pay, wallet
  transactions, total refunded;
- `timeline`: reservation history plus order events.

**Security:** a DBR is never a credential. Every lookup needs the right signed-in role and is
scoped on the server. An unknown reference and someone else's reference return the same 404, so
references can't be probed. There is no OTP or unauthenticated tracking.

## Portals

- **Customer:**
  - Profile → Bookings & Visits: a list, a "Track a booking" box, and a detail page with the story
    for each state (no orders yet, pre-order, one or several visit orders, cancelled, completed).
  - The confirmation, the pass and its image, the reservation details page (the separate
    Reservation # chip was removed), booking history rows, order history cards and payment
    transaction details show the DBR under a BOOKING REFERENCE label with a copy button. Orders
    are shown by type, not by `Order #…`.
- **Manager:** a new Booking lookup page with check-in, a DBR link in the reservation details,
  and DBR search on the reservations calendar.
- **Chef:** the order list, order details and the dashboard (queue, activity feed, upcoming
  reservations) name journey orders by DBR with a Pre-order or visit-order label. Walk-in and spot
  orders keep their `ORD-…`/`#…` number, and each kitchen order keeps its own status. The kitchen
  workflow is unchanged.
- **Admin:** a read-only Booking lookup page.

## Deploy

Backend: `alembic upgrade head` (applies 0063 and/or 0064), then restart. Frontend: a normal
Vercel deploy. Deploy the backend first, since the frontend reads the new fields.

Rollback:
- `alembic downgrade 0063_booking_reference` undoes only the format change (see above).
- `alembic downgrade 0062_smart_seating_allocation` also drops `booking_sessions` and the new
  unique constraint.
