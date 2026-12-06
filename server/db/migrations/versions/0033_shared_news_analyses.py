"""Shared classification of public articles: shared_news_analyses

Revision ID: 0033
Revises: 0032
Create Date: 2026-12-06
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0033"
down_revision: str | None = "0032"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # No user column on purpose: only level 1 (public) content, see docs/EINORDNUNG.md.
    # Existing results are taken over by the next batch run (classify.share_existing).
    op.create_table(
        "shared_news_analyses",
        sa.Column("link_key", sa.LargeBinary(), nullable=False),
        sa.Column("prompt_version", sa.Integer(), nullable=False),
        sa.Column("urgency", sa.String(length=12), nullable=False),
        sa.Column("payload", sa.Text(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "urgency in ('now', 'next_window', 'background')",
            name=op.f("ck_shared_news_analyses_urgency_known"),
        ),
        sa.PrimaryKeyConstraint("link_key", "prompt_version", name=op.f("pk_shared_news_analyses")),
    )


def downgrade() -> None:
    op.drop_table("shared_news_analyses")
