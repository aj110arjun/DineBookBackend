"""Simple DineBook Booking Reference format: uppercase letters and digits only.

New references are 12 characters (e.g. ``7K92M4X8P6QR``) with no prefix,
hyphen or other symbol. References already issued as ``DBR-XXXXX-XXXXX`` are
converted to their 10 characters without the ``DBR-`` prefix and the hyphens
(``DBR-T44EC-2X6VH`` → ``T44EC2X6VH``):

* nothing is regenerated, so a customer still recognises their reference;
* every old value has the same fixed shape, so removing the prefix and
  hyphens is one-to-one. That is still CHECKED before any row changes: the
  migration stops, changing nothing, if two converted values would collide or
  if any stored value has an unexpected shape;
* converted 10-character values can never collide with new 12-character ones;
* only ``booking_sessions.public_reference`` changes. No UUID, primary key,
  foreign key, reservation, order, payment or refund row is touched, and
  nothing else stores the reference.

Downgrade restores ``DBR-XXXXX-XXXXX`` for converted rows. References issued
in the new 12-character format cannot be written in the old shape, so a
downgrade gives those bookings a fresh old-format reference (their
reservations, orders and payments are unaffected).

Revision ID: 0064_simple_booking_reference
Revises: 0063_booking_reference
"""

import re
import secrets

from alembic import op
import sqlalchemy as sa

revision = "0064_simple_booking_reference"
down_revision = "0063_booking_reference"
branch_labels = None
depends_on = None

OLD_PATTERN = re.compile(r"^DBR-([2-9A-HJ-NP-Z]{5})-([2-9A-HJ-NP-Z]{5})$")
NEW_PATTERN = re.compile(r"^[A-Z0-9]{10,16}$")
OLD_ALPHABET = "23456789ABCDEFGHJKMNPQRSTVWXYZ"
OLD_CHECK = "public_reference ~ '^DBR-[2-9A-HJ-NP-Z]{5}-[2-9A-HJ-NP-Z]{5}$'"
NEW_CHECK = "public_reference ~ '^[A-Z0-9]{10,16}$'"


def upgrade() -> None:
    bind = op.get_bind()
    rows = bind.execute(sa.text("SELECT id, public_reference FROM booking_sessions")).all()

    converted: dict[str, str] = {}
    untouched: set[str] = set()
    for _id, reference in rows:
        match = OLD_PATTERN.match(reference)
        if match:
            converted[reference] = match.group(1) + match.group(2)
        elif NEW_PATTERN.match(reference):
            untouched.add(reference)
        else:
            raise RuntimeError(
                f"booking_sessions row {_id} has an unexpected reference {reference!r}; nothing was changed."
            )
    targets = list(converted.values())
    if len(set(targets)) != len(targets) or untouched.intersection(targets):
        raise RuntimeError("Converting booking references would create a duplicate; nothing was changed.")

    op.drop_constraint("ck_booking_sessions_reference", "booking_sessions", type_="check")
    if converted:
        bind.execute(
            sa.text(
                "UPDATE booking_sessions SET public_reference = substr(public_reference, 5, 5) "
                "|| substr(public_reference, 11, 5), updated_at = now() "
                "WHERE public_reference ~ '^DBR-[2-9A-HJ-NP-Z]{5}-[2-9A-HJ-NP-Z]{5}$'"
            )
        )
    op.create_check_constraint("ck_booking_sessions_reference", "booking_sessions", NEW_CHECK)


def downgrade() -> None:
    bind = op.get_bind()
    op.drop_constraint("ck_booking_sessions_reference", "booking_sessions", type_="check")
    bind.execute(
        sa.text(
            "UPDATE booking_sessions SET public_reference = 'DBR-' || substr(public_reference, 1, 5) "
            "|| '-' || substr(public_reference, 6, 5) "
            "WHERE public_reference ~ '^[2-9A-HJ-NP-Z]{10}$'"
        )
    )
    taken = {row[0] for row in bind.execute(sa.text("SELECT public_reference FROM booking_sessions"))}
    leftovers = bind.execute(sa.text("SELECT id FROM booking_sessions WHERE public_reference !~ '^DBR-'")).all()
    for (session_id,) in leftovers:
        while True:
            body = "".join(secrets.choice(OLD_ALPHABET) for _ in range(10))
            candidate = f"DBR-{body[:5]}-{body[5:]}"
            if candidate not in taken:
                taken.add(candidate)
                break
        bind.execute(
            sa.text("UPDATE booking_sessions SET public_reference = :ref WHERE id = :id"),
            {"ref": candidate, "id": session_id},
        )
    op.create_check_constraint("ck_booking_sessions_reference", "booking_sessions", OLD_CHECK)
