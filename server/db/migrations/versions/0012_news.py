"""News articles, interactions and feed state

Revision ID: 0012
Revises: 0011
Create Date: 2026-11-30
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "news_articles",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("link_key", sa.LargeBinary(), nullable=False),
        sa.Column("feed_key", sa.String(length=40), nullable=False),
        sa.Column("source_name", sa.String(length=100), nullable=False),
        sa.Column("section", sa.String(length=100), nullable=True),
        sa.Column("title", sa.String(length=500), nullable=False),
        sa.Column("summary", sa.String(length=2000), nullable=True),
        sa.Column("link", sa.String(length=2000), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("paywall", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("raw_item_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["user_id", "raw_item_id"],
            ["raw_items.user_id", "raw_items.id"],
            name=op.f("fk_news_articles_user_id_raw_items"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_news_articles_user_id_users")
        ),
        sa.PrimaryKeyConstraint("user_id", "id", name=op.f("pk_news_articles")),
        sa.UniqueConstraint("user_id", "link_key", name=op.f("uq_news_articles_user_id_link_key")),
    )
    op.create_index("ix_news_articles_published", "news_articles", ["user_id", "published_at"])
    op.create_table(
        "news_events",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("article_id", sa.Uuid(), nullable=False),
        sa.Column("event", sa.String(length=16), nullable=False),
        sa.Column("event_date", sa.DateTime(timezone=True), nullable=False),
        sa.Column("raw_item_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "event IN ('shown', 'opened', 'dismissed')", name=op.f("ck_news_events_event_known")
        ),
        sa.ForeignKeyConstraint(
            ["user_id", "raw_item_id"],
            ["raw_items.user_id", "raw_items.id"],
            name=op.f("fk_news_events_user_id_raw_items"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_news_events_user_id_users")
        ),
        sa.PrimaryKeyConstraint("user_id", "id", name=op.f("pk_news_events")),
    )
    op.create_index("ix_news_events_article", "news_events", ["user_id", "article_id"])
    op.create_table(
        "news_feed_state",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("feed_key", sa.String(length=40), nullable=False),
        sa.Column("etag", sa.String(length=500), nullable=True),
        sa.Column("last_modified", sa.String(length=100), nullable=True),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_news_feed_state_user_id_users")
        ),
        sa.PrimaryKeyConstraint("user_id", "feed_key", name=op.f("pk_news_feed_state")),
    )


def downgrade() -> None:
    op.drop_table("news_feed_state")
    op.drop_index("ix_news_events_article", table_name="news_events")
    op.drop_table("news_events")
    op.drop_index("ix_news_articles_published", table_name="news_articles")
    op.drop_table("news_articles")
