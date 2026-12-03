"""Smart seating allocation: Flexi Seating, Table Queue, promotion history, status history, outbox.

Additive only. No existing row is deleted; existing rows only receive defaults:

* ``reservations.allocation_type`` = 'TABLE' for every existing booking (they all
  have specific tables), ``queue_entry_id`` / ``seating_assigned_*`` NULL.
* ``dining_tables.reserved_for_flexi`` = false, so no table changes behaviour
  until a manager holds it back for Flexi Seating *and* enables Flexi Seating.
* New tables start empty; a restaurant without a policy row keeps today's
  behaviour (Flexi Seating and Table Queue both off).

Downgrade drops only what this revision added.

Revision ID: 0062_smart_seating_allocation
Revises: 0061_reservation_overlap_guard
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0062_smart_seating_allocation"
down_revision = "0061_reservation_overlap_guard"
branch_labels = None
depends_on = None

UUID = postgresql.UUID(as_uuid=True)
TZ = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "restaurant_reservation_policies",
        sa.Column("restaurant_id", UUID, sa.ForeignKey("restaurants.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("flexi_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("flexi_max_guests", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("queue_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("queue_max_entries", sa.Integer(), nullable=False, server_default="20"),
        sa.Column("promotion_window_minutes", sa.Integer(), nullable=False, server_default="30"),
        sa.Column("queue_cutoff_minutes", sa.Integer(), nullable=False, server_default="60"),
        sa.Column("queue_priority_mode", sa.String(20), nullable=False, server_default="FIFO"),
        sa.Column("queue_skip_policy", sa.String(20), nullable=False, server_default="SKIP_UNFIT"),
        sa.Column("created_at", TZ, nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", TZ, nullable=False, server_default=sa.text("now()")),
        sa.CheckConstraint("flexi_max_guests >= 0 AND flexi_max_guests <= 1000", name="ck_reservation_policy_flexi"),
        sa.CheckConstraint(
            "queue_max_entries >= 1 AND queue_max_entries <= 500", name="ck_reservation_policy_queue_max"
        ),
        sa.CheckConstraint(
            "promotion_window_minutes >= 5 AND promotion_window_minutes <= 1440",
            name="ck_reservation_policy_promotion_window",
        ),
        sa.CheckConstraint(
            "queue_cutoff_minutes >= 0 AND queue_cutoff_minutes <= 1440", name="ck_reservation_policy_cutoff"
        ),
        sa.CheckConstraint("queue_priority_mode IN ('FIFO','PRIORITY')", name="ck_reservation_policy_priority_mode"),
        sa.CheckConstraint("queue_skip_policy IN ('SKIP_UNFIT','STRICT')", name="ck_reservation_policy_skip_policy"),
    )

    op.execute("CREATE SEQUENCE IF NOT EXISTS table_queue_sequence AS bigint START 1001")
    op.create_table(
        "table_queue_entries",
        sa.Column("id", UUID, primary_key=True),
        sa.Column(
            "sequence", sa.BigInteger(), nullable=False, server_default=sa.text("nextval('table_queue_sequence')")
        ),
        sa.Column("restaurant_id", UUID, sa.ForeignKey("restaurants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", UUID, sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("party_size", sa.Integer(), nullable=False),
        sa.Column("requested_date", sa.Date(), nullable=False),
        sa.Column("start_time", sa.Time(), nullable=False),
        sa.Column("duration_minutes", sa.Integer(), nullable=False, server_default="90"),
        sa.Column("priority", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("status", sa.String(20), nullable=False, server_default="WAITING"),
        sa.Column("status_reason", sa.String(300), nullable=True),
        sa.Column("notify_in_app", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("notify_email", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("client_request_key", sa.String(64), nullable=True),
        sa.Column("created_at", TZ, nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", TZ, nullable=False, server_default=sa.text("now()")),
        sa.Column("offered_at", TZ, nullable=True),
        sa.Column("offer_expires_at", TZ, nullable=True),
        sa.Column("resolved_at", TZ, nullable=True),
        sa.CheckConstraint(
            "status IN ('WAITING','OFFERED','ACCEPTED','DECLINED','EXPIRED','WITHDRAWN','REMOVED')",
            name="ck_table_queue_status",
        ),
        sa.CheckConstraint("party_size >= 1 AND party_size <= 16", name="ck_table_queue_party_size"),
        sa.CheckConstraint("duration_minutes >= 30 AND duration_minutes <= 720", name="ck_table_queue_duration"),
    )
    op.execute("ALTER SEQUENCE table_queue_sequence OWNED BY table_queue_entries.sequence")
    op.create_index(
        "uq_table_queue_active_customer_day",
        "table_queue_entries",
        ["restaurant_id", "user_id", "requested_date"],
        unique=True,
        postgresql_where=sa.text("status IN ('WAITING','OFFERED')"),
    )
    op.create_index(
        "ix_table_queue_waiting",
        "table_queue_entries",
        ["restaurant_id", "requested_date", "priority", "sequence"],
        postgresql_where=sa.text("status = 'WAITING'"),
    )
    op.create_index("ix_table_queue_user_created", "table_queue_entries", ["user_id", "created_at"])

    op.create_table(
        "capacity_events",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("restaurant_id", UUID, sa.ForeignKey("restaurants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("service_date", sa.Date(), nullable=False),
        sa.Column("reason", sa.String(60), nullable=False),
        sa.Column("source_reservation_id", UUID, nullable=True),
        sa.Column("dedupe_key", sa.String(160), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="PENDING"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_error", sa.String(300), nullable=True),
        sa.Column("available_at", TZ, nullable=False, server_default=sa.text("now()")),
        sa.Column("created_at", TZ, nullable=False, server_default=sa.text("now()")),
        sa.Column("processed_at", TZ, nullable=True),
        sa.CheckConstraint("status IN ('PENDING','PROCESSED','FAILED')", name="ck_capacity_events_status"),
    )
    op.create_index("uq_capacity_events_dedupe", "capacity_events", ["dedupe_key"], unique=True)
    op.create_index(
        "ix_capacity_events_pending",
        "capacity_events",
        ["available_at", "id"],
        postgresql_where=sa.text("status = 'PENDING'"),
    )

    # Reservations: allocation type, flexi assignment, queue link (all additive).
    op.add_column("reservations", sa.Column("allocation_type", sa.String(20), nullable=False, server_default="TABLE"))
    op.add_column("reservations", sa.Column("seating_assigned_at", TZ, nullable=True))
    op.add_column(
        "reservations",
        sa.Column("seating_assigned_by", UUID, sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
    )
    op.add_column(
        "reservations",
        sa.Column("queue_entry_id", UUID, sa.ForeignKey("table_queue_entries.id", ondelete="SET NULL"), nullable=True),
    )
    op.create_check_constraint(
        "ck_reservations_allocation_type", "reservations", "allocation_type IN ('TABLE','FLEXI')"
    )
    op.create_index(
        "uq_reservations_queue_entry",
        "reservations",
        ["queue_entry_id"],
        unique=True,
        postgresql_where=sa.text("queue_entry_id IS NOT NULL"),
    )
    op.create_index(
        "ix_reservations_flexi_day",
        "reservations",
        ["restaurant_id", "reservation_date"],
        postgresql_where=sa.text("allocation_type = 'FLEXI'"),
    )

    op.add_column(
        "dining_tables", sa.Column("reserved_for_flexi", sa.Boolean(), nullable=False, server_default=sa.text("false"))
    )

    op.create_table(
        "table_queue_promotions",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("queue_entry_id", UUID, sa.ForeignKey("table_queue_entries.id", ondelete="CASCADE"), nullable=False),
        sa.Column("restaurant_id", UUID, sa.ForeignKey("restaurants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("reservation_id", UUID, sa.ForeignKey("reservations.id", ondelete="SET NULL"), nullable=True),
        sa.Column(
            "capacity_event_id",
            sa.BigInteger(),
            sa.ForeignKey("capacity_events.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("outcome", sa.String(20), nullable=False),
        sa.Column("allocation_type", sa.String(20), nullable=True),
        sa.Column("offered_table_ids", sa.JSON(), nullable=True),
        sa.Column("offered_capacity", sa.Integer(), nullable=True),
        sa.Column("offer_expires_at", TZ, nullable=True),
        sa.Column("reason", sa.String(300), nullable=True),
        sa.Column("actor_id", UUID, sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", TZ, nullable=False, server_default=sa.text("now()")),
        sa.Column("resolved_at", TZ, nullable=True),
        sa.CheckConstraint(
            "outcome IN ('OFFERED','ACCEPTED','DECLINED','EXPIRED','SKIPPED')", name="ck_table_queue_promotion_outcome"
        ),
    )
    op.create_index("ix_table_queue_promotions_entry", "table_queue_promotions", ["queue_entry_id", "created_at"])
    op.create_index("ix_table_queue_promotions_restaurant", "table_queue_promotions", ["restaurant_id", "created_at"])

    op.create_table(
        "reservation_status_events",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("reservation_id", UUID, sa.ForeignKey("reservations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("previous_status", sa.String(30), nullable=True),
        sa.Column("new_status", sa.String(30), nullable=False),
        sa.Column("trigger", sa.String(40), nullable=False),
        sa.Column("actor_id", UUID, sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("actor_role", sa.String(20), nullable=True),
        sa.Column("reason", sa.String(500), nullable=True),
        sa.Column("metadata", sa.JSON(), nullable=False, server_default=sa.text("'{}'::json")),
        sa.Column("created_at", TZ, nullable=False, server_default=sa.text("now()")),
    )
    op.create_index("ix_reservation_status_events_reservation", "reservation_status_events", ["reservation_id", "id"])


def downgrade() -> None:
    op.drop_index("ix_reservation_status_events_reservation", table_name="reservation_status_events")
    op.drop_table("reservation_status_events")
    op.drop_index("ix_table_queue_promotions_restaurant", table_name="table_queue_promotions")
    op.drop_index("ix_table_queue_promotions_entry", table_name="table_queue_promotions")
    op.drop_table("table_queue_promotions")
    op.drop_column("dining_tables", "reserved_for_flexi")
    op.drop_index("ix_reservations_flexi_day", table_name="reservations")
    op.drop_index("uq_reservations_queue_entry", table_name="reservations")
    op.drop_constraint("ck_reservations_allocation_type", "reservations", type_="check")
    op.drop_column("reservations", "queue_entry_id")
    op.drop_column("reservations", "seating_assigned_by")
    op.drop_column("reservations", "seating_assigned_at")
    op.drop_column("reservations", "allocation_type")
    op.drop_index("ix_capacity_events_pending", table_name="capacity_events")
    op.drop_index("uq_capacity_events_dedupe", table_name="capacity_events")
    op.drop_table("capacity_events")
    op.drop_index("ix_table_queue_user_created", table_name="table_queue_entries")
    op.drop_index("ix_table_queue_waiting", table_name="table_queue_entries")
    op.drop_index("uq_table_queue_active_customer_day", table_name="table_queue_entries")
    op.drop_table("table_queue_entries")
    op.execute("DROP SEQUENCE IF EXISTS table_queue_sequence")
    op.drop_table("restaurant_reservation_policies")
