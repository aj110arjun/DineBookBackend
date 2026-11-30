# DineBook codebase and testing map

Reviewed 12 November 2026 against the current working files, including existing uncommitted changes. This is an implementation map and a testing backlog, not a claim that every flow is verified. No application code was changed during this review.

## Workspace and architecture

The parent workspace contains two independent Git repositories and a shared `docs/` directory. Run Git and project commands inside the appropriate repository.

| Location | Responsibility | Start reading here |
| --- | --- | --- |
| `DineBook/` | React 18, Vite, React Router, Tailwind; customer, manager, chef, admin portals | `src/App.jsx`, `src/main.jsx` |
| `DineBook/src/state/` | Redux store; page-instance state; RTK Query notifications; notification toasts | `store.js`, `usePageState.js`, `notificationsApi.js` |
| `DineBook/src/lib/` | Credentialed Axios requests, shared SSE connection, pricing/date/cart/layout helpers | `authApi.js`, `useRealtimeEvents.js` |
| `DineBookBackend/app/main.py` | FastAPI router composition, CORS, security headers, origin checks, compression | `main.py`, `middleware.py` |
| `DineBookBackend/app/routers/` | HTTP handlers, authentication dependencies, and substantial business logic | `restaurants/reservations.py`, `commerce/orders.py`, `commerce/wallet.py` |
| `DineBookBackend/app/services/` | Shared availability, fee calculation, commission settlement, restaurant wallet ledger, notifications, passes/email/PDF | `table_availability.py`, `reservation_pricing.py`, `restaurant_wallet.py`, `commission.py` |
| `DineBookBackend/app/models/` | SQLAlchemy entities, foreign keys, indexes, uniqueness and check constraints | `user.py`, `restaurant.py`, `reservation.py`, `orders.py`, `wallet.py`, `revenue.py`, `offers.py` |
| `DineBookBackend/alembic/` | PostgreSQL schema history | `versions/`; apply migrations separately from app startup |

There are 290 decorated HTTP handlers in backend router source files. This is a source inventory, not a count of unique runtime OpenAPI paths. The largest business-logic files are `orders.py` (about 1,400 lines) and `reservations.py` (about 1,300 lines).

```mermaid
flowchart LR
    C[Customer] --> UI[React portals]
    M[Manager] --> UI
    K[Chef] --> UI
    A[Admin] --> UI
    UI -->|Axios and shared session cookie| API[FastAPI routers]
    API --> S[Availability, pricing, wallet and commission services]
    S --> DB[(PostgreSQL)]
    API --> DB
    API --> R[Razorpay]
    R -->|Signed webhooks| API
    API --> E[SMTP / Cloudinary / Google OAuth]
    DB --> SSE[Scoped SSE event stream]
    SSE -->|Refresh authorized REST data| UI
```

Important implementation details:

- All four portals use the same `dinebook_access_token` HttpOnly cookie. Role checks happen on the server. Signing into another portal replaces that browser's session; separate browser contexts are needed for simultaneous role testing.
- JWT authentication also checks current account state and password-change time. Chef operational access additionally requires completion of the first password change. Manager/chef access checks restaurant suspension.
- `requestJson` currently uses Axios with credentials, despite the frontend README describing fetch. Local `/api` calls use the Vite proxy; production needs a proxy or configured API origin.
- `usePageState` stores values under a page-instance scope, removes them on unmount, and ignores updates after removal. Reducer tests do not prove mounted-page behavior, effect cleanup, or request ordering.
- Reservation and order handlers call across router modules as well as shared services. A change to seating, refunds, offers, or payments can affect several portals at once.
- Most local database tests use SQLite with a PostgreSQL UUID compiler adapter. They cannot establish PostgreSQL row-lock behavior or concurrent transaction correctness.

## Cross-portal flow map

| Flow | Journey and main rules | Main implementation |
| --- | --- | --- |
| Customer identity | Register → verification/resend → login or Google OAuth → profile → password change/recovery → logout | `routers/auth/customer_auth.py`, `password_recovery.py`; customer auth pages and route guards |
| Restaurant onboarding | Manager email verification → multipart application/documents/images → pending state → admin approval/rejection → operational access | `routers/auth/manager_auth.py`, `routers/admin/admin_managers.py`; manager registration/pending and admin request pages |
| Restaurant administration | Admin inspection → suspension/resumption; manager and chef access changes; discovery requires approved restaurants | `routers/admin/admin_restaurants.py`, role auth dependencies, `routers/customer/customer_restaurants.py` |
| Restaurant setup | Manager creates staff, categories/foods/variants/images, floors/tables, weekly hours and date exceptions | `routers/manager/`, `routers/restaurants/dining.py`, `operating_hours.py` |
| Staff invitation | Manager creates chef → invitation with expiry → chef login → mandatory password change; expired invitations can be reissued | `manager_staff.py`, `chef_auth.py`, `ChefProtectedRoute.jsx` |
| Discovery | Public approved-restaurant listing → search/filter/pagination → details/menu/availability; frontend details route is protected | `customer_restaurants.py`, `services/menu_listing.py`; listing/details/booking pages |
| Table-only booking | Future local date + duration + guests → availability/table selection → server quote check → wallet or Razorpay → confirmation/pass | `restaurants/reservations.py`, availability/pricing services; `CustomerReservationPage.jsx` |
| Preorder booking | Same booking flow + current orderable menu + optional offer; reservation fee and preorder have separate payment states | `ReservationCreate`, `resolve_preorder_payment_method`, `create_reservation` |
| Arrival and kitchen handoff | Manager seats confirmed reservation → waiting placed orders accepted → preorder converted to deterministic kitchen order once | `manager_update_reservation_status`, `queue_reservation_preorder`, `send_placed_order_to_kitchen` |
| Additional customer order | Seated reservation → current cart/offer validation → wallet or desk checkout → kitchen processing | `commerce/orders.py:create_reserved_order`; reservation details/shared orders pages |
| Guest spot order | Manager creates dine-in order with table, or takeaway with no table/reservation; idempotency key required | `SpotOrderInput`, `manager_create_spot_order`; `ManagerSpotOrderPage.jsx` |
| Fulfilment and checkout | Chef prepares/readies/serves; manager records desk payment/completes; reservation completion waits for all noncancelled orders to be completed and paid | Order transition maps, `manager_mark_order_paid`, reservation status handler |
| Cancellation/refund | Actor, lifecycle, payment method, refund window and linked orders determine eligibility; restore offer usage and reverse relevant settlement | `cancel_customer_order`, `update_status`, reservation cancellation/refund helpers |
| Wallets and commission | Razorpay top-up verification/webhook → single credit; digital restaurant payment credits gross and settles commission; desk payment collects commission without gross wallet credit | `commerce/wallet.py`, `webhooks.py`, `services/restaurant_wallet.py`, `commission.py` |
| Manager-to-chef transfer | Scoped chef + sufficient manager funds + idempotency key → paired wallet entries/events | `wallet.py:transfer_to_chef`; manager transfers/shared revenue pages |
| Offers | Restaurant/item/category applicability, date bounds, limits and rounding; preview revalidated at checkout; reversed redemption releases usage | `orders.py`, `models/offers.py`, preorder logic in `reservations.py` |
| Reviews | Restaurant review, optional completed-order linkage; customer edit/delete, manager reply/flag, admin moderation and removal/cooldown | `restaurants/reviews.py`; customer profile, manager reviews, admin moderation |
| Updates and receipts | Persist events/notifications with transaction → scoped SSE → REST refresh; email/pass/PDF delivery is separate | `events/`, notification components/state, `reservation_email.py`, invoice/pass services |
| Reporting | Customer history/invoices, manager calendar/payments/revenue, admin global transactions and restaurant reports | `customer_transactions.py`, `payments.py`, `revenue.py`, manager calendar handlers |

## State and money rules to preserve

Reservation state transitions currently implemented:

```text
Online payment: PENDING_PAYMENT → CONFIRMED
Wallet booking: starts CONFIRMED after successful debit
Manager:       PENDING_PAYMENT → REJECTED
               CONFIRMED → SEATED or NO_SHOW
               SEATED → COMPLETED
Cancellation:  PENDING_PAYMENT or CONFIRMED → CANCELLED, subject to linked-order guards
```

Repeated seating is explicitly supported without duplicating the original seating event; it also reconciles kitchen handoff. Terminal transitions are otherwise rejected. Completion checks linked orders, not just the reservation's payment label.

Order transition maps:

| Actor | Allowed transitions |
| --- | --- |
| Manager | `PLACED → ACCEPTED/REJECTED/CANCELLED`; `ACCEPTED → CANCELLED`; `PREPARING → CANCELLED`; `READY/SERVED → COMPLETED` |
| Chef | `ACCEPTED → PREPARING → READY → SERVED` |
| Customer | Cancellation is controlled by `can_customer_cancel_order`; use its current predicates when constructing cases |

New seated-reservation orders enter `ACCEPTED`. Fulfilment and payment are separate dimensions: do not equate `SERVED`, `COMPLETED`, and `PAID`. Spot-order table release also depends on lifecycle/payment; reservation occupancy depends on the visit lifecycle.

Other invariants:

- Restaurant booking dates use Asia/Kolkata; creation requires a date after today. Duration defaults to 90 minutes and accepts 30–720 minutes; guests accept 1–16. Explicit table selections reject duplicates and incompatible `table_id`/`table_ids` combinations.
- Booking fee = sum of selected tables' base fees + sum of hourly extension rates × each started hour after the first 60 minutes. Historical bookings retain their fee snapshots. `expected_fee_amount`, when supplied, detects a changed quote before payment.
- Preorder payment may be `PAY_AT_DESK` or the same digital method used for the reservation fee. A wallet fee plus Razorpay preorder, or the reverse, is rejected.
- `PENDING_PAYMENT`, `CONFIRMED`, and `SEATED` reservations block overlapping table intervals. Adjacent intervals use strict overlap comparisons. Manually reserved/occupied table flags apply to their local update date.
- Weekly hours can contain up to four periods/day. Date exceptions replace weekly hours. New overnight periods are rejected. Schedule changes affecting active reservations require confirmation and preserve reservation records.
- Customer reservation fee refunds use a 24-hour window from reservation creation, not arrival time. Paid preorder refund eligibility is separate. Manager cancellation requests full refund. Reservation refunds go to a customer wallet, including paid Razorpay bookings.
- Money is calculated with Decimal and stored as snapshots. Food-order tax applies after discount. Never recompute a historical order from the current menu, tax setting, or offer.
- Commission records identify the original source (`RESERVATION_FEE`, `PREORDER`, `FOOD_ORDER`). Generated preorder kitchen orders map back to the original preorder source to avoid double settlement. Refunds reverse the original rate and recipient.
- Digital payment settlement can withhold commission from incoming gross. Desk confirmation requires enough manager wallet balance for commission. Missing active admin or failed ledger/notification work can abort settlement. Refund reversals may make wallets negative when prior earnings were spent.
- Offer preview does not reserve capacity. Checkout validates again. Pending preorder claims count toward customer usage, and cancellation releases relevant usage.
- Unique checkout keys, webhook receipts, source records and row locks provide different forms of deduplication. Sequential retries passing in SQLite do not prove races are safe in PostgreSQL.

## Observed verification baseline

| Check | Observed result |
| --- | --- |
| Frontend `node --test src/lib/*.test.js src/state/*.test.js` | 10 test files passed; these contain helper/reducer assertions, not browser journeys |
| Frontend `npm run build` | Passed; Vite warned about a large JS chunk (about 1.24 MB minified, 358 KB gzip) |
| Backend `venv/bin/python -m unittest discover -s tests -v` | 163 discovered entries: 155 passed, 1 assertion failure, 4 errors, 3 skipped |
| PostgreSQL-specific migration tests | 3 skipped because the explicit PostgreSQL test opt-in was not enabled |
| Browser end-to-end/component harness | No Playwright/Cypress configuration or browser/component test suite found in the inspected projects |
| Coverage report | Not measured; test counts are not coverage percentages |

The first sandboxed backend run stalled in an ASGI/AnyIO test. A bounded run outside the sandbox completed in about six seconds and produced the results above. The original stalled run was interrupted. Full output from the completed run: `/tmp/dinebook-backend-baseline.log` (temporary local artifact).

Known baseline failures/errors:

| Evidence | Meaning / next action |
| --- | --- |
| `test_week1_to_3_validation.FieldValidationTests.test_booking_slots_follow_the_actual_opening_time` | With opening at 09:15, test expects 09:45 accepted and 10:00 rejected. `within_operating_hours` currently accepts both. Confirm the intended 30-minute slot alignment rule, then align availability, slot generation, booking validation and tests. This is an observed implementation/test disagreement, not a resolved product decision. |
| Three `test_table_floor_layout` booking tests error with `AttributeError: 'Depends' object has no attribute 'query'` | Direct calls use the old `create_reservation(payload, customer, db)` signature. Current signature includes `BackgroundTasks` before customer/db. Repair fixtures/calls; these errors do not establish a production HTTP defect. |
| `test_seed_demo` cannot import `app.seed_demo` | Test refers to a module absent from this checkout. Restore intended seed implementation or retire/update the obsolete test. Its two real test methods do not run. |

Test reproducibility issue:

- 19 backend `test_*.py` files exist locally. Seven are tracked, `test_manager_calendar.py` is untracked, and eleven are ignored by `.gitignore`.
- Ignored files: `test_admin_transactions.py`, `test_listing_pagination.py`, `test_manager_registration_fields.py`, `test_manager_registration_phone.py`, `test_manager_review_analytics.py`, `test_offer_code_scope.py`, `test_reservation_email_pass.py`, `test_seed_demo.py`, `test_spot_checkout.py`, `test_table_floor_layout.py`, `test_wallet_notifications.py`.
- A clean checkout will not reproduce this local test inventory. Decide which ignored tests to retain, repair them, and include them in version control before treating this as a shared baseline. Existing ignore rules were preserved during review.
- `package.json` exposes only `test:invoice`; running that script does not run the other frontend test files. No standard full-suite script is currently defined.

## Coverage that already exists

| Existing suite(s) | Useful evidence already present | Remaining boundary |
| --- | --- | --- |
| `test_auto_commission.py` | Digital/desk splits, original-rate refunds, duplicate settlement, missing admin, insufficient funds rollback, webhook/verify ordering, legacy reconciliation | Actual competing PostgreSQL transactions and provider failures |
| `test_order_idempotency.py` | Guest keys, retry conflict/recovery paths, dine-in/takeaway constraints and table release, offer/event deduplication | Some races are simulated; real row-lock contention still needed |
| `test_offer_discounts.py`, local `test_offer_code_scope.py` | Scoped discounts, rounding, duplicate cart lines, reversed usage, pending preorder claims, restaurant-scoped codes | Simultaneous final redemption and edits between preview/checkout |
| `test_reservation_pricing.py` | Extension boundaries, changed quote, multitable debit/refund, saved Razorpay amount, historical PDF amounts | Browser payment interruption and real PostgreSQL migrations |
| `test_week1_to_3_validation.py` | Validation, session invalidation, chef first-login restriction, seating/checkout coupling, callback ordering/signatures | One failing slot rule; full-app middleware/browser behavior |
| `test_preorder_menu.py`, local listing/calendar/layout tests | Global filters/sorts/paging, orderable menu, local calendar dates, availability/layout behavior | Three stale booking calls; user interaction and concurrent edits |
| `test_reviews.py`, local review analytics tests | Ownership, moderation/replies/audit/flags/cooldown, order-linked and restaurant-only review paths | Full browser moderation journey and concurrent submissions |
| Local registration, transaction, wallet notification and email/pass tests | Phone/schema fields, reports, delivery state/attachments, notification formatting | Full onboarding uploads/email retries and external delivery |
| Frontend helper/state test files | Date, pricing, validation, preorder selection, layout, notification dedupe, confirmation and invoice helpers, page reducer | Mounted components, effects, stale requests, cookies, redirects, multi-tab sessions |

## Prioritized remaining scenarios

These are proposed verification cases, not additional claimed failures. “Extend” means some related local regression coverage exists but does not establish the stated boundary. Each case should record role, starting state, request/action, expected final rows/balances, UI outcome and evidence.

P0 = financial integrity, booking exclusivity or access isolation. P1 = core operations and recovery. P2 = usability, reporting and presentation. Use a disposable migrated PostgreSQL database for integration/race tests and provider test mode for external checkout.

| ID | Priority | Scenario and expected assertion | Best next test layer |
| --- | --- | --- | --- |
| B01 | P0 | Two customers choose the same overlapping table; exactly one booking succeeds, losing attempt has no debit/commission/redemption/event | PostgreSQL concurrency |
| B02 | P0 | Multitable bookings contend with overlapping table sets in reversed selection order; no double assignment or indefinite deadlock | PostgreSQL concurrency |
| B03 | P0 | Same customer's parallel wallet spends compete for insufficient total funds; accepted debits never exceed available balance | PostgreSQL concurrency |
| B04 | P0 | Parallel browser verify/webhook deliveries with same and distinct provider event IDs cause one payment/credit/commission | Extend callback tests with PostgreSQL concurrency |
| B05 | P0 | Payment capture arrives after cancellation or provider failure; no resurrected reservation, duplicate charge or silently lost captured funds | Provider stub + PostgreSQL; inspect late-capture policy |
| B06 | P0 | Connection drops after server commit; retry checkout with original key returns original order with one debit/offer/event | HTTP integration + browser |
| B07 | P0 | Customer/manager cancellation races payment confirmation or kitchen handoff; one legal final state and exactly the appropriate refund | PostgreSQL concurrency |
| B08 | P0 | Concurrent final offer redemption through preorder, reserved order and spot order; max usage/per-customer limits remain valid | PostgreSQL concurrency |
| B09 | P0 | Duplicate and competing manager-to-chef transfers; paired entries once, no overspend; wrong manager/chef/key payload rejected | HTTP + PostgreSQL concurrency |
| B10 | P0 | Foreign customer/restaurant IDs across reservation/order/payment/invoice/review/offer/menu/table/notification routes cannot read or mutate another scope | Parameterized full-app HTTP integration |
| B11 | P0 | Sign in to another role in same browser; old portal requests and cached notification/SSE data stop exposing prior identity | Browser with multiple tabs |
| B12 | P0 | Suspension, deactivation or password change while requests/SSE are active revokes access and prevents new writes | Full-app HTTP + browser |
| B13 | P0 | Fault injected between debit, credit, commission, redemption, notification and commit rolls back all state; retries work | Extend transactional fault tests |
| B14 | P0 | Forged signatures, mismatched order/payment ownership, wrong amount/currency, uncaptured payments, secret rotation and malformed/oversized webhook bodies are rejected safely | Full-app HTTP + provider stub |
| B15 | P1 | Abandon Razorpay checkout, reload, then return later; document how pending booking holds are released and how later capture is handled | Browser + explicit product-rule test |
| B16 | P1 | Refund exactly before/at/after 24 hours from creation; fee/preorder components, manager override and commission reversals agree | Frozen-clock integration; extend refund tests |
| B17 | P1 | Opening-relative slots, exact closing fit, adjacent intervals, minimum/maximum duration and midnight in different client timezones | Resolve slot failure; frozen-clock API + browser |
| B18 | P1 | Weekly/date exception create/edit/delete with affected reservations; 409 leaves schedule unchanged, confirmation preserves reservations | HTTP integration + browser |
| B19 | P1 | Table/floor made inactive, moved, resized or deleted while availability is open; stale checkout fails without money effects | API integration + browser |
| B20 | P1 | Menu price/availability/category/variant deletion changes after preview; checkout uses current permitted items; historical order/pass remains stable | Extend snapshot tests + browser |
| B21 | P1 | Every legal/illegal order transition by role; unpaid completion/table occupancy semantics remain consistent across manager and chef views | Parameterized API transition tests |
| B22 | P1 | Seat twice or retry queue-preorder with desk/unpaid, wallet/paid, refunded and legacy preorder states; one kitchen order/source settlement | Extend handoff tests + browser |
| B23 | P1 | Reservation with multiple orders, one cancelled/rejected and one unpaid or unfinished; completion only after all remaining orders satisfy guards | Extend lifecycle tests + browser |
| B24 | P1 | Takeaway prepares, completes, pays and refunds without changing any table; dine-in releases only its own table at appropriate point | Extend spot tests + browser |
| B25 | P1 | Manager onboarding with expired/resend/incorrect verification, duplicate email, partial upload failure and invalid file signatures/sizes | Full-app multipart HTTP + mocked Cloudinary/SMTP |
| B26 | P1 | Two admins approve/reject the same application; one consistent manager/restaurant state, no duplicate notification or credentials | PostgreSQL concurrency + HTTP |
| B27 | P1 | Chef invitation expired/reissued, first password change, staff deactivation, and recovery before invitation acceptance | Full-app HTTP + browser |
| B28 | P1 | Verification/reset code expired, resent, reused or used in a different auth flow; only intended operation allowed and old sessions revoked | Frozen-clock auth HTTP integration |
| B29 | P1 | Google OAuth cancel, state mismatch, provider failure, existing password account and redirect handling | HTTP/provider stub + browser test mode |
| B30 | P1 | SSE reconnect from cursor, duplicate/malformed messages, empty backlog, expired session and capacity exhaustion; REST reconciles current state | SSE integration + browser |
| B31 | P1 | Navigate during requests, rapid filter changes, React effect replay and logout/login; stale responses do not overwrite current page/account | Mounted component/browser |
| B32 | P1 | Confirmation email fails or is retried alongside callback retries; paid booking remains valid, sent marker truthful, attachment totals correct | Extend email tests; concurrent delivery test |
| B33 | P1 | Origin checks, credentialed CORS, streaming body caps, request IDs and rate-limit 429/503 are exercised through `app.main:app` | Full-app middleware integration |
| B34 | P1 | Fresh migration to head and representative existing-data upgrade retain monetary snapshots and enforce current constraints | Disposable PostgreSQL migration suite |
| B35 | P2 | Reviews create/edit/reply/flag/remove/restore across roles; hidden content, 24-hour cooldown, duplicate submission and public counts agree | Extend review tests + browser |
| B36 | P2 | Calendar/report filters/sort/page totals use the same scope; local midnight and equal-sort-key pagination stay stable | Extend reports API + browser |
| B37 | P2 | Invoice/pass print/download, long names, multitable labels and Unicode; values match paid snapshots | Browser/PDF visual check |
| B38 | P2 | Mobile booking/table picker/dialogs/keyboard navigation, required fields, focus and error recovery remain usable | Browser accessibility/responsive checks |
| B39 | P2 | Notification bell/unread counts/toasts after reconnect, mark-read, role switch and repeated event | Component/browser |
| B40 | P2 | Production load and navigation with current large bundle; lazy route loading candidate validated with measured timings | Browser performance profile |

For B15, `PENDING_PAYMENT` blocks availability and no automated pending-reservation expiry worker was found in the inspected app source. Whether holds should expire, and what happens to a subsequent capture, needs an explicit rule. Do not assume eventual release from the current state names.

## Execution order and completion evidence

1. Repair the baseline: obsolete booking calls, missing seed import, and the opening-relative slot rule. Include retained ignored tests in Git; expose repeatable full-suite commands. Keep product-rule decisions separate from fixture repairs.
2. Add a full-app API fixture with dependency overrides and provider stubs; use it for role/ownership, auth, validation and middleware behavior. Current direct handler tests bypass some HTTP/dependency behavior.
3. Add isolated PostgreSQL race/migration tests for B01–B14 and B34 with deterministic barriers/timeouts and cleanup. Assert final ledger/redemption/event rows, not only response codes.
4. Add a small browser smoke suite with distinct role contexts: onboard/approve/setup → wallet booking → seat/preorder/additional order → chef fulfilment → desk settlement → visit completion; then cancellation/refund and takeaway variants.
5. Expand browser recovery/state tests and the P1/P2 matrix. Record pass/fail/not-run per scenario and the commit/working-tree snapshot used.

Before treating a journey as verified, capture response plus final domain state, correct wallet/commission amounts and cardinality, table occupancy, offer usage, and visible portal state. For rejected operations, prove relevant state stayed unchanged. A green helper suite or successful build alone does not establish these outcomes.

## Documentation disagreements to resolve

- Frontend README describes fetch; current shared request helper is Axios.
- Backend README describes a 90-minute reservation duration without the current 30–720-minute input range and per-started-hour extension fees.
- Backend README says reviews require a completed order; implementation/tests also allow a restaurant-only review without an order.
- Backend README says admin does not subscribe to SSE and event data contains status fields only. Current stream authorizes admins and emits persisted `row.data`, including richer event/notification/transfer fields. Validate the intended public event contract rather than relying on that prose.
- Backend README's operating-hours migration command references an old `Backend/src` layout.

Treat code, tests and intended product rules as separate evidence until these disagreements are reconciled.
