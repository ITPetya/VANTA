"""Classification results of mails and articles

Revision ID: 0017
Revises: 0016
Create Date: 2026-11-30
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "0017"
down_revision: str | None = "0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "item_analyses",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("item_type", sa.String(length=10), nullable=False),
        sa.Column("item_id", sa.Uuid(), nullable=False),
        sa.Column("prompt_version", sa.Integer(), nullable=False),
        sa.Column("depth", sa.String(length=5), nullable=False),
        sa.Column("method", sa.String(length=5), nullable=False),
        sa.Column("sensitivity", sa.SmallInteger(), nullable=False),
        sa.Column("urgency", sa.String(length=12), nullable=False),
        sa.Column("payload", sa.LargeBinary(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "sensitivity BETWEEN 1 AND 3", name=op.f("ck_item_analyses_sensitivity_range")
        ),
        sa.CheckConstraint(
            "item_type in ('mail', 'news')", name=op.f("ck_item_analyses_item_type_known")
        ),
        sa.CheckConstraint("depth in ('quick', 'full')", name=op.f("ck_item_analyses_depth_known")),
        sa.CheckConstraint(
            "method in ('llm', 'rules')", name=op.f("ck_item_analyses_method_known")
        ),
        sa.CheckConstraint(
            "urgency in ('now', 'next_window', 'background')",
            name=op.f("ck_item_analyses_urgency_known"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_item_analyses_user_id_users")
        ),
        sa.PrimaryKeyConstraint(
            "user_id",
            "item_type",
            "item_id",
            "prompt_version",
            "depth",
            name=op.f("pk_item_analyses"),
        ),
    )
    op.create_index(
        "ix_item_analyses_urgency", "item_analyses", ["user_id", "urgency", "created_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_item_analyses_urgency", table_name="item_analyses")
    op.drop_table("item_analyses")
