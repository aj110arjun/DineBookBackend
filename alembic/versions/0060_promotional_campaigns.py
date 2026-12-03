"""Promotional campaigns with countdowns and reservation-fee discounts.

Additive only: a new table plus nullable/defaulted reservation columns, so the
previous API version keeps working while this migration is applied.
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "0060_promotional_campaigns"
down_revision = "3389cfbd9f40"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "promotional_campaigns",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("title", sa.String(length=120), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("banner_image_url", sa.String(length=2048), nullable=True),
        sa.Column("banner_public_id", sa.String(length=255), nullable=True),
        sa.Column("campaign_type", sa.String(length=20), nullable=False, server_default="CUSTOM"),
        sa.Column("discount_type", sa.String(length=16), nullable=True),
        sa.Column("discount_value", sa.Numeric(10, 2), nullable=True),
        sa.Column("max_discount", sa.Numeric(10, 2), nullable=True),
        sa.Column("minimum_booking_amount", sa.Numeric(10, 2), nullable=False, server_default="0.00"),
        sa.Column("coupon_code", sa.String(length=40), nullable=True),
        sa.Column("max_redemptions", sa.Integer(), nullable=True),
        sa.Column("per_customer_limit", sa.Integer(), nullable=True),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "restaurant_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("restaurants.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("terms_and_conditions", sa.Text(), nullable=True),
        sa.Column(
            "created_by_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("expires_at > starts_at", name="ck_promotional_campaigns_window"),
        sa.CheckConstraint(
            "(discount_type IS NULL AND discount_value IS NULL) OR "
            "(discount_type IN ('PERCENTAGE', 'FIXED') AND discount_value > 0)",
            name="ck_promotional_campaigns_discount",
        ),
        sa.CheckConstraint(
            "discount_type IS DISTINCT FROM 'PERCENTAGE' OR discount_value <= 100",
            name="ck_promotional_campaigns_percentage_cap",
        ),
        sa.CheckConstraint("max_discount IS NULL OR max_discount > 0", name="ck_promotional_campaigns_max_discount"),
        sa.CheckConstraint("minimum_booking_amount >= 0", name="ck_promotional_campaigns_minimum_nonnegative"),
        sa.CheckConstraint("max_redemptions IS NULL OR max_redemptions > 0", name="ck_promotional_campaigns_max_uses"),
        sa.CheckConstraint(
            "per_customer_limit IS NULL OR per_customer_limit > 0", name="ck_promotional_campaigns_customer_limit"
        ),
        sa.CheckConstraint(
            "campaign_type IN ('FESTIVAL', 'SEASONAL', 'WEEKEND', 'FLASH_SALE', 'RESTAURANT', 'CUSTOM')",
            name="ck_promotional_campaigns_type",
        ),
    )
    op.create_index(
        "uq_promotional_campaigns_coupon_code",
        "promotional_campaigns",
        [sa.text("upper(coupon_code)")],
        unique=True,
        postgresql_where=sa.text("coupon_code IS NOT NULL"),
    )
    op.create_index(
        "ix_promotional_campaigns_active_expires",
        "promotional_campaigns",
        ["is_active", "expires_at", "starts_at"],
    )
    op.create_index(
        "ix_promotional_campaigns_restaurant_expires",
        "promotional_campaigns",
        ["restaurant_id", "expires_at"],
    )

    op.add_column(
        "reservations",
        sa.Column(
            "campaign_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("promotional_campaigns.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.add_column("reservations", sa.Column("campaign_code", sa.String(length=40), nullable=True))
    op.add_column("reservations", sa.Column("campaign_title", sa.String(length=120), nullable=True))
    op.add_column(
        "reservations",
        sa.Column("campaign_discount_amount", sa.Numeric(10, 2), nullable=False, server_default="0.00"),
    )
    op.add_column("reservations", sa.Column("fee_before_discount", sa.Numeric(10, 2), nullable=True))
    op.create_index(
        "ix_reservations_campaign_user",
        "reservations",
        ["campaign_id", "user_id"],
        postgresql_where=sa.text("campaign_id IS NOT NULL"),
    )


def downgrade():
    op.drop_index("ix_reservations_campaign_user", table_name="reservations")
    op.drop_column("reservations", "fee_before_discount")
    op.drop_column("reservations", "campaign_discount_amount")
    op.drop_column("reservations", "campaign_title")
    op.drop_column("reservations", "campaign_code")
    op.drop_column("reservations", "campaign_id")
    op.drop_index("ix_promotional_campaigns_restaurant_expires", table_name="promotional_campaigns")
    op.drop_index("ix_promotional_campaigns_active_expires", table_name="promotional_campaigns")
    op.drop_index("uq_promotional_campaigns_coupon_code", table_name="promotional_campaigns")
    op.drop_table("promotional_campaigns")
