"""Insights of the trend logic

Revision ID: 0009
Revises: 0008
Create Date: 2026-11-29
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "insights",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("metric", sa.String(length=50), nullable=False),
        sa.Column("origin", sa.String(length=100), nullable=False),
        sa.Column("period_start", sa.Date(), nullable=False),
        sa.Column("period_end", sa.Date(), nullable=False),
        sa.Column("severity", sa.SmallInteger(), nullable=False),
        sa.Column("content", sa.LargeBinary(), nullable=False),
        sa.Column("status", sa.String(length=16), server_default="new", nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("seen_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "kind IN ('spike', 'streak', 'trend')", name=op.f("ck_insights_kind_known")
        ),
        sa.CheckConstraint("status IN ('new', 'seen')", name=op.f("ck_insights_status_known")),
        sa.CheckConstraint("severity BETWEEN 1 AND 3", name=op.f("ck_insights_severity_range")),
        sa.CheckConstraint("period_start <= period_end", name=op.f("ck_insights_period_ordered")),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name=op.f("fk_insights_user_id_users")),
        sa.PrimaryKeyConstraint("user_id", "id", name=op.f("pk_insights")),
        sa.UniqueConstraint(
            "user_id",
            "kind",
            "metric",
            "origin",
            "period_start",
            "period_end",
            name=op.f("uq_insights_user_id_kind_metric_origin_period_start_period_end"),
        ),
    )
    op.create_index("ix_insights_created", "insights", ["user_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_insights_created", table_name="insights")
    op.drop_table("insights")
