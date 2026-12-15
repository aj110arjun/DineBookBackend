# Deployment

The API runs on AWS EC2 behind Nginx (per the project owner). Reference
systemd units for the API, the Celery worker, Celery Beat and Flower, plus
Redis hardening settings, are in `deploy/` (see [CELERY.md](CELERY.md)); no
Docker or CI configuration is stored here. Deploys require the owner's approval.

## Checklist

1. **Configuration** (see [ENVIRONMENT.md](ENVIRONMENT.md)):
   `APP_ENV=production`, a ≥ 32-character `JWT_SECRET_KEY`,
   `AUTH_COOKIE_SECURE=true`, `FRONTEND_URL` and `FRONTEND_PUBLIC_URL` set to the
   exact HTTPS frontend origins (AUD-001: a missing origin blocks login via CORS),
   live Razorpay keys and webhook secret, SMTP, Google, Cloudinary.
   The app refuses to start with unsafe production settings.
2. **Dependencies**: `venv/bin/python -m pip install -r requirements.txt`.
3. **Pre-flight on the release commit** (CI or locally):
   `ruff check app tests`, `ruff format --check .`, `bandit -c pyproject.toml -r app`,
   `pip-audit -r requirements.txt`, `pytest` against a throwaway database.
4. **Back up the database**, then apply migrations with the API's
   `DATABASE_URL`: `venv/bin/alembic upgrade head`; confirm with
   `venv/bin/alembic current` (single head).
5. **Start/restart Uvicorn** behind Nginx, trusting forwarded client IPs only
   from Nginx so per-IP rate limits work:
   ```bash
   venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 \
       --workers 2 --proxy-headers --forwarded-allow-ips=127.0.0.1
   ```
   Size `--workers` × (`DB_POOL_SIZE` + `DB_MAX_OVERFLOW`) below PostgreSQL's
   `max_connections`.
6. **Nginx**: TLS termination; `proxy_set_header X-Forwarded-For
   $proxy_add_x_forwarded_for` and `X-Forwarded-Proto`; disable buffering for
   `/api/events/stream` (the API also sends `X-Accel-Buffering: no`);
   `client_max_body_size` ≥ `MAX_REQUEST_BODY_BYTES`.
7. **Razorpay dashboard**: webhook URL `https://<api>/api/webhooks/razorpay`
   with events `payment.captured` and `payment.failed`; when rotating the
   secret, set the old one as `RAZORPAY_WEBHOOK_PREVIOUS_SECRET` until all
   in-flight deliveries are done.
8. **Smoke test**: `GET /api/health` → 200; `OPTIONS /api/auth/admin/login`
   with the frontend `Origin` returns `Access-Control-Allow-Origin`; sign in on
   each portal.
9. **Background work**: with `CELERY_ENABLED=false` (default) the hold-expiry
   and Table Queue loops start automatically in each Uvicorn worker and e-mail
   is sent in-process; nothing else to run. With Celery: install Redis, run
   the `dinebook-celery-worker` and exactly one `dinebook-celery-beat` unit,
   set `CELERY_ENABLED=true` and `CELERY_BEAT_ENABLED=true` — full steps in
   [CELERY.md](CELERY.md#aws-ec2-deployment).

## Rollback

Redeploy the previous commit. To back out Celery alone, set
`CELERY_ENABLED=false` and `CELERY_BEAT_ENABLED=false`, restart the API and
stop the worker/Beat units. Migrations in this refactor: **none** were
added, so no schema rollback is involved. For future migrations, prefer
forward fixes; the downgrade chain is known to be broken below the current
head (see [DATABASE.md](DATABASE.md)).
