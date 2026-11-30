"""Sources per user: configurations, secrets, audit trail, OAuth states

Revision ID: 0016
Revises: 0015
Create Date: 2026-11-30
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0016"
down_revision: str | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "data_sources",
        sa.Column("monitored", sa.Boolean(), server_default=sa.text("true"), nullable=False),
    )
    op.create_table(
        "source_configs",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.String(length=20), nullable=False),
        sa.Column("source_key", sa.String(length=40), nullable=False),
        sa.Column("display_name", sa.String(length=100), nullable=False),
        sa.Column("settings", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "kind IN ('mail_imap', 'untis', 'rss', 'whoop')",
            name=op.f("ck_source_configs_kind_known"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_source_configs_user_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_source_configs")),
        sa.UniqueConstraint("user_id", "id", name=op.f("uq_source_configs_user_id_id")),
        sa.UniqueConstraint(
            "user_id", "source_key", name=op.f("uq_source_configs_user_id_source_key")
        ),
    )
    op.create_table(
        "source_secrets",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("source_id", sa.BigInteger(), nullable=False),
        sa.Column("secret_blob", sa.LargeBinary(), nullable=False),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["user_id", "source_id"],
            ["source_configs.user_id", "source_configs.id"],
            name=op.f("fk_source_secrets_user_id_source_id_source_configs"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_source_secrets_user_id_users")
        ),
        sa.PrimaryKeyConstraint("user_id", "source_id", name=op.f("pk_source_secrets")),
    )
    op.create_table(
        "source_audit",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("device_id", sa.BigInteger(), nullable=True),
        sa.Column("action", sa.String(length=40), nullable=False),
        sa.Column("kind", sa.String(length=20), nullable=True),
        sa.Column("source_key", sa.String(length=40), nullable=True),
        sa.Column(
            "occurred_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_source_audit_user_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_source_audit")),
    )
    op.create_index("ix_source_audit_time", "source_audit", ["user_id", "occurred_at"])
    op.create_table(
        "oauth_states",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("state_hash", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_oauth_states_user_id_users")
        ),
        sa.PrimaryKeyConstraint("user_id", "state_hash", name=op.f("pk_oauth_states")),
    )


def downgrade() -> None:
    op.drop_table("oauth_states")
    op.drop_index("ix_source_audit_time", table_name="source_audit")
    op.drop_table("source_audit")
    op.drop_table("source_secrets")
    op.drop_table("source_configs")
    op.drop_column("data_sources", "monitored")
