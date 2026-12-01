"""Push through ntfy: topics, delivery log and the push mark of important alerts

Revision ID: 0028
Revises: 0027
Create Date: 2026-12-01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0028"
down_revision: str | None = "0027"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

KINDS = ("important_mail", "timetable_change", "health_outlier", "test")
STATUSES = ("sent", "failed", "skipped_budget", "skipped_quiet", "not_configured")


def upgrade() -> None:
    op.add_column(
        "important_alerts", sa.Column("pushed_at", sa.DateTime(timezone=True), nullable=True)
    )
    # Alerts that exist already were reported locally; do not push them afterwards.
    op.execute("UPDATE important_alerts SET pushed_at = now()")
    op.create_table(
        "push_topics",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("topic", sa.String(length=64), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_push_topics_user_id_users")
        ),
        sa.PrimaryKeyConstraint("user_id", name=op.f("pk_push_topics")),
        sa.UniqueConstraint("topic", name=op.f("uq_push_topics_topic")),
    )
    op.create_table(
        "push_deliveries",
        sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("kind", sa.String(length=30), nullable=False),
        sa.Column("urgent", sa.Boolean(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.CheckConstraint(
            "kind IN ('" + "', '".join(KINDS) + "')", name=op.f("ck_push_deliveries_kind_known")
        ),
        sa.CheckConstraint(
            "status IN ('" + "', '".join(STATUSES) + "')",
            name=op.f("ck_push_deliveries_status_known"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_push_deliveries_user_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_push_deliveries")),
    )
    op.create_index("ix_push_deliveries_user_created", "push_deliveries", ["user_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_push_deliveries_user_created", table_name="push_deliveries")
    op.drop_table("push_deliveries")
    op.drop_table("push_topics")
    op.drop_column("important_alerts", "pushed_at")
