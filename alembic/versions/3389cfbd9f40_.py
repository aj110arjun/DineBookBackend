
"""Remove Google Calendar integration and add reservation hold expiry."""

from alembic import op
import sqlalchemy as sa

revision = "3389cfbd9f40"
down_revision = "0059_no_show_cooldown"
branch_labels = None
depends_on = None


def upgrade():
    # Add reservation hold expiry.
    op.add_column(
        "reservations",
        sa.Column("hold_expires_at", sa.DateTime(timezone=True), nullable=True),
    )

    # Remove Google Calendar columns if they exist.
    op.execute("""
        ALTER TABLE reservations
        DROP COLUMN IF EXISTS google_calender_event_id CASCADE
    """)

    op.execute("""
        ALTER TABLE users
        DROP COLUMN IF EXISTS google_calender_refresh_token CASCADE
    """)

    op.execute("""
        ALTER TABLE users
        DROP COLUMN IF EXISTS google_calender_token_expiry CASCADE
    """)

    op.execute("""
        ALTER TABLE users
        DROP COLUMN IF EXISTS google_calender_access_token CASCADE
    """)


def downgrade():
    # Restore the previous database structure.
    op.add_column(
        "users",
        sa.Column("google_calender_access_token", sa.VARCHAR(2048), nullable=True),
    )

    op.add_column(
        "users",
        sa.Column(
            "google_calender_token_expiry",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
    )

    op.add_column(
        "users",
        sa.Column("google_calender_refresh_token", sa.VARCHAR(2048), nullable=True),
    )

    op.add_column(
        "reservations",
        sa.Column("google_calender_event_id", sa.VARCHAR(255), nullable=True),
    )

    op.drop_column("reservations", "hold_expires_at")
