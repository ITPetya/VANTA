"""Important list: entries, suggestions, immediate alerts

Revision ID: 0026
Revises: 0025
Create Date: 2026-12-01
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "0026"
down_revision: str | None = "0025"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "important_entries",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=10), nullable=False),
        sa.Column("level", sa.String(length=10), nullable=False),
        sa.Column("payload", sa.LargeBinary(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "kind IN ('address', 'domain', 'person')",
            name=op.f("ck_important_entries_kind_known"),
        ),
        sa.CheckConstraint(
            "level IN ('immediate', 'highlight')",
            name=op.f("ck_important_entries_level_known"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_important_entries_user_id_users")
        ),
        sa.PrimaryKeyConstraint("user_id", "id", name=op.f("pk_important_entries")),
    )
    op.create_index("ix_important_entries_user", "important_entries", ["user_id"])
    op.create_table(
        "important_suggestions",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "status", sa.String(length=10), server_default=sa.text("'pending'"), nullable=False
        ),
        sa.Column("payload", sa.LargeBinary(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('pending', 'confirmed', 'dismissed')",
            name=op.f("ck_important_suggestions_status_known"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_important_suggestions_user_id_users")
        ),
        sa.PrimaryKeyConstraint("user_id", "id", name=op.f("pk_important_suggestions")),
    )
    op.create_index("ix_important_suggestions_user", "important_suggestions", ["user_id", "status"])
    op.create_table(
        "important_alerts",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("mail_id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_important_alerts_user_id_users")
        ),
        sa.PrimaryKeyConstraint("user_id", "mail_id", name=op.f("pk_important_alerts")),
    )
    op.create_index("ix_important_alerts_open", "important_alerts", ["user_id", "delivered_at"])


def downgrade() -> None:
    op.drop_table("important_alerts")
    op.drop_table("important_suggestions")
    op.drop_table("important_entries")
