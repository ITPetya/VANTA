"""Semantic search: pgvector and the table search_chunks

Revision ID: 0031
Revises: 0030
Create Date: 2026-12-02
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0031"
down_revision: str | None = "0030"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.create_table(
        "search_chunks",
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("source_type", sa.String(10), nullable=False),
        sa.Column("source_id", sa.String(64), nullable=False),
        sa.Column("sensitivity", sa.SmallInteger(), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("content_hash", sa.LargeBinary(), nullable=False),
        sa.Column("model", sa.String(100), nullable=False),
        sa.Column("payload", sa.LargeBinary(), nullable=False),
        sa.Column(
            "indexed_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_search_chunks_user_id_users")
        ),
        sa.PrimaryKeyConstraint(
            "user_id", "source_type", "source_id", name=op.f("pk_search_chunks")
        ),
        sa.CheckConstraint(
            "sensitivity BETWEEN 1 AND 2", name=op.f("ck_search_chunks_sensitivity_range")
        ),
        sa.CheckConstraint(
            "source_type IN ('mail', 'news', 'calendar', 'briefing', 'entity')",
            name=op.f("ck_search_chunks_source_known"),
        ),
        sa.CheckConstraint(
            "octet_length(content_hash) = 32", name=op.f("ck_search_chunks_hash_length")
        ),
    )
    # The column type comes from the extension, so it is added in SQL.
    op.execute("ALTER TABLE search_chunks ADD COLUMN embedding vector(384) NOT NULL")
    op.create_index(
        "ix_search_chunks_time", "search_chunks", ["user_id", "source_type", "occurred_at"]
    )
    # No vector index on purpose: every query filters by user (and mostly by source and time),
    # an exact scan over some ten thousand rows takes milliseconds and an approximate index
    # would return too few hits after the filter.


def downgrade() -> None:
    op.drop_table("search_chunks")
