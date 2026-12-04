"""DineBook Booking Reference (DBR): booking_sessions, 1:1 with reservations.

Additive only. Existing reservations are deliberately NOT backfilled: no
historical DBR is invented, and nothing links historical walk-in orders to
reservations. Older bookings keep working through their reservation code
(RES-…); their orders keep their existing ``reservation_id`` link.

Revision ID: 0063_booking_reference
Revises: 0062_smart_seating_allocation
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0063_booking_reference"
down_revision = "0062_smart_seating_allocation"
branch_labels = None
depends_on = None

UUID = postgresql.UUID(as_uuid=True)
TZ = sa.DateTime(timezone=True)


def upgrade() -> None:
    # Target for the composite owner FK (id is already the primary key, so this cannot fail).
    op.create_unique_constraint("uq_reservations_id_owner", "reservations", ["id", "user_id", "restaurant_id"])
    op.create_table(
        "booking_sessions",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("public_reference", sa.String(16), nullable=False),
        sa.Column("customer_id", UUID, nullable=False),
        sa.Column("restaurant_id", UUID, nullable=False),
        sa.Column("reservation_id", UUID, nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="BOOKED"),
        sa.Column("created_at", TZ, nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", TZ, nullable=False, server_default=sa.text("now()")),
        sa.ForeignKeyConstraint(
            ["reservation_id", "customer_id", "restaurant_id"],
            ["reservations.id", "reservations.user_id", "reservations.restaurant_id"],
            name="fk_booking_sessions_reservation_owner",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "status IN ('AWAITING_PAYMENT','BOOKED','CHECKED_IN','COMPLETED','CANCELLED','NO_SHOW','EXPIRED')",
            name="ck_booking_sessions_status",
        ),
        sa.CheckConstraint(
            "public_reference ~ '^DBR-[2-9A-HJ-NP-Z]{5}-[2-9A-HJ-NP-Z]{5}$'", name="ck_booking_sessions_reference"
        ),
    )
    op.create_index("uq_booking_sessions_reference", "booking_sessions", ["public_reference"], unique=True)
    op.create_index("uq_booking_sessions_reservation", "booking_sessions", ["reservation_id"], unique=True)
    op.create_index("ix_booking_sessions_customer_created", "booking_sessions", ["customer_id", "created_at"])
    op.create_index("ix_booking_sessions_restaurant_created", "booking_sessions", ["restaurant_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_booking_sessions_restaurant_created", table_name="booking_sessions")
    op.drop_index("ix_booking_sessions_customer_created", table_name="booking_sessions")
    op.drop_index("uq_booking_sessions_reservation", table_name="booking_sessions")
    op.drop_index("uq_booking_sessions_reference", table_name="booking_sessions")
    op.drop_table("booking_sessions")
    op.drop_constraint("uq_reservations_id_owner", "reservations", type_="unique")
