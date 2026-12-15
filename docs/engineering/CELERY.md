# Background processing: Celery + Redis

DineBook runs slow or periodic work on **Celery** workers, with **Redis** as the broker.
The integration is **off by default**. With `CELERY_ENABLED=false`, every job runs exactly as it
did before: hold expiry and Table Queue run as in-process loops, and e-mail is sent inline or as
FastAPI background tasks. You can deploy the code first and switch Celery on once Redis is ready.

| Component | Responsibility |
| --- | --- |
| FastAPI (Uvicorn) | HTTP, validation, business transactions (bookings, table allocation, payment verification) |
| PostgreSQL | All persistent data, including the outboxes that make background work recoverable |
| Redis | Celery broker (db 1), optional result backend (db 2), single-run locks and claims (db 0) |
| Celery worker | Runs tasks: e-mail, reminders, hold expiry, Table Queue promotion, cleanup, reconciliation |
| Celery Beat | The single scheduler for periodic jobs |

```
             commit                     publish (after commit)
FastAPI ──▶ PostgreSQL        FastAPI ──────────────────────────▶ Redis ──▶ Celery worker ──▶ SMTP / PostgreSQL
   ▲                             │ broker down? → run inline (old behaviour)          ▲
   └── SSE reads realtime_events ◀────── tasks write notification + event rows ───────┘
Celery Beat ──(every N s)──▶ Redis ──▶ worker: expire holds, Table Queue, reminders, sweeps, cleanup
```

## What stays synchronous (by design)

* **Reservation availability checks, table locking and reservation creation.** The API returns the
  real result immediately, and the `ex_reservation_tables_no_overlap` constraint stays the backstop.
* **Payment verification.** Checkout signature checks, the Razorpay payment fetch and the
  signature-checked webhook all still run in the request. A task never marks anything as paid.
  The reconciliation task is read-only.
* **In-app notifications and realtime events.** These are still written in the same transaction
  as the business change. There are no WebSockets: the SSE stream (`/api/events/stream`) polls
  `realtime_events`. A task that notifies someone writes the same rows in its own session, and
  SSE delivers them.
* **The chef invitation e-mail** (`routers/manager/manager_staff.py`). It contains a temporary
  password. Sending it inline keeps the plaintext credential out of Redis and Flower, and the
  manager sees a failure straight away.

## Layout

```
app/
  core/celery_app.py           Celery app, config, queues, Beat schedule, worker hooks, task logging
  tasks/
    base.py                    task_session(), Redis single_run() lock, claim_once(), SMTP retry policy
    dispatch.py                dispatch_email / dispatch_reservation_confirmation / dispatch_released_capacity
    email_tasks.py             send, reservation_confirmation, reservation_reminder, confirmation sweep
    reservation_tasks.py       expire_holds, process_table_queue, process_released_capacity
    notification_tasks.py      send_reservation_reminders (in-app + queues the e-mail)
    cleanup_tasks.py           verification codes, rate-limit buckets, AI conversation retention
    payment_tasks.py           reconcile_expired_razorpay_holds (read-only, opt-in)
  services/reservation_reminders.py   reminder selection and content (uses existing models and preferences)
deploy/
  systemd/                     API, worker, Beat, Flower units; redis-server drop-in
  redis/dinebook-redis.conf    Redis hardening settings
  nginx/flower-location.conf   optional, IP-restricted Flower location
requirements-monitoring.txt    Flower (installed only where Flower runs)
```

## Tasks

| Task name | Queue | Trigger | What it does | Idempotency / duplicate guard |
| --- | --- | --- | --- | --- |
| `dinebook.email.send` | email | API: e-mail verification codes for customers and managers, password-reset codes (customer, manager, chef), restaurant-suspension mail | Validated branded e-mail | `acks_late=False` (at most once: no duplicate OTP mail). Expires after 120 s for OTP mail. Arguments redacted in logs and Flower |
| `dinebook.email.reservation_confirmation` | email | API after commit: wallet booking, Checkout verify, Razorpay webhook, pay-at-desk confirmation | Invoice PDF + pass e-mail | Row lock + `confirmation_email_sent_at`: sent once, however many tasks run |
| `dinebook.email.sweep_unsent_reservation_confirmations` | email | Beat, every 10 min | Re-queues confirmations that were paid 10 min–24 h ago and never sent | Durable outbox flag (`confirmation_email_sent_at`) |
| `dinebook.email.reservation_reminder` | email | Reminder scan | Reminder e-mail, if the customer allows reminder e-mail | Claimed once by the scan; `acks_late=False` |
| `dinebook.notifications.send_reservation_reminders` | default | Beat, every 5 min | CONFIRMED bookings starting within `RESERVATION_REMINDER_LEAD_MINUTES` (booked before that window opened): in-app reminder + e-mail | Redis claim per reservation (3 days) + notification `dedupe_key` |
| `dinebook.reservations.expire_holds` | default | Beat, every `RESERVATION_EXPIRY_INTERVAL_SECONDS` | Unpaid Razorpay holds → EXPIRED (existing `expire_overdue_holds`) | `FOR UPDATE SKIP LOCKED` + single-run lock |
| `dinebook.reservations.process_table_queue` | default | Beat, every `TABLE_QUEUE_INTERVAL_SECONDS` | Expire stale queue entries, promote into released capacity (existing service) | `SKIP LOCKED` capacity outbox + lock |
| `dinebook.reservations.process_released_capacity` | default | API after a cancellation, no-show or queue change commits | Immediate queue promotion | Same outbox; the periodic job covers a lost task |
| `dinebook.cleanup.purge_expired_verification_codes` | default | Beat, 03:10 IST daily | Deletes codes that expired more than 1 day ago | Batched, `SKIP LOCKED` |
| `dinebook.cleanup.purge_stale_rate_limit_buckets` | default | Beat, 03:25 IST daily | Rate-limit windows older than 1 day (the middleware's existing rule) | Batched |
| `dinebook.cleanup.purge_expired_ai_conversations` | default | Beat, 03:40 IST daily | `AI_SUPPORT_RETENTION_DAYS` (the rule from `customer_ai_maintenance`) | Batched |
| `dinebook.payments.reconcile_expired_razorpay_holds` | default | Beat, every 15 min, only if `PAYMENT_RECONCILIATION_ENABLED=true` | Finds holds that lapsed 15 min–6 h ago where Razorpay shows a **captured** payment DineBook never applied; logs it and alerts admins (`system.incident`) | Read-only; each reservation checked once (7-day claim) |

Not implemented, because there is no business rule for them yet: no-show follow-ups and
post-visit messages. If you add them, use the reminder pattern: a service selects the rows, a
claim plus a `dedupe_key` sends once, and the e-mail goes to the `email` queue. Celery deletes no
reservation, payment, wallet, order or customer records.

## Reliability rules

* **At-least-once delivery.** `task_acks_late=True` and `task_reject_on_worker_lost=True`: a task
  that was running when a worker crashed is delivered again. Every task is safe to run twice.
  The two exceptions use `acks_late=False`, so a crash cannot resend an e-mail the SMTP server
  already accepted: OTP/reset mail and reminder mail.
* **Publish after commit, recover from the database.** Publishing to Redis and committing to
  PostgreSQL are not atomic. Routers publish only after `db.commit()`, through `BackgroundTasks`,
  so the response never waits on Redis. If the publish is lost, the job is recovered from
  PostgreSQL: unsent confirmations through the sweep, capacity events through the periodic Table
  Queue job, and holds through the periodic expiry job. A separate outbox table was not needed:
  `confirmation_email_sent_at` and the `capacity_events` table already are outboxes.
* **Broker unavailable.** `dispatch.publish()` fails fast (connect timeout
  `CELERY_BROKER_CONNECT_TIMEOUT_SECONDS`, 2 publish retries) and then runs the work inline, which
  is the pre-Celery behaviour. It then skips the broker for 30 s, so an outage costs one timeout
  rather than one per request. A booking never fails because Redis is down.
* **Retries.** Only transient SMTP failures are retried: network errors and 4xx replies. Backoff
  is 30 s, 60 s, 120 s and so on, capped at 15 min, with jitter, up to `CELERY_EMAIL_MAX_RETRIES`.
  These are not retried: authentication failures, refused senders or recipients, 5xx replies,
  invalid task arguments, and missing SMTP configuration.
* **Time limits.** The default soft/hard limits are 60/90 s, and individual tasks set their own.
  The Redis `visibility_timeout` (3600 s) is longer than any task.
* **No overlapping periodic runs.** Each periodic task takes a Redis lock (`single_run`). A run
  that finds the previous one still active exits immediately. Locks expire, so a killed worker
  cannot block a job.
* **Database sessions.** Every task opens its own session (`task_session()`, which wraps the
  existing `session_scope()`): commit on success, roll back on error, always close. Request
  sessions are never passed to tasks; tasks receive ids. Prefork children dispose of the inherited
  connection pool on start (`worker_process_init`).
* **Input validation.** JSON serialization only (never pickle). E-mail arguments are re-validated
  with a strict Pydantic model (`extra="forbid"`, length limits, `EmailStr`). Reservation ids must
  parse as UUIDs.

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `CELERY_ENABLED` | `false` | Publish work to Celery. `false` = in-process (old behaviour) |
| `CELERY_BEAT_ENABLED` | `false` | Beat runs the periodic jobs; the API stops its asyncio loops. Requires `CELERY_ENABLED` |
| `REDIS_URL` | `redis://localhost:6379/0` | Locks and claims |
| `CELERY_BROKER_URL` | `redis://localhost:6379/1` | Broker |
| `CELERY_RESULT_BACKEND` | empty | Optional; results are ignored (`task_ignore_result=True`) |
| `CELERY_RESULT_EXPIRES_SECONDS` | `3600` | Result TTL in Redis if a backend is set |
| `CELERY_BROKER_CONNECT_TIMEOUT_SECONDS` | `2` | Publish connect timeout (API side) |
| `CELERY_TASK_SOFT_TIME_LIMIT_SECONDS` / `CELERY_TASK_TIME_LIMIT_SECONDS` | `60` / `90` | Default task limits |
| `CELERY_EMAIL_MAX_RETRIES` | `5` | Transient SMTP retries |
| `RESERVATION_REMINDER_LEAD_MINUTES` | `120` | Reminder lead time; `0` disables |
| `PAYMENT_RECONCILIATION_ENABLED` | `false` | Read-only Razorpay check |
| `RESERVATION_EXPIRY_INTERVAL_SECONDS`, `TABLE_QUEUE_INTERVAL_SECONDS` | `60`, `30` | Used by both the in-process loops and Beat; `0` disables |

With `APP_ENV=production` and `CELERY_ENABLED=true`, a Redis URL that points to another host must
use `rediss://` (TLS), or start-up fails.

Celery config highlights (`app/core/celery_app.py`): timezone `Asia/Kolkata` (from
`RESTAURANT_TIMEZONE`) with UTC timestamps; `worker_prefetch_multiplier=1`; queues `default` and
`email`; task events enabled for Flower.

## Local development

Redis must be installed (Ubuntu: `sudo apt install redis-server`; macOS: `brew install redis`).

```bash
# 1. Redis (local only)
redis-server --bind 127.0.0.1 --port 6379

# 2. .env
CELERY_ENABLED=true
CELERY_BEAT_ENABLED=true          # optional; leave false to keep the in-process loops
REDIS_URL=redis://127.0.0.1:6379/0
CELERY_BROKER_URL=redis://127.0.0.1:6379/1

# 3. Processes (each in its own terminal, from DineBookBackend/)
venv/bin/python -m uvicorn app.main:app --reload
venv/bin/celery -A app.core.celery_app.celery_app worker --loglevel=info --concurrency=2 -Q default,email
venv/bin/celery -A app.core.celery_app.celery_app beat --loglevel=info --schedule /tmp/dinebook-celerybeat
# optional monitoring
venv/bin/python -m pip install -r requirements-monitoring.txt
FLOWER_BASIC_AUTH=dev:dev-password venv/bin/celery -A app.core.celery_app.celery_app flower --address=127.0.0.1
```

Useful commands:

```bash
venv/bin/celery -A app.core.celery_app.celery_app inspect ping
venv/bin/celery -A app.core.celery_app.celery_app inspect registered
venv/bin/celery -A app.core.celery_app.celery_app inspect active
venv/bin/celery -A app.core.celery_app.celery_app call dinebook.reservations.expire_holds   # run a job now
```

## AWS EC2 deployment

These steps need the owner's approval (see [DEPLOYMENT.md](DEPLOYMENT.md)). Do them in order. The
API keeps working throughout, because `CELERY_ENABLED` stays `false` until step 6.

1. **Read the current setup first.** Run `systemctl list-units --type=service | grep -i -E "dinebook|uvicorn"`
   and `systemctl cat <api-unit>`. Note the paths, the user and the Uvicorn flags. The files in
   `deploy/systemd/` assume `/home/ubuntu/DineBookBackend` and the user `ubuntu`; adjust them to
   match. `deploy/systemd/dinebook-api.service` is a reference only: do not replace a working unit
   with it blindly.
2. **Install and harden Redis.**
   ```bash
   sudo apt update && sudo apt install -y redis-server
   openssl rand -hex 32            # the Redis password
   sudoedit /etc/redis/redis.conf  # apply deploy/redis/dinebook-redis.conf (bind, requirepass, noeviction, appendonly)
   sudo mkdir -p /etc/systemd/system/redis-server.service.d
   sudo cp deploy/systemd/redis-server.override.conf /etc/systemd/system/redis-server.service.d/override.conf
   sudo systemctl daemon-reload && sudo systemctl enable --now redis-server && sudo systemctl restart redis-server
   redis-cli -a '<password>' --no-auth-warning ping        # PONG
   sudo ss -ltnp | grep 6379                               # must show 127.0.0.1 / ::1 only
   ```
   Do **not** add port 6379 to the EC2 security group.
3. **Update the code and dependencies.** Run
   `venv/bin/python -m pip install -r requirements.txt`. No migrations were added for Celery.
4. **Configure `.env`.** Keep `CELERY_ENABLED=false` for now. Add:
   ```
   REDIS_URL=redis://:<password>@127.0.0.1:6379/0
   CELERY_BROKER_URL=redis://:<password>@127.0.0.1:6379/1
   ```
   URL-encode the password if it contains special characters; `openssl rand -hex` output needs no
   encoding.
5. **Start the worker and Beat.**
   ```bash
   sudo cp deploy/systemd/dinebook-celery-worker.service deploy/systemd/dinebook-celery-beat.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now dinebook-celery-worker
   venv/bin/celery -A app.core.celery_app.celery_app inspect ping     # 1 node online
   ```
6. **Switch on.** Set `CELERY_ENABLED=true` and `CELERY_BEAT_ENABLED=true` in `.env`. Then:
   ```bash
   sudo systemctl enable --now dinebook-celery-beat
   sudo systemctl restart <api-unit>            # the API stops its in-process loops
   sudo systemctl restart dinebook-celery-worker
   ```
   Run **one** Beat process only. If you later add a second EC2 instance, run the worker there,
   but not Beat.
7. **Smoke test.** Request a password reset for a test account and check that the e-mail arrives.
   Then follow the logs:
   `journalctl -u dinebook-celery-worker -f` shows `event=email_sent`, and
   `journalctl -u dinebook-celery-beat -f` shows `Sending due task expire-reservation-holds` every minute.

**Concurrency and resources.** Each prefork process uses about 100–150 MB. Use `--concurrency=1`
on a t3.micro, 2 on a t3.small (the default in the unit) and 3–4 on a t3.medium. PostgreSQL
connections: the API uses Uvicorn workers × (`DB_POOL_SIZE` + `DB_MAX_OVERFLOW`). The worker uses
concurrency × 4 (the unit sets pool 2 + overflow 2), and Beat uses about 1. Keep the total below
`max_connections`.

**Rollback.** Set `CELERY_ENABLED=false` and `CELERY_BEAT_ENABLED=false`, restart the API, and
stop the worker and Beat. Everything returns to in-process behaviour.

**Graceful shutdown.** `systemctl stop|restart` sends SIGTERM, which triggers Celery's warm
shutdown: running tasks finish (up to the 90 s hard limit, with `TimeoutStopSec=120`) and no new
ones start. A task that is still unacknowledged when the worker is killed is redelivered.

## Monitoring

* **Logs.** Use `journalctl -u dinebook-celery-worker`, `-u dinebook-celery-beat` and
  `-u redis-server`. Task lines are key=value, for example `event=task_finished task=…
  task_id=… state=SUCCESS duration_ms=…`, `event=task_retry …`, `event=task_failed …
  exc_type=…`, `event=email_failed to=g***@example.com cause=SMTPRecipientsRefused`. Arguments,
  OTP codes and full addresses are never logged.
  Example: `journalctl -u dinebook-celery-worker --since "1 hour ago" | grep -E "task_failed|email_failed"`.
* **Health.** Run `celery -A app.core.celery_app.celery_app inspect ping` and `inspect active`.
  `redis-cli -a '<password>' --no-auth-warning -n 1 LLEN default` (and `LLEN email`) gives the queue backlog.
* **Flower.** Optional; it shows active, pending, completed, failed and retried tasks, workers and
  runtimes. Set it up with
  `pip install -r requirements-monitoring.txt`, then create `/etc/dinebook/flower.env` (mode 600)
  containing `FLOWER_BASIC_AUTH=ops:<long-random-password>`, then
  `sudo cp deploy/systemd/dinebook-flower.service /etc/systemd/system/ && sudo systemctl enable --now dinebook-flower`.
  Flower listens on 127.0.0.1:5555 only. Open it through an SSH tunnel:
  `ssh -L 5555:127.0.0.1:5555 ubuntu@<ec2-host>`, then browse to `http://localhost:5555/flower/`.
  Never open port 5555 publicly. `deploy/nginx/flower-location.conf` is an IP-restricted
  alternative. E-mail tasks show only `{'to': 'g***@example.com', 'subject': …}` in Flower.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| E-mails still sent inline, or log shows `event=enqueue_failed` | `CELERY_ENABLED=true` and the API restarted? Does `redis-cli … ping` work? Are the password and db number in the URL right? After a failure the API bypasses Redis for 30 s, then tries again |
| `inspect ping` → no nodes | `systemctl status dinebook-celery-worker`; `journalctl -u dinebook-celery-worker -n 100`; wrong `WorkingDirectory` or venv path in the unit |
| Holds never expire | Exactly one of these must be true: `CELERY_BEAT_ENABLED=false` (API loops run) **or** Beat is running. Check `journalctl -u dinebook-celery-beat` for `Sending due task` |
| Jobs run twice as often | Two Beat processes, or `CELERY_BEAT_ENABLED=false` while Beat runs (loops + Beat). Harmless because of locks, but fix it |
| `event=email_not_sent reason=smtp_not_configured` | `SMTP_HOST` / `SMTP_FROM_EMAIL` missing in the worker's `.env` |
| `event=email_failed cause=SMTPAuthenticationError` | Wrong SMTP credentials; not retried by design |
| Confirmation never arrives | Is `confirmation_email_sent_at` still NULL? The sweep retries for 24 h. Also check the customer's e-mail notification preferences |
| `OOM command not allowed` from Redis | `maxmemory` reached under `noeviction`: queues are backing up (workers down?). Raise `maxmemory` or start workers |
| `Remote production Redis requires TLS` at start-up | Use `rediss://` for a non-local Redis, or keep Redis on 127.0.0.1 |
| Beat: `Permission denied` on the schedule file | The unit's `StateDirectory=` must match the `--schedule` path |
| Database `too many connections` | Lower worker `--concurrency` or `DB_POOL_SIZE`/`DB_MAX_OVERFLOW` in the units |

## Tests

`tests/test_celery_tasks.py` needs no Redis. It uses eager mode, an in-memory fake for
locks and claims, and a real publish to a closed port to test broker failure. It covers app
configuration and timezone, registration of every task, the Beat schedule and its feature
switches, settings validation, e-mail delivery, retry with backoff, the retry limit, no retry on
permanent errors, rejection of invalid arguments, OTP redaction, inline fallback (including the
503 contract), session commit, rollback and close, hold expiry, confirmation sent exactly once and
retried on transient failure, the recovery sweep, the reminder window and single delivery, cleanup
rules, and reconciliation that reports without applying anything.

Database tests use `TEST_DATABASE_URL` like the rest of the suite; see [TESTING.md](TESTING.md).
