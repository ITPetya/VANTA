"""Learned delivery times: switch per kind, learned times, planned days

Revision ID: 0025
Revises: 0024
Create Date: 2026-12-01
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "0025"
down_revision: str | None = "0024"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "briefing_schedules",
        sa.Column("auto_adjust", sa.Boolean(), server_default=sa.text("true"), nullable=False),
    )
    op.create_table(
        "delivery_times",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.String(length=10), nullable=False),
        sa.Column("day_type", sa.String(length=7), nullable=False),
        sa.Column("window_time", sa.String(length=5), nullable=False),
        sa.Column("reason", sa.String(length=200), nullable=False),
        sa.Column("observations", sa.Integer(), nullable=False),
        sa.Column("changed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "kind IN ('morning', 'break', 'evening')",
            name=op.f("ck_delivery_times_kind_known"),
        ),
        sa.CheckConstraint(
            "day_type IN ('weekday', 'weekend')",
            name=op.f("ck_delivery_times_day_type_known"),
        ),
        sa.CheckConstraint(
            "observations >= 0", name=op.f("ck_delivery_times_observations_nonnegative")
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_delivery_times_user_id_users")
        ),
        sa.PrimaryKeyConstraint("user_id", "kind", "day_type", name=op.f("pk_delivery_times")),
    )
    op.create_table(
        "delivery_days",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.String(length=10), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("window_time", sa.String(length=5), nullable=False),
        sa.Column("explored", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("offset_minutes", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "kind IN ('morning', 'break', 'evening')",
            name=op.f("ck_delivery_days_kind_known"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_delivery_days_user_id_users")
        ),
        sa.PrimaryKeyConstraint("user_id", "kind", "day", name=op.f("pk_delivery_days")),
    )


def downgrade() -> None:
    op.drop_table("delivery_days")
    op.drop_table("delivery_times")
    op.drop_column("briefing_schedules", "auto_adjust")
