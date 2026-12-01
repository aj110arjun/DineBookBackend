# Authentication and authorization

## Session

* One HTTP-only cookie for every portal: `dinebook_access_token`
  (`SameSite=Lax`, `Secure` when `AUTH_COOKIE_SECURE=true`, `Path=/`,
  lifetime `JWT_EXPIRE_MINUTES`, default 7 days).
* The value is an HS256 JWT signed with `JWT_SECRET_KEY`, with `sub` (user id),
  `iat`, `exp`, `iss`, `aud`, `typ=access` and optional `auth_method`
  (`password`/`google`). Verification is constant-time and checks every claim
  (`app/core/security.py`).
* Tokens issued before `users.password_changed_at` are rejected
  (`session_is_current`), so a password change or reset signs out other devices.
* Signing in to one portal replaces the cookie for all portals.

## Portal dependencies (`app/dependencies/auth.py`)

| Dependency | Role | Wrong role | Extra rules |
| --- | --- | --- | --- |
| `current_customer` | CUSTOMER | 401 | sets `auth_method`, `can_change_password` (false for Google) |
| `current_manager` | MANAGER | 401 | restaurant `SUSPENDED` → 403 "…suspended…" |
| `current_chef` | CHEF | 401 | restaurant suspended → 403; `must_change_password` → 403 except `/api/chef/me` and change-password |
| `require_admin` / `current_admin` | ADMIN | **403** | — |

All of them reload the user from the database and require
`status=ACTIVE`, `is_active`, `email_verified`. The old import paths
(`app.routers.auth.*_auth`) re-export the same objects.

Frontend contract: 401/403 mean "signed out of this portal"; a 403 whose
`detail` contains "suspended" shows the suspended-restaurant screen. Session
checks call `/api/customer/me`, `/api/auth/manager/me`, `/api/auth/admin/me`,
`/api/chef/me`.

## Tenant isolation

* Managers own one restaurant (`restaurants.manager_id`); chefs belong to a
  manager (`users.manager_id`). Every manager/chef query filters by that
  restaurant; another tenant's id returns **404**, not 403.
* Customers only see their own reservations, orders, wallet and AI history.
* Covered by tests: `test_auth_roles.py`, `test_reservations.py`,
  `test_floors_tables.py`, `test_reservation_payments.py`.

## Sign-in flows

* Password login per portal (`/api/auth/{customer,manager,chef,admin}/login`),
  argon2 hashes, generic "Invalid email or password." on failure.
* Customers verify their e-mail with a 6-digit code (2-minute expiry) before
  signing in; password reset uses the same code mechanism.
* Google OAuth (customers only): `/api/auth/customer/google/login` sets a
  random `state` and the approved parent origin in short-lived HTTP-only
  cookies; the callback compares `state` in constant time, exchanges the code
  server-side against the configured redirect URI, checks `aud`/`iss` and
  `email_verified`, and posts only a status string to the opener window.

## CSRF and CORS

* Non-GET requests with an `Origin` outside `FRONTEND_URL`/`FRONTEND_PUBLIC_URL`
  or with `Sec-Fetch-Site: cross-site` are rejected with 403 before routing.
* CORS allows exactly those origins with credentials; no wildcard.
* Production must set both origins to the HTTPS frontend (see AUD-001).

## Rate limits

Per client IP, fixed 60-second windows stored in PostgreSQL: login 10, account
recovery 6, other auth writes 20, booking/payment writes 30, AI 20, restaurant
search/browse 120/180, other writes 180, reads 600. Behind Nginx, run Uvicorn
with `--proxy-headers --forwarded-allow-ips=<nginx address>` so the real client
IP is used.

## Open items

* Six-digit codes have no per-code attempt counter (needs an `attempts`
  column — migration proposal in [DATABASE.md](DATABASE.md)).
* `verify-email`/`resend-verification` reveal whether an e-mail has a customer
  account (404); login timing differs for unknown e-mails.
