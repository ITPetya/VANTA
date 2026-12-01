"""Insights: new kind "context" (weekly view across sources)

Revision ID: 0027
Revises: 0026
Create Date: 2026-12-01
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0027"
down_revision: str | None = "0026"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint(op.f("ck_insights_kind_known"), "insights", type_="check")
    op.create_check_constraint(
        op.f("ck_insights_kind_known"),
        "insights",
        "kind IN ('spike', 'streak', 'trend', 'sensor_missing', 'context')",
    )


def downgrade() -> None:
    op.execute("DELETE FROM insights WHERE kind = 'context'")
    op.drop_constraint(op.f("ck_insights_kind_known"), "insights", type_="check")
    op.create_check_constraint(
        op.f("ck_insights_kind_known"),
        "insights",
        "kind IN ('spike', 'streak', 'trend', 'sensor_missing')",
    )
