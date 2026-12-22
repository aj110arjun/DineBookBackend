# DineBook Backend

FastAPI API for the DineBook customer, manager, chef and admin portals. Uses PostgreSQL, SQLAlchemy 2, Alembic, JWT session cookies, SMTP, Google OAuth, Cloudinary and Razorpay.

## Requirements

- Python 3.12+
- PostgreSQL
- SMTP, Google OAuth, Cloudinary and Razorpay credentials (for the features that use them)

## Run locally

```bash
python3 -m venv venv
venv/bin/python -m pip install -r requirements.txt
cp -n .env.example .env          # then set DATABASE_URL and other values
venv/bin/alembic upgrade head
venv/bin/python -m uvicorn app.main:app --reload
```

`DATABASE_URL` example: `postgresql+psycopg://dinebook_user:password@localhost:5432/dinebook`.

API runs on `http://127.0.0.1:8000`: interactive docs at `/docs`, health check at `/api/health`. Tables come from migrations only — starting the API does not create them.

## Quality checks

```bash
venv/bin/python -m pip install -r requirements-dev.txt
venv/bin/ruff check app tests && venv/bin/ruff format --check .
venv/bin/mypy app
venv/bin/bandit -c pyproject.toml -r app
TEST_DATABASE_URL=postgresql+psycopg://dinebook_test@127.0.0.1:55432/dinebook_test venv/bin/python -m pytest --cov
```

Database tests need a local database whose name contains `test`; without `TEST_DATABASE_URL` they are skipped.

## Layout

```text
app/
├── core/          # settings, security, email, Cloudinary
├── db/            # engine and sessions
├── dependencies/  # portal auth dependencies
├── models/        # SQLAlchemy models
├── routers/       # auth, admin, manager, customer, restaurants, commerce, events
├── schemas/       # request/response models
└── services/      # business logic
alembic/versions/  # migrations
```

## Docs

All in [`docs/engineering/`](docs/engineering/):

| Doc | Covers |
| --- | --- |
| [ARCHITECTURE](docs/engineering/ARCHITECTURE.md) | Layers, request flow, middleware |
| [ENVIRONMENT](docs/engineering/ENVIRONMENT.md) | Every environment variable |
| [AUTH](docs/engineering/AUTH.md) | Session cookie, portal dependencies, CSRF/CORS |
| [RESERVATIONS](docs/engineering/RESERVATIONS.md) | Booking lifecycle, holds, payments |
| [DATABASE](docs/engineering/DATABASE.md) | Schema and migration conventions |
| [FEATURES](docs/engineering/FEATURES.md) | Rate limits, webhooks, SSE, reviews, offers, notifications, commission |
| [TESTING](docs/engineering/TESTING.md) | Test database and checks |
| [DEPLOYMENT](docs/engineering/DEPLOYMENT.md) / [CELERY](docs/engineering/CELERY.md) | Deploying, background tasks |
| [CODING_STANDARDS](docs/engineering/CODING_STANDARDS.md) | Style and conventions |
