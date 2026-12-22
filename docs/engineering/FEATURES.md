# Feature reference

Operational details moved out of the README. Endpoint shapes are in the generated `/docs`.

## Request middleware and rate limits

Responses over 1 KiB are gzip-compressed (SSE streams are not). Middleware counts body bytes as they arrive, rejects unsupported methods, logs request ID/status/duration without request data, and returns a generic error with the request ID on unexpected failures.

Rate limits use PostgreSQL counters shared across workers, per client IP, fixed 60-second windows: login 10, account recovery 6, other auth writes 20, booking/payment writes 30, discovery 180, other writes 180, other reads 600. Razorpay webhooks and event streams are excluded. Limited requests get `429` with `Retry-After`; if counters are unavailable, limited routes return `503`. Configure Uvicorn to trust forwarded addresses only from your reverse proxy, or all proxied requests share one IP.

## Operating hours

- Manager: `/api/manager/operating-hours` (weekly schedules and date exceptions)
- Chef (read-only): `/api/chef/service-hours`
- Public: `/api/customer/restaurants/{restaurant_id}/operating-hours`
- Admin: `/api/admin/restaurants/{restaurant_id}/`

Exceptions replace weekly hours for their date range; overlaps are rejected. Changes that conflict with active reservations need explicit confirmation. Timezone is Asia/Kolkata, 30-minute slots, 90-minute reservations. Overnight periods are not supported.

## Google sign-in

Add the frontend callback URL to the OAuth client's redirect URIs — locally `http://localhost:5173/api/auth/customer/google/callback`, or the equivalent HTTPS/ngrok origin. It is served through the frontend `/api` proxy so the cookie stays same-origin. Scopes: `openid`, `email`, `profile` only.

## Wallet top-ups and Razorpay webhooks

Top-ups create Razorpay orders server-side and credit the wallet only after the signature and captured amount are verified. Use Razorpay test keys locally.

`POST /api/webhooks/razorpay`: set the dashboard webhook secret as `RAZORPAY_WEBHOOK_SECRET` and subscribe only to `payment.captured`. The handler checks `X-Razorpay-Signature` (HMAC-SHA256 over raw bytes), requires `X-Razorpay-Event-Id`, and commits the event ID with the wallet transaction so duplicates are acknowledged without a second credit. Raw bodies are never logged. Keep `RAZORPAY_WEBHOOK_PREVIOUS_SECRET` during rotation. Don't delete webhook receipts while Razorpay can retry.

## Real-time events (SSE)

`GET /api/events/stream` is cookie-authenticated and checks role, active account, origin and customer/restaurant scope. Events are persisted with the related record and delivered after commit:

```json
{"event_id":"uuid","event_type":"order.status_changed","schema_version":1,"occurred_at":"ISO-8601","resource_id":"resource-id","data":{"status":"READY","payment_status":"PAID"}}
```

Event types: `order.status_changed`, `booking.updated`, `payment.status_changed`. The stream polls the event table every two seconds (no Redis). Clients refetch REST on each event and on reconnect. Configure proxies not to buffer `text/event-stream`. `realtime_events` has no automatic pruning yet.

## Reviews

One review per customer per restaurant, tied to a completed order.

| Portal | Endpoints |
| --- | --- |
| Customer | `GET/POST /api/customer/reviews`, `PATCH /api/customer/reviews/{review_id}`, `POST /api/customer/reviews/{review_id}/flags` |
| Public | `GET /api/reviews/restaurants/{restaurant_id}` |
| Chef | `GET /api/chef/reviews` |
| Manager | `GET /api/manager/reviews`, `PUT /api/manager/reviews/{review_id}/reply` |
| Admin | `GET /api/admin/reviews`, `POST /api/admin/reviews/{review_id}/actions` |

Moderation actions: `APPROVE`, `REJECT`, `HIDE`, `RESTORE`, `DISMISS_FLAG`. Reject, hide and restore need a reason. Status changes create an immutable audit event.

## Offers

- Manager: `/api/manager/orders/offers` (list, get, summary, create, update, `PATCH ?is_active=false`, `/{id}/redemptions`). No hard delete.
- Customer: `GET /api/customer/orders/offers?restaurant_id=`, `POST /api/customer/orders/offers/validate`. Apply with `offer_code` at checkout.
- Admin (read-only): `/api/admin/orders/offers`, `/statistics`, `/api/admin/orders/offer-redemptions`.

One offer per order. Item/category scope counts only matching items; minimum spend uses that eligible subtotal. Percentage discounts cap at `max_discount`; all discounts cap at the eligible subtotal. `ORDER_TAX_PERCENT` applies after the discount. Checkout locks the offer row, checks global and per-customer limits, and inserts order + redemption in one transaction. Cancellation/rejection reverses the redemption.

## Food images

JPEG, PNG or WebP up to 10 MB, signature-checked, one Cloudinary image per dish (`food_images`), exposed as `image_url`. Migration `0023_single_food_image` kept one image per dish; detached legacy Cloudinary files are not deleted automatically.

## Notifications

`/api/notifications` (filters: `limit`, `offset`, `unread`, `category`, `priority`), `/unread-count`, `/{id}`, `PATCH /{id}/read`, `PATCH /read-all`, `DELETE /{id}`, `GET/PATCH /preferences`. Written in the same transaction as the triggering change and pushed over SSE. Reservation reminders and staff/reconciliation alerts are not wired up yet.

## Automatic admin commission

Confirmed reservation fees, preorders and food orders settle commission in the payment's transaction: digital payments credit the manager gross, debit commission, and credit the oldest active admin. Desk confirmations transfer only commission and need sufficient manager funds. Full refunds reverse the original recorded commission (wallets may go negative). The old `POST /api/manager/revenue/commission-payouts` returns 410.

Reconciling older paid transactions (pause payments first):

```bash
venv/bin/python -m app.reconcile_commissions                                  # preview, rolls back
venv/bin/python -m app.reconcile_commissions --backfill-rate 10               # preview with fallback rate
venv/bin/python -m app.reconcile_commissions --backfill-rate 10 --apply
```

Only use one fallback rate if all historical payments used it. Repeating never double-transfers. Tests: `venv/bin/python -m unittest tests.test_auto_commission -v`.
