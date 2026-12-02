"""Shared links: new event kind forwarded in news_events

Revision ID: 0030
Revises: 0029
Create Date: 2026-12-02
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0030"
down_revision: str | None = "0029"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CONSTRAINT = op.f("ck_news_events_event_known")


def upgrade() -> None:
    op.drop_constraint(CONSTRAINT, "news_events", type_="check")
    op.create_check_constraint(
        CONSTRAINT,
        "news_events",
        "event IN ('shown', 'opened', 'dismissed', 'read', 'saved', 'shared', 'forwarded')",
    )


def downgrade() -> None:
    op.execute("DELETE FROM news_events WHERE event = 'forwarded'")
    op.drop_constraint(CONSTRAINT, "news_events", type_="check")
    op.create_check_constraint(
        CONSTRAINT,
        "news_events",
        "event IN ('shown', 'opened', 'dismissed', 'read', 'saved', 'shared')",
    )
