"""Break and evening briefing: more kinds, own times per user

Revision ID: 0024
Revises: 0023
Create Date: 2026-12-01
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "0024"
down_revision: str | None = "0023"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint(op.f("ck_briefings_kind_known"), "briefings", type_="check")
    op.create_check_constraint(
        op.f("ck_briefings_kind_known"),
        "briefings",
        "kind IN ('morning', 'break', 'evening')",
    )
    op.create_table(
        "briefing_schedules",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.String(length=10), nullable=False),
        sa.Column("window_time", sa.String(length=5), nullable=True),
        sa.Column("cutoff_time", sa.String(length=5), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "kind IN ('morning', 'break', 'evening')",
            name=op.f("ck_briefing_schedules_kind_known"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_briefing_schedules_user_id_users")
        ),
        sa.PrimaryKeyConstraint("user_id", "kind", name=op.f("pk_briefing_schedules")),
    )


def downgrade() -> None:
    op.drop_table("briefing_schedules")
    op.drop_constraint(op.f("ck_briefings_kind_known"), "briefings", type_="check")
    op.create_check_constraint(op.f("ck_briefings_kind_known"), "briefings", "kind IN ('morning')")
