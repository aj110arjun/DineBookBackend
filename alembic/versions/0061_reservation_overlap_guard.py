"""Database-level double-booking guard, idempotency key and hold indexes.

Additive only; no existing row is deleted or changed except the two new
``reservation_tables`` columns, which are back-filled.

* ``reservation_tables.booked_during`` (local wall-clock ``tsrange [start, end)``)
  and ``reservation_tables.blocks_table`` are maintained by triggers from the
  parent reservation, and the exclusion constraint
  ``ex_reservation_tables_no_overlap`` forbids two blocking bookings of one
  table whose slots overlap (``existing_start < requested_end AND
  existing_end > requested_start``). The row-lock protocol in
  ``app/services/reservation_booking.py`` stays the primary mechanism; this is
  the final safety net for any code path or manual SQL that bypasses it.
* Bookings that ended before yesterday are back-filled as non-blocking: they
  cannot collide with new bookings, and a historical double booking (if any)
  must not block the deploy.
* Pre-flight check: if *current or future* blocking bookings already overlap,
  the migration stops with the list of conflicting reservations instead of
  changing them. Resolve those manually, then re-run ``alembic upgrade head``.
* ``reservations.client_request_key`` + unique ``(user_id, client_request_key)``
  makes ``POST /api/customer/reservations`` idempotent per Idempotency-Key.
* ``ck_reservations_status`` is added ``NOT VALID`` (enforced for new writes)
  and validated only when every existing row already satisfies it.

Requires the ``btree_gist`` extension (bundled with PostgreSQL contrib; on
Amazon RDS it is on the allow-list). The migrating role needs permission to
``CREATE EXTENSION`` the first time.

Revision ID: 0061_reservation_overlap_guard
Revises: 0060_promotional_campaigns
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0061_reservation_overlap_guard"
down_revision = "0060_promotional_campaigns"
branch_labels = None
depends_on = None

STATUSES = ("PENDING_PAYMENT", "CONFIRMED", "SEATED", "COMPLETED", "CANCELLED", "REJECTED", "NO_SHOW", "EXPIRED")
STATUS_CHECK = "status IN (" + ",".join(f"'{status}'" for status in STATUSES) + ")"

SLOT_FUNCTION = """
CREATE OR REPLACE FUNCTION dinebook_reservation_slot(day date, starts time, ends time)
RETURNS tsrange LANGUAGE sql IMMUTABLE AS $$
    -- Local wall-clock interval; a booking ending at or before its start crosses midnight.
    SELECT tsrange(day + starts, CASE WHEN ends <= starts THEN (day + 1) + ends ELSE day + ends END, '[)')
$$;
"""

# Mirrors app/services/table_availability.table_statuses: CONFIRMED/SEATED, and
# PENDING_PAYMENT while its payment hold has not lapsed.
BLOCKS_FUNCTION = """
CREATE OR REPLACE FUNCTION dinebook_reservation_blocks(status varchar, hold_expires_at timestamptz)
RETURNS boolean LANGUAGE sql STABLE AS $$
    SELECT status IN ('CONFIRMED', 'SEATED')
        OR (status = 'PENDING_PAYMENT' AND (hold_expires_at IS NULL OR hold_expires_at > now()))
$$;
"""

ASSIGNMENT_TRIGGER_FUNCTION = """
CREATE OR REPLACE FUNCTION dinebook_reservation_tables_fill_slot()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    SELECT dinebook_reservation_slot(r.reservation_date, r.start_time, r.end_time),
           dinebook_reservation_blocks(r.status, r.hold_expires_at)
      INTO NEW.booked_during, NEW.blocks_table
      FROM reservations r
     WHERE r.id = NEW.reservation_id;
    RETURN NEW;
END;
$$;
"""

RESERVATION_TRIGGER_FUNCTION = """
CREATE OR REPLACE FUNCTION dinebook_reservations_sync_table_slots()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    UPDATE reservation_tables
       SET booked_during = dinebook_reservation_slot(NEW.reservation_date, NEW.start_time, NEW.end_time),
           blocks_table = dinebook_reservation_blocks(NEW.status, NEW.hold_expires_at)
     WHERE reservation_id = NEW.id;
    RETURN NULL;
END;
$$;
"""


def upgrade() -> None:
    bind = op.get_bind()
    op.execute("CREATE EXTENSION IF NOT EXISTS btree_gist")

    # --- idempotency key + hold index -------------------------------------------------
    op.add_column("reservations", sa.Column("client_request_key", sa.String(length=64), nullable=True))
    op.create_index(
        "uq_reservations_user_client_request_key",
        "reservations",
        ["user_id", "client_request_key"],
        unique=True,
        postgresql_where=sa.text("client_request_key IS NOT NULL"),
    )
    op.create_index(
        "ix_reservations_open_holds",
        "reservations",
        ["hold_expires_at"],
        postgresql_where=sa.text("status = 'PENDING_PAYMENT'"),
    )
    op.create_index("ix_reservation_tables_reservation", "reservation_tables", ["reservation_id"])

    # --- status check (enforced for new writes; validated when existing data allows) ---
    op.execute(f"ALTER TABLE reservations ADD CONSTRAINT ck_reservations_status CHECK ({STATUS_CHECK}) NOT VALID")
    invalid = bind.execute(sa.text(f"SELECT count(*) FROM reservations WHERE NOT ({STATUS_CHECK})")).scalar_one()
    if invalid == 0:
        op.execute("ALTER TABLE reservations VALIDATE CONSTRAINT ck_reservations_status")

    # --- slot columns, triggers, back-fill ---------------------------------------------
    op.add_column("reservation_tables", sa.Column("booked_during", postgresql.TSRANGE(), nullable=True))
    op.add_column(
        "reservation_tables",
        sa.Column("blocks_table", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.execute(SLOT_FUNCTION)
    op.execute(BLOCKS_FUNCTION)
    op.execute(ASSIGNMENT_TRIGGER_FUNCTION)
    op.execute(RESERVATION_TRIGGER_FUNCTION)
    op.execute(
        """
        UPDATE reservation_tables rt
           SET booked_during = dinebook_reservation_slot(r.reservation_date, r.start_time, r.end_time),
               blocks_table = dinebook_reservation_blocks(r.status, r.hold_expires_at)
                              AND r.reservation_date >= CURRENT_DATE - 1
          FROM reservations r
         WHERE r.id = rt.reservation_id
        """
    )
    conflicts = bind.execute(
        sa.text(
            """
            SELECT a.table_id, a.reservation_id, b.reservation_id
              FROM reservation_tables a
              JOIN reservation_tables b
                ON a.table_id = b.table_id AND a.id < b.id AND a.booked_during && b.booked_during
             WHERE a.blocks_table AND b.blocks_table
             LIMIT 20
            """
        )
    ).all()
    if conflicts:
        listed = "; ".join(f"table {table} reservations {first} / {second}" for table, first, second in conflicts)
        raise RuntimeError(
            "Cannot add the double-booking guard: these current or future bookings already overlap "
            f"({listed}). Cancel or move one booking of each pair, then run the migration again."
        )

    op.execute(
        """
        CREATE TRIGGER trg_reservation_tables_fill_slot
        BEFORE INSERT OR UPDATE OF reservation_id ON reservation_tables
        FOR EACH ROW EXECUTE FUNCTION dinebook_reservation_tables_fill_slot()
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_reservations_sync_table_slots
        AFTER UPDATE OF status, reservation_date, start_time, end_time, hold_expires_at ON reservations
        FOR EACH ROW
        WHEN (
            OLD.status IS DISTINCT FROM NEW.status
            OR OLD.reservation_date IS DISTINCT FROM NEW.reservation_date
            OR OLD.start_time IS DISTINCT FROM NEW.start_time
            OR OLD.end_time IS DISTINCT FROM NEW.end_time
            OR OLD.hold_expires_at IS DISTINCT FROM NEW.hold_expires_at
        )
        EXECUTE FUNCTION dinebook_reservations_sync_table_slots()
        """
    )
    op.execute(
        """
        ALTER TABLE reservation_tables
          ADD CONSTRAINT ex_reservation_tables_no_overlap
          EXCLUDE USING gist (table_id WITH =, booked_during WITH &&) WHERE (blocks_table)
        """
    )


def downgrade() -> None:
    op.execute("ALTER TABLE reservation_tables DROP CONSTRAINT IF EXISTS ex_reservation_tables_no_overlap")
    op.execute("DROP TRIGGER IF EXISTS trg_reservations_sync_table_slots ON reservations")
    op.execute("DROP TRIGGER IF EXISTS trg_reservation_tables_fill_slot ON reservation_tables")
    op.execute("DROP FUNCTION IF EXISTS dinebook_reservations_sync_table_slots()")
    op.execute("DROP FUNCTION IF EXISTS dinebook_reservation_tables_fill_slot()")
    op.execute("DROP FUNCTION IF EXISTS dinebook_reservation_blocks(varchar, timestamptz)")
    op.execute("DROP FUNCTION IF EXISTS dinebook_reservation_slot(date, time, time)")
    op.drop_column("reservation_tables", "blocks_table")
    op.drop_column("reservation_tables", "booked_during")
    op.execute("ALTER TABLE reservations DROP CONSTRAINT IF EXISTS ck_reservations_status")
    op.drop_index("ix_reservation_tables_reservation", table_name="reservation_tables")
    op.drop_index("ix_reservations_open_holds", table_name="reservations")
    op.drop_index("uq_reservations_user_client_request_key", table_name="reservations")
    op.drop_column("reservations", "client_request_key")
