"""Followed topics with automatic follow-up search: followed_topics and topic_updates

Revision ID: 0032
Revises: 0031
Create Date: 2026-12-02
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0032"
down_revision: str | None = "0031"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "followed_topics",
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("state", sa.String(10), nullable=False),
        sa.Column("origin", sa.String(6), nullable=False),
        sa.Column("seed_article_id", sa.Uuid(), nullable=True),
        sa.Column("payload", sa.LargeBinary(), nullable=False),
        sa.Column("expire_days", sa.SmallInteger(), server_default=sa.text("90"), nullable=False),
        sa.Column("last_news_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_search_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_followed_topics_user_id_users")
        ),
        sa.PrimaryKeyConstraint("user_id", "id", name=op.f("pk_followed_topics")),
        sa.UniqueConstraint("user_id", "id", name=op.f("uq_followed_topics_user_id_id")),
        sa.CheckConstraint(
            "state IN ('suggested', 'active', 'muted', 'ended', 'expired')",
            name=op.f("ck_followed_topics_state_known"),
        ),
        sa.CheckConstraint(
            "origin IN ('auto', 'manual')", name=op.f("ck_followed_topics_origin_known")
        ),
        sa.CheckConstraint(
            "expire_days BETWEEN 7 AND 365", name=op.f("ck_followed_topics_expire_days_range")
        ),
    )
    op.create_index("ix_followed_topics_state", "followed_topics", ["user_id", "state"])
    op.create_table(
        "topic_updates",
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("topic_id", sa.Uuid(), nullable=False),
        sa.Column("article_id", sa.Uuid(), nullable=False),
        sa.Column("state", sa.String(10), nullable=False),
        sa.Column("payload", sa.LargeBinary(), nullable=True),
        sa.Column("found_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_topic_updates_user_id_users")
        ),
        sa.ForeignKeyConstraint(
            ["user_id", "topic_id"],
            ["followed_topics.user_id", "followed_topics.id"],
            name=op.f("fk_topic_updates_user_id_topic_id_followed_topics"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("user_id", "topic_id", "article_id", name=op.f("pk_topic_updates")),
        sa.CheckConstraint(
            "state IN ('candidate', 'update', 'repeat')", name=op.f("ck_topic_updates_state_known")
        ),
    )
    op.create_index(
        "ix_topic_updates_topic", "topic_updates", ["user_id", "topic_id", "found_at"]
    )


def downgrade() -> None:
    op.drop_table("topic_updates")
    op.drop_table("followed_topics")
