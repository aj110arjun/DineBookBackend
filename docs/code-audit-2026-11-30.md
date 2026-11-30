# DineBook engineering audit — 2026-11-30

## Scope and method

This is an evidence-based audit of the two application repositories:

- `DineBook/`: React 18, Vite, JavaScript, React Router, React Query.
- `DineBookBackend/`: FastAPI, SQLAlchemy, Alembic, PostgreSQL, JWT cookie sessions.

The audit inventoried the project structure (238 frontend modules; 253 backend,
test, and migration Python files; 70 Alembic revisions), inspected the bootstrap,
configuration, authentication, authorization, middleware, webhook, model,
migration, routing, test, and build/tooling layers, and ran the commands listed
below. It does not claim manual, line-by-line review of every one of the 491
source files; follow-up review should prioritize the oversized modules identified
in the architecture section.

## Architecture summary

The project is a two-repository application:

1. The Vite SPA owns customer, manager, chef, and administrator pages.
2. The FastAPI backend owns role-scoped API routers, SQLAlchemy models,
   migrations, transactional services, and an HTTP-only JWT cookie.
3. Authorization is role-specific: `current_customer`, `current_manager`,
   `current_chef`, and `require_admin` validate the token subject against the
   database and current account state.
4. PostgreSQL is the system of record. Alembic has one linear head
   (`3389cfbd9f40`), and the initial user enum already contains `ADMIN`.

This is broadly a sensible modular layout. The strongest separation is around
models, schemas, services, and role-specific routers. The main architectural
debt is several route/page modules that combine rendering/transport/validation
or request/business/query logic at a very large scale.

## Findings

| ID | Severity | Location | Finding and recommendation |
| --- | --- | --- | --- |
| AUD-001 | High | Production backend environment; `app/main.py:155-165` | The observed production admin-login request from `https://dinebook.arjun-aj.in` was blocked by CORS because the API did not emit `Access-Control-Allow-Origin` for that origin. Set `FRONTEND_URL` and `FRONTEND_PUBLIC_URL` to the HTTPS production frontend origin, set `APP_ENV=production` and `AUTH_COOKIE_SECURE=true`, then restart the backend. Verify an `OPTIONS /api/auth/admin/login` preflight before release. Do not add a wildcard origin: credentialed cookies require an explicit origin. |
| AUD-002 | Medium | `DineBook/package.json`, `DineBook/eslint.config.js` | ESLint is configured but neither `eslint` nor the configured `@eslint/js`, `globals`, `eslint-plugin-react-hooks`, and `eslint-plugin-react-refresh` dependencies are declared/installed. There is also no `lint` script. Restore a reproducible lint toolchain in a deliberate dependency update and enforce it in CI. |
| AUD-003 | Medium | `DineBookBackend/tests/test_admin_dashboard.py:278-286` | The custom ASGI test receive function repeatedly returns an HTTP request and the first API test hangs under the installed runtime. Its authorization expectation also predates the explicit 403-for-authenticated-non-admin policy. Replace it with a maintained ASGI test client or a receive function that emits one request and then disconnects; update non-admin assertions to 403. The file is currently ignored by repository rules, so it needs an explicit tracking decision first. |
| AUD-004 | Medium | `DineBook/src/features/customer/CustomerReservationPage.jsx`; `DineBook/src/features/manager/ManagerRegisterPage.jsx`; `DineBook/src/features/manager/ManagerReservationsPage.jsx`; `DineBookBackend/app/routers/restaurants/reservations.py`; `DineBookBackend/app/routers/commerce/orders.py` | These modules range from 1,471 to 2,755 lines and combine multiple responsibilities. They are difficult to reason about, test, and safely modify. Split incrementally by existing workflow boundaries (form sections, request adapters, query helpers, serializers, and domain services), keeping routes and response contracts unchanged. |
| AUD-005 | Low | `DineBook/vite.config.js`; build output | Production build succeeds but produces one 1.51 MB unminified / 435 KB gzip JavaScript entry chunk and 781 KB CSS. Introduce route-level lazy loading for portal pages and review CSS composition. Measure before changing vendor chunking. |
| AUD-006 | Low | `DineBookBackend/app/routers/auth/*_auth.py` and role-specific routers | Authentication dependencies reside in router modules, so many unrelated routers/services import from transport-layer modules. Move shared session/role dependencies to a neutral `app/dependencies/auth.py` module in a planned refactor, preserving current import aliases during migration. |
| AUD-007 | Low | `DineBookBackend/app/core/config.py:20-66` | Several secret settings are plain `str` fields while only `ollama_api_key` uses `SecretStr`. Convert server-only credentials to `SecretStr` when touching configuration so accidental settings logging/redaction is safer. This is defense-in-depth; no secret was found in tracked source. |

## Security and authorization assessment

Positive controls verified:

- Passwords use `pwdlib.PasswordHash.recommended()` and verification catches
  invalid hashes without exposing secrets.
- JWTs use HS256 signatures, issuer/audience/type checks, expiry checks, and
  password-change session invalidation.
- Session cookies are HTTP-only, `SameSite=Lax`, and use the configured secure
  flag. Production startup rejects a weak JWT secret and insecure cookie flag.
- Role and account state are resolved from the database after token decoding;
  authorization is not based solely on a token role claim.
- Razorpay webhooks validate HMAC signatures, bound request size, and persist
  provider event IDs for idempotency.
- Request middleware applies request-size limits, rate limiting, generic 500
  errors, security response headers, and structured request logging without
  request bodies.

The CORS deployment fault in AUD-001 is presently the most urgent production
issue. No source-code credential was included in this report.

## Database and API assessment

- `UserRole.ADMIN` exists in both the SQLAlchemy enum and the initial Alembic
  migration; no migration is required for the administrator feature.
- The Alembic graph has one head, so there is no migration branch conflict.
- User email is unique, role/status has an index, and foreign keys are present
  in the reviewed user model.
- The newly added admin provisioner is idempotent, uses the existing password
  policy and hash implementation, and rejects conversion of another role’s
  email address.
- The reusable `require_admin` dependency returns 401 for missing/invalid/
  inactive sessions and 403 for authenticated non-admin roles. Existing
  `current_admin` imports remain compatible via an alias.

## Changes made during this audit

- Fixed `DineBook/src/lib/uiExperience.test.js` so its SSR test bundle is
  created beside `node_modules`, not inside it; Node can now resolve package
  dependencies.
- Updated its PageTransition source extraction marker to match the current JSX
  formatting. This repairs the test harness only; no UI behavior changed.

Pre-existing uncommitted backend admin-auth/provisioning changes were preserved
and are not represented as audit-created changes.

## Verification

Successful:

```bash
cd DineBook
node --test src/lib/*.test.js          # 39/39 test files passed
npm run build                          # passed

cd ../DineBookBackend
venv/bin/python -m unittest tests.test_admin_auth  # 5 tests passed
venv/bin/python -m unittest tests.test_auto_commission  # 26 tests passed
venv/bin/python -m compileall -q app   # passed
venv/bin/alembic heads                  # one head: 3389cfbd9f40
```

Blocked:

```bash
venv/bin/python -m unittest tests.test_admin_dashboard
```

This exceeded 10 seconds on its first custom-ASGI API test, as described in
AUD-003. No tests were removed, skipped, or weakened.

## Quality scorecard

| Area | Score | Basis |
| --- | ---: | --- |
| Code quality | 72/100 | Clear domain modules and validation, offset by several very large mixed-responsibility files and inconsistent formatting/tool enforcement. |
| Architecture | 74/100 | Sensible frontend/backend and domain boundaries; router-layer auth dependencies and monolithic workflow modules need gradual extraction. |
| Security | 78/100 | Strong password/JWT/webhook/request controls; production CORS configuration is currently broken and must be corrected. |
| Maintainability | 67/100 | Broad feature coverage and tests, but oversized files, no reproducible lint command, and ignored tests reduce safe change velocity. |
| Performance | 73/100 | Pagination, indexes, gzip, and bounded requests exist; the SPA bundle is materially large and deserves measured code splitting. |
| Testing | 70/100 | Frontend suite is green and targeted backend tests pass; the full backend suite is not currently reproducible because of the ASGI harness hang. |
| Documentation | 76/100 | Feature documentation and environment examples exist; production deployment/runbook and enforced quality commands are incomplete. |

## Recommended next order of work

1. Correct production CORS/cookie environment values and verify login preflight.
2. Repair and track the backend ASGI tests, then run the full backend suite.
3. Add declared ESLint dependencies and a `lint` script, then enforce it in CI.
4. Incrementally split reservation/order/registration modules with contract
   tests around each extraction.
