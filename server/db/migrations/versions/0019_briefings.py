"""Briefings

Revision ID: 0019
Revises: 0018
Create Date: 2026-11-30
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "0019"
down_revision: str | None = "0018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "briefings",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=10), nullable=False),
        sa.Column("briefing_date", sa.Date(), nullable=False),
        sa.Column("composed_with", sa.String(length=4), nullable=False),
        sa.Column("content", sa.LargeBinary(), nullable=False),
        sa.Column("health", sa.LargeBinary(), nullable=True),
        sa.Column(
            "generated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("kind IN ('morning')", name=op.f("ck_briefings_kind_known")),
        sa.CheckConstraint(
            "composed_with IN ('ai', 'list')", name=op.f("ck_briefings_composed_with_known")
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name=op.f("fk_briefings_user_id_users")),
        sa.PrimaryKeyConstraint("user_id", "id", name=op.f("pk_briefings")),
        sa.UniqueConstraint(
            "user_id", "kind", "briefing_date", name=op.f("uq_briefings_user_id_kind_briefing_date")
        ),
    )
    op.create_index("ix_briefings_date", "briefings", ["user_id", "briefing_date"])


def downgrade() -> None:
    op.drop_index("ix_briefings_date", table_name="briefings")
    op.drop_table("briefings")
