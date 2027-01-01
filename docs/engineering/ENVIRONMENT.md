# Environment variables

Read from the process environment and `DineBookBackend/.env` (environment
wins). Names only — never commit values. Secrets are `SecretStr` and are not
shown in `repr()`/logs. Defined in `app/core/config.py`; `.env.example` lists them.

| Variable | Required | Purpose |
| --- | --- | --- |
| `DATABASE_URL` | yes | PostgreSQL URL used by the API **and** Alembic |
| `FRONTEND_URL` | yes | Frontend origin (CORS, CSRF origin check, OAuth redirect target) |
| `FRONTEND_PUBLIC_URL` | no | Second allowed frontend origin (e.g. public domain) |
| `APP_ENV` | prod | `production`/`prod` enables the production safety checks below |
| `JWT_SECRET_KEY` | prod (secret) | HS256 signing key, ≥ 32 chars in production |
| `JWT_ISSUER`, `JWT_AUDIENCE`, `JWT_EXPIRE_MINUTES` | no | Token claims / lifetime (default 7 days) |
| `AUTH_COOKIE_SECURE` | prod | Must be `true` in production |
| `MAX_REQUEST_BODY_BYTES`, `MAX_JSON_BODY_BYTES` | no | Body limits (multipart / JSON) |
| `MAX_IMAGE_UPLOAD_SIZE_MB` | no | Image upload limit |
| `RATE_LIMIT_ENABLED` | no | Per-IP limits (default on) |
| `DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, `DB_POOL_RECYCLE_SECONDS`, `DB_POOL_TIMEOUT_SECONDS` | no | Connection pool per worker |
| `RESTAURANT_TIMEZONE` | no | Local timezone for bookings (default `Asia/Kolkata`) |
| `RESERVATION_HOLD_MINUTES` | no | Razorpay payment hold (default 10) |
| `RESERVATION_EXPIRY_INTERVAL_SECONDS` | no | Hold-expiry loop interval, `0` disables (default 60) |
| `TABLE_QUEUE_INTERVAL_SECONDS` | no | Table Queue processing interval, `0` disables (default 30) |
| `ORDER_TAX_PERCENT` | no | Tax applied after discounts (default 18) |
| `CELERY_ENABLED` | no | Run background work on Celery workers (default `false` = in-process) |
| `CELERY_BEAT_ENABLED` | no | Celery Beat owns periodic jobs; API loops stop (needs `CELERY_ENABLED`) |
| `REDIS_URL`, `CELERY_BROKER_URL` (contain secret), `CELERY_RESULT_BACKEND` | with Celery | Redis for locks/claims, broker, optional result backend; `rediss://` required for remote Redis in production |
| `CELERY_RESULT_EXPIRES_SECONDS`, `CELERY_BROKER_CONNECT_TIMEOUT_SECONDS`, `CELERY_TASK_SOFT_TIME_LIMIT_SECONDS`, `CELERY_TASK_TIME_LIMIT_SECONDS`, `CELERY_EMAIL_MAX_RETRIES` | no | Celery tuning (see [CELERY.md](CELERY.md)) |
| `RESERVATION_REMINDER_LEAD_MINUTES` | no | Reminder lead time for confirmed bookings (default 120, `0` disables) |
| `PAYMENT_RECONCILIATION_ENABLED` | no | Read-only Razorpay check of lapsed holds (default `false`) |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD` (secret), `SMTP_FROM_EMAIL`, `SMTP_USE_TLS` | for e-mail | Verification codes, confirmations |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` (secret), `GOOGLE_REDIRECT_URI` | for Google sign-in | Redirect URI must be `<backend>/api/auth/customer/google/callback` |
| `DEBUG` | no (default `false`) | Media backend: `true` stores in Cloudinary, `false` in AWS S3 |
| `CLOUDINARY_CLOUD_NAME`, `CLOUDINARY_API_KEY`, `CLOUDINARY_API_SECRET` (secret) | when `DEBUG=true` | Images and documents (Cloudinary) |
| `AWS_REGION`, `AWS_S3_BUCKET_NAME` | when `DEBUG=false` | Images and documents (S3); see [S3_STORAGE.md](S3_STORAGE.md) |
| `AWS_CLOUDFRONT_DOMAIN` | production | Bare CloudFront host serving `public/` media (bucket stays private) |
| `AWS_PRIVATE_URL_EXPIRY_SECONDS` | no (default `300`) | Lifetime of presigned private-document links (60–3600) |
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` (secret) | local dev only | Leave unset on EC2 so the instance role is used |
| `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET` (secret) | for payments | Orders API and Checkout signature |
| `RAZORPAY_WEBHOOK_SECRET`, `RAZORPAY_WEBHOOK_PREVIOUS_SECRET` (secrets) | for webhooks | Current and rotation secret |
| `AI_SUPPORT_ENABLED` (alias `AI_CHAT_ENABLED`) | no | AI support switch |
| `OLLAMA_BASE_URL`, `OLLAMA_MODEL`, `OLLAMA_TIMEOUT_SECONDS`, `OLLAMA_NUM_CTX`, `OLLAMA_NUM_PREDICT`, `OLLAMA_KEEP_ALIVE` | no | Inference endpoint and limits |
| `OLLAMA_API_KEY` (secret), `OLLAMA_CA_BUNDLE` | no | Authenticated TLS inference gateway |
| `AI_SUPPORT_MAX_HISTORY_MESSAGES`, `AI_SUPPORT_TURN_TIMEOUT_SECONDS`, `AI_SUPPORT_RETENTION_DAYS`, `AI_SUPPORT_CONTACT_URL` | no | Conversation limits and support link |

Production start-up refuses to load (validation error) when `APP_ENV` is
production and: `JWT_SECRET_KEY` is the development default or shorter than 32
characters, `AUTH_COOKIE_SECURE` is false, or `OLLAMA_BASE_URL` is a remote
non-HTTPS URL, or Celery is enabled with a non-local `redis://` URL. Any
environment rejects `CELERY_BEAT_ENABLED=true` without `CELERY_ENABLED=true`. `POST /api/customer/wallet/manual-topup` (test-mode credits) is
always disabled in production.

`.env.example` still lists `DB_USERNAME`, `DB_PASSWORD`, `DB_HOST`, `DB_PORT`,
`DB_NAME`; they are **not read** — only `DATABASE_URL` is.

Test-only: `TEST_DATABASE_URL` (see [TESTING.md](TESTING.md)),
`DINEBOOK_FRONTEND_SRC` (frontend contract test).
