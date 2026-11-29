"""Sensor findings in insights: new kind and resolved_at

Revision ID: 0010
Revises: 0009
Create Date: 2026-11-29
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("insights", sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True))
    op.drop_constraint(op.f("ck_insights_kind_known"), "insights", type_="check")
    op.create_check_constraint(
        op.f("ck_insights_kind_known"),
        "insights",
        "kind IN ('spike', 'streak', 'trend', 'sensor_missing')",
    )


def downgrade() -> None:
    op.execute("DELETE FROM insights WHERE kind = 'sensor_missing'")
    op.drop_constraint(op.f("ck_insights_kind_known"), "insights", type_="check")
    op.create_check_constraint(
        op.f("ck_insights_kind_known"), "insights", "kind IN ('spike', 'streak', 'trend')"
    )
    op.drop_column("insights", "resolved_at")
