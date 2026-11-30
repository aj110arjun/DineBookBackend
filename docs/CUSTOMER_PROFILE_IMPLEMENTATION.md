# Customer profile implementation

Implemented the existing `/customer/profile` route using DineBook's customer cookie/JWT authentication, Redux, shared request client, confirmation dialog, design tokens, SQLAlchemy users table, and Cloudinary upload/delete utilities. No new runtime dependencies were added. No commits or pushes were made.

## Behavior

- Authenticated customers see their actual name, email, optional phone, avatar/default icon, and account creation date. The previous stock portrait and unpersisted birth-date/gender controls were removed.
- Edit Profile creates a draft. Save Changes persists permitted fields; Cancel discards the draft and pending photo changes. Empty phone input clears the optional number.
- Names follow registration's punctuation/length rules and whitespace normalization. Phone numbers reuse the existing international and +91 validation convention, with a 20-character storage limit.
- JPEG, PNG, and WebP photos reuse the existing image crop dialog with positioning and zoom. Confirming a square crop creates a 512×512 JPEG draft; only Save Changes uploads it. Canceling the cropper preserves the previous draft. Photos support local preview, replacement, and confirmed removal on Save Changes. Files are limited to 5 MiB; Pillow verifies format and decodes image content, with a 20-megapixel safety limit.
- Replacements and removals use stored provider IDs. Database writes precede old-photo deletion; failed uploads/database writes clean up newly uploaded images. Concurrent avatar writes refresh the current row under a PostgreSQL row lock. Cleanup failures are logged without turning a successful profile save into an error.
- Email remains read-only. Registration verification is not an email-change workflow; `can_change_email` is now consistently false.
- Shared customer state updates the header name/avatar after each successful response. A late profile save cannot restore a signed-out or different account. Authentication checks share an in-flight request during React effect replay; profile rendering reuses that response rather than fetching the same identity again.
- Profile validation errors, service failures, success messages, loading states, disabled submitting controls, and account-load retry are provided. A 401 redirects through the existing sign-in flow; other profile errors remain visible.
- Existing dining preferences and notification settings remain local to the device. Default dietary/cuisine selections are empty rather than fabricated customer choices.
- Styling uses the existing account layout, responsive breakpoints, and light/dark design tokens.

## API

| Method | Endpoint | Behavior |
| --- | --- | --- |
| GET | `/api/customer/profile` | Return the authenticated customer's public profile |
| PATCH | `/api/customer/profile` | Update only `name` and/or `phone` |
| POST | `/api/customer/profile/avatar` | Multipart upload using the `image` field |
| DELETE | `/api/customer/profile/avatar` | Idempotently remove the authenticated customer's avatar |
| GET | `/api/customer/me` | Existing endpoint reused for authentication and profile loading; now includes phone, avatar URL, and creation timestamp |

Every profile endpoint uses `current_customer` and the existing `get_db` dependency. Existing authentication rejects non-customer, inactive, suspended, unverified, invalid-token, and revoked-session requests with 401. Profile PATCH rejects unknown fields with 422, including IDs, email, passwords, roles, status, and image references. Public schemas do not expose password hashes or Cloudinary public IDs. Existing origin protection and no-store response headers also cover the new routes.

## Database and deployment

Migration: `0052_customer_profile`, following `0051_restaurant_offer_codes`.

The migration adds nullable `users.phone VARCHAR(20)`, `users.avatar_url VARCHAR(2048)`, and `users.avatar_public_id VARCHAR(255)`. Existing name, email, and timestamps are reused. There is no profile table, data backfill, record deletion, or change to unrelated tables.

Apply the migration **before starting the updated backend**, from `/home/arjun-aj/Documents/DineBook/DineBookBackend`:

```bash
venv/bin/alembic upgrade head
```

No migration was applied to the application's PostgreSQL database during this implementation. The upgraded model selects the new columns, so this deployment step is required for existing accounts and other portals as well.

Existing Cloudinary credentials are configured in this environment. New deployments need the existing backend-only `CLOUDINARY_CLOUD_NAME`, `CLOUDINARY_API_KEY`, and `CLOUDINARY_API_SECRET` settings. Missing configuration yields a friendly 503 for photo uploads; text profile updates continue to work. No secrets were added to frontend code.

## Created files

- [Profile router](/home/arjun-aj/Documents/DineBook/DineBookBackend/app/routers/customer/customer_profile.py)
- [Profile service and image validation](/home/arjun-aj/Documents/DineBook/DineBookBackend/app/services/customer_profile.py)
- [Alembic migration](/home/arjun-aj/Documents/DineBook/DineBookBackend/alembic/versions/0052_customer_profile.py)
- [Backend API and migration tests](/home/arjun-aj/Documents/DineBook/DineBookBackend/tests/test_customer_profile.py)
- [Frontend validation and save orchestration](/home/arjun-aj/Documents/DineBook/DineBook/src/lib/customerProfile.js)
- [Frontend profile tests](/home/arjun-aj/Documents/DineBook/DineBook/src/lib/customerProfile.test.js)
- [Shared customer identity reducer](/home/arjun-aj/Documents/DineBook/DineBook/src/state/customerSession.js)
- [Shared identity tests](/home/arjun-aj/Documents/DineBook/DineBook/src/state/customerSession.test.js)
- [This report](/home/arjun-aj/Documents/DineBook/docs/CUSTOMER_PROFILE_IMPLEMENTATION.md)

## Modified files

- [User model](/home/arjun-aj/Documents/DineBook/DineBookBackend/app/models/user.py): optional contact and managed image references.
- [Customer schemas](/home/arjun-aj/Documents/DineBook/DineBookBackend/app/schemas/customer.py): explicit public fields and strict update validation.
- [Customer authentication](/home/arjun-aj/Documents/DineBook/DineBookBackend/app/routers/auth/customer_auth.py): truthful email-change capability.
- [Backend application](/home/arjun-aj/Documents/DineBook/DineBookBackend/app/main.py): profile router registration.
- [Backend ignore rules](/home/arjun-aj/Documents/DineBook/DineBookBackend/.gitignore): retain the new test file in version control.
- [Customer profile page](/home/arjun-aj/Documents/DineBook/DineBook/src/pages/customer/CustomerProfilePage.jsx): persisted profile and photo flows.
- [Account styles](/home/arjun-aj/Documents/DineBook/DineBook/src/assets/css/CustomerProfilePage.css): responsive edit controls, avatar, validation, and theme styling.
- [Customer route guard](/home/arjun-aj/Documents/DineBook/DineBook/src/components/auth/ProtectedRoute.jsx): populate shared identity, deduplicate concurrent checks, and retry service errors.
- [Existing image cropper](/home/arjun-aj/Documents/DineBook/DineBook/src/components/manager/ImageCropDialog.jsx): reuse for profile photos and derive preview alt text from the dialog title.
- [Customer header](/home/arjun-aj/Documents/DineBook/DineBook/src/components/landing/CustomerHeader.jsx): use the matching shared customer and avatar; remove an existing unused sign-out function.
- [Shared API client](/home/arjun-aj/Documents/DineBook/DineBook/src/lib/authApi.js): retain HTTP status for authentication handling and network-error cause.
- [Redux store](/home/arjun-aj/Documents/DineBook/DineBook/src/state/store.js): register shared customer state.

## Verification

| Check | Result |
| --- | --- |
| `venv/bin/python -m unittest tests.test_customer_profile -v` | 11 passed: full-app routing/auth/origin checks, persisted updates, strict validation, ownership, real image parsing, provider/database rollback behavior, and migration preservation |
| `node src/lib/customerProfile.test.js` | 8 passed: drafts/cancel restoration, validation, changed-field requests, upload/removal, error propagation, and partial-save retry |
| `node src/state/customerSession.test.js` | 2 passed: shared subscriptions and late-response protection |
| `node --test src/lib/*.test.js src/state/*.test.js` | All 12 test files passed |
| `npm run build` | Passed; existing large-bundle warning remains (about 1.25 MB minified JS) |
| ESLint using the existing project configuration on the 9 profile/authentication JavaScript/JSX files | Passed with ESLint 10.14.0 and React Hooks plugin 7.1.1, installed temporarily; no project dependency changes |
| Python compilation and Git whitespace checks | Passed in both repositories |
| Alembic heads and PostgreSQL offline SQL generation for `0051` → `0052` | Passed; one migration head and only the three expected column additions |
| Migration upgrade/downgrade against isolated SQLite data | Passed; existing user and unrelated rows retained, new fields nullable |
| Browser at `/customer/profile` with disposable SQLite records and mocked Cloudinary | Verified edit, inline validation, cancel, persisted save, immediate header rename, photo selection/preview/upload, confirmation/removal, and retained values after reload |
| Profile cropping browser follow-up | Verified crop cancellation, zoom and positioning, preservation of an earlier preview, a 512×512 cropped preview, and a captured JPEG upload of exactly 512×512 pixels. The crop dialog fits the 390×844 mobile viewport. Build, profile-page lint, and all 12 frontend test files pass. |
| Responsive/theme browser checks | Verified desktop and 390px mobile layout; mobile had no horizontal overflow. Dark input foreground/background contrast was checked. Screenshots saved below. |
| Full backend suite | 174 entries: 166 passed, 1 failed, 4 errors, 3 skipped |

The five full-suite problems match the existing baseline in [the testing map](/home/arjun-aj/Documents/DineBook/docs/CODEBASE_AND_TESTING_MAP.md): the opening-relative booking-slot assertion, three obsolete positional `create_reservation` calls, and an import of the missing `app.seed_demo` module. PostgreSQL opt-in tests remain skipped. Full regression output: [backend test log](/tmp/dinebook-profile-backend-tests.log).

The sandbox causes the ASGI/AnyIO runner to time out; backend HTTP tests were successfully rerun outside it. The system ESLint 6 cannot load the repository's modern configuration, and its referenced packages are absent from project dependencies; validation used temporary tools under `/tmp/dinebook-profile-lint` with an unchanged copy of that configuration.

## Remaining verification limits

- PostgreSQL migration application and live PostgreSQL profile/concurrent-upload verification remain deployment checks. API persistence tests used isolated SQLite, and generated migration SQL targets PostgreSQL.
- Cloudinary calls were mocked. Real provider delivery/deletion was not exercised. Detached-photo cleanup is best-effort and logged; no background retry worker was introduced.
- Profile text and avatar changes use separate requests. If the text save succeeds and the photo fails, saved details remain visible and the page reports the partial success; retry sends the outstanding photo change.
- The repository's unrelated regression failures and existing bundle-size warning remain unresolved.

Screenshots from disposable test data: [desktop](/tmp/dinebook-profile-desktop.jpg), [mobile dark theme](/tmp/dinebook-profile-mobile-dark.jpg). The temporary preview servers were stopped and the browser viewport override was reset.
