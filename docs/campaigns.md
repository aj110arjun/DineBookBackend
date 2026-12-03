# Promotional campaigns

Time-limited campaigns (Diwali Special, Weekend Specials, a restaurant's own
promotion …) shown on the customer portal with a live countdown, optionally
carrying a discount on the **reservation fee**.

## Why a new table instead of extending `food_order_offers`

`FoodOrderOffer` is a restaurant-only, item/category-scoped cart discount used by
food orders and preorders (unique code per restaurant, `restaurant_id NOT NULL`,
automatic best-offer selection). Campaigns differ in audience (platform-wide *or*
one restaurant), target (reservation fee) and presentation (banner, terms,
countdown). Making `food_order_offers.restaurant_id` nullable would change the
cart, preorder, AI-tool and manager-offer code paths. Campaigns therefore live in
`promotional_campaigns` and reuse `OfferDiscountType` values. Food offers are
unchanged and never stack with campaigns (different amounts: food vs fee).

## Data model (`app/models/campaigns.py`, migration `0060_promotional_campaigns`)

| Column | Notes |
| --- | --- |
| `title`, `description`, `terms_and_conditions` | text shown to customers |
| `banner_image_url`, `banner_public_id` | Cloudinary upload (`dinebook/campaign-banners/<id>`) |
| `campaign_type` | `FESTIVAL`, `SEASONAL`, `WEEKEND`, `FLASH_SALE`, `RESTAURANT`, `CUSTOM` |
| `discount_type`, `discount_value`, `max_discount` | optional; both or neither; % ≤ 100; cap only for % |
| `minimum_booking_amount` | compared with the server-priced fee |
| `coupon_code` | optional; unique case-insensitively across the platform |
| `max_redemptions`, `per_customer_limit` | optional limits |
| `starts_at`, `expires_at` | `timestamptz`, `expires_at > starts_at` |
| `is_active` | manual switch; **status is derived**, not stored |
| `restaurant_id` | `NULL` = platform-wide |

Status = `INACTIVE` if switched off, else `SCHEDULED` / `ACTIVE` / `EXPIRED` from the
half-open window `starts_at <= now < expires_at` on the server's UTC clock. A
stored status would need a job to stay correct; the derived one cannot go stale.

Reservations gain `campaign_id` (FK, `SET NULL`), `campaign_code`,
`campaign_title`, `campaign_discount_amount` (default 0) and
`fee_before_discount`. **`fee_amount` remains the amount charged** (after the
discount), so payment verification, webhooks, refunds, the restaurant ledger,
revenue and transaction lists keep working unchanged.

Indexes: `uq_promotional_campaigns_coupon_code (upper(coupon_code)) WHERE coupon_code IS NOT NULL`,
`ix_promotional_campaigns_active_expires (is_active, expires_at, starts_at)` (customer
listing), `ix_promotional_campaigns_restaurant_expires (restaurant_id, expires_at)`
(manager scope), `ix_reservations_campaign_user (campaign_id, user_id) WHERE campaign_id IS NOT NULL`
(redemption counts).

## API

| Method & path | Who | Notes |
| --- | --- | --- |
| `GET /api/customer/campaigns?status=CURRENT\|ACTIVE\|UPCOMING&restaurant_id=&page=&page_size=` | anyone | never lists expired/inactive campaigns or those of non-approved restaurants; with `restaurant_id`, returns that restaurant's + platform-wide ones; returns `server_time` |
| `GET /api/customer/campaigns/{id}` | anyone | detail (an expired one shows `EXPIRED`); inactive → 404 |
| `POST /api/customer/campaigns/quote` | customer | prices the fee from `table_ids` + `duration_minutes` on the server and returns `valid`, `reason`, `discount_amount` |
| `GET/POST /api/admin/campaigns`, `GET/PATCH/DELETE /api/admin/campaigns/{id}`, `POST/DELETE …/{id}/banner` | admin | all campaigns; `restaurant_id` chooses the audience; filters `status`, `scope`, `restaurant_id`, `search` |
| same under `/api/manager/campaigns` | manager | only their restaurant's campaigns (404 otherwise); `restaurant_id` is forced; moving to another audience → 403 |

`DELETE` is refused (409) once a campaign was used on a booking — deactivate it
instead. Duplicate coupon codes and the same title for the same audience in an
overlapping window → 409. Naive datetimes → 422 (send an offset).

## Booking integration

`ReservationCreate` accepts `campaign_id` and/or `campaign_code`. In
`create_reservation`:

1. After the preorder offer (if any) and **before** the table locks, the
   campaign row is locked `FOR UPDATE` and validated: exists, code supplied if
   it has one, active on the server clock, valid at this restaurant, has a
   discount, redemption limits not reached. Lock order is now
   *reservation → offers → campaign → tables → wallet → restaurant*.
2. After the tables are locked and the fee is priced (and the existing
   `expected_fee_amount` 409 check on the **gross** fee), the minimum amount is
   checked and the discount computed; `fee_amount` becomes the net fee.
3. If the remaining online amount is below ₹1 with Razorpay → 422 (use the
   wallet). A wallet booking of ₹0 is confirmed without a debit.

Redemptions are *counted* (reservations holding the campaign whose status is not
`CANCELLED`/`EXPIRED`/`REJECTED`) rather than stored as a counter, so
cancellations, hold expiry and rejections release a redemption without touching
the reservation state machine. The row lock serialises concurrent claims; the
test `test_concurrent_bookings_cannot_exceed_the_redemption_limit` fails if the
lock is removed (checked by mutation).

The discount never changes: table selection, recommendations, availability,
overlap detection, capacity checks, hold expiry, payment application or refunds.
`seating_layout.py`, `table_recommendation.py`, `table_availability.py`,
`reservation_booking.py` and `reservation_pricing.py` are untouched.

## Known limitations / decisions for the owner

* A platform-wide campaign is funded by the restaurant: its ledger receives the
  discounted fee (commission on the net amount). Platform-funded discounts would
  need a compensating ledger entry — a product decision.
* A booking whose hold expired and is then confirmed by a late payment keeps its
  discount even if the campaign filled up meanwhile (it was valid when booked).
* Campaigns apply to the reservation fee only, not to food orders/preorders.
* The admin audience picker lists the first 100 approved restaurants by name.
