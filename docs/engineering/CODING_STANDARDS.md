# Backend coding standards

These rules fit the existing layout (`routers/` → `services/` → `models/`). They
apply to new and touched code; untouched legacy code is migrated opportunistically,
never in a big-bang rewrite.

## Style

* PEP 8 via **Ruff** (`ruff check app tests`, config in `pyproject.toml`). Line
  length 120 (the codebase's de-facto width).
* Formatting via `ruff format .` (applied to the whole codebase; applied
  migrations in `alembic/versions` are excluded and never reformatted). Check
  with `ruff format --check .`.
* Import sorting (Ruff `I`) is not enabled yet: reordering imports can change
  module load order, so enable it in a dedicated, tested commit.
* PEP 257 docstrings on public services and non-obvious helpers: one summary
  line in the imperative ("Return…", "Lock…"), then details if needed.
* PEP 484 type hints on every new function signature. Use `X | None`, built-in
  generics (`list[str]`), and `Decimal` for money. Never use `float` for money
  arithmetic; convert to `float` only at the JSON boundary where the existing
  response contract already uses numbers.
* No `print` outside CLI scripts; use `logging.getLogger(__name__)`.

## Layers

| Layer | Owns | Must not |
| --- | --- | --- |
| `routers/<area>/` | HTTP: path/query/body parsing, dependencies, status codes, response shaping | contain multi-step business rules, call third-party APIs directly, import another router module |
| `services/` | business rules, transactions boundaries inside a request, integration clients | import from `routers/` (new code), raise anything but `HTTPException` with user-facing `detail` or domain exceptions mapped by the caller |
| `dependencies/` | FastAPI dependencies shared by many routers (auth/session) | hold business logic |
| `models/` | SQLAlchemy mappings and enums | import services or routers |
| `schemas/` | Pydantic request/response models | perform DB access |
| `core/` | settings, security primitives, e-mail, small pure helpers | import from `services/` or `routers/` |

Thin router example:

```python
@router.post("/{reservation_id}/cancel")
def cancel_reservation(
    reservation_id: uuid.UUID, customer: User = Depends(current_customer), db: Session = Depends(get_db)
) -> dict:
    item = booking.get_customer_reservation(db, customer, reservation_id, lock=True)
    refund = booking.cancel_by_customer(db, item, customer)
    db.commit()
    return {"message": "Reservation cancelled.", "wallet_refund": float(refund)}
```

Legacy cross-router imports (e.g. `reservations` → `orders`) stay until the
called function is moved into a service; when you move one, leave a re-export
in the old module so imports keep working.

## Database and transactions

* One request = one `Session` from `Depends(get_db)`; the request commits
  explicitly. Services `flush()` but do not `commit()` unless they own the unit
  of work (background jobs, webhooks).
* Notification and `RealtimeEvent` rows are written in the same transaction as
  the change they describe.
* Lock rows that you read-then-write with `with_for_update()`. Lock multiple
  rows of the same table in a deterministic order (`ORDER BY id`) to avoid
  deadlocks.
* **Never perform network I/O (Razorpay, SMTP, Cloudinary, Ollama, Google)
  while holding row locks.** Do it before locking or after commit.
* Background work opens its own session via `app.db.database.session_scope()`.
* Schema changes only through new Alembic revisions; never edit or delete an
  applied revision. Keep models and migrations in sync (`alembic check` clean).

## Errors

* Raise `HTTPException(status_code, detail="User-facing sentence.")`. Keep the
  established codes: 400 bad input, 401 not signed in, 403 forbidden (including
  "suspended"), 404 not found / not yours, 409 state conflict, 422 validation,
  429 rate limited, 502 provider error, 503 integration unavailable.
* Never put exception text, SQL, ids of other tenants or secrets in `detail`.
* Catch broad exceptions only at integration boundaries, log with
  `logger.exception`, and re-raise a user-facing `HTTPException`.

## Security

* Authenticate with the role dependencies in `app/dependencies/auth.py`
  (re-exported from the old router modules). Never parse the cookie yourself.
* Scope every tenant query by the caller's restaurant/user id; return 404 for
  ids that belong to someone else.
* Secrets are `SecretStr` in `Settings`; call `.get_secret_value()` only at the
  point of use. Never log tokens, OTPs, cookies, signatures or payloads.
* Payment state changes require a verified signature **and** a re-validated
  amount/currency/status, and must be idempotent.

## Tests

* `pytest`; database tests run only against `TEST_DATABASE_URL` (a throwaway
  PostgreSQL database whose name contains `test`). The suite refuses any other
  URL.
* External services (Razorpay, SMTP, Cloudinary, Google, Ollama) are faked at
  the client boundary; tests never reach the network.
* New behaviour ships with a test; bug fixes ship with a regression test.
* New test files must be added to the `.gitignore` allow-list.
