"""News reader: reading session fields and new event kinds (read, saved, shared)

Revision ID: 0029
Revises: 0028
Create Date: 2026-12-02
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0029"
down_revision: str | None = "0028"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CONSTRAINT = op.f("ck_news_events_event_known")


def upgrade() -> None:
    op.add_column("news_events", sa.Column("dwell_seconds", sa.Integer(), nullable=True))
    op.add_column("news_events", sa.Column("scroll_percent", sa.SmallInteger(), nullable=True))
    op.add_column("news_events", sa.Column("finished", sa.Boolean(), nullable=True))
    op.add_column("news_events", sa.Column("word_count", sa.Integer(), nullable=True))
    op.drop_constraint(CONSTRAINT, "news_events", type_="check")
    op.create_check_constraint(
        CONSTRAINT,
        "news_events",
        "event IN ('shown', 'opened', 'dismissed', 'read', 'saved', 'shared')",
    )


def downgrade() -> None:
    op.execute("DELETE FROM news_events WHERE event IN ('read', 'saved', 'shared')")
    op.drop_constraint(CONSTRAINT, "news_events", type_="check")
    op.create_check_constraint(
        CONSTRAINT, "news_events", "event IN ('shown', 'opened', 'dismissed')"
    )
    for column in ("word_count", "finished", "scroll_percent", "dwell_seconds"):
        op.drop_column("news_events", column)
