"""Mail index and folder state

Revision ID: 0013
Revises: 0012
Create Date: 2026-11-30
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "mail_messages",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("message_key", sa.LargeBinary(), nullable=False),
        sa.Column("account_key", sa.String(length=40), nullable=False),
        sa.Column("folder", sa.String(length=100), nullable=False),
        sa.Column("uid_validity", sa.BigInteger(), nullable=False),
        sa.Column("uid", sa.BigInteger(), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "has_attachments", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.Column("raw_item_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["user_id", "raw_item_id"],
            ["raw_items.user_id", "raw_items.id"],
            name=op.f("fk_mail_messages_user_id_raw_items"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_mail_messages_user_id_users")
        ),
        sa.PrimaryKeyConstraint("user_id", "id", name=op.f("pk_mail_messages")),
        sa.UniqueConstraint(
            "user_id", "message_key", name=op.f("uq_mail_messages_user_id_message_key")
        ),
    )
    op.create_index(
        "ix_mail_messages_sent", "mail_messages", ["user_id", "account_key", "sent_at"]
    )
    op.create_table(
        "mail_folder_state",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("account_key", sa.String(length=40), nullable=False),
        sa.Column("folder", sa.String(length=100), nullable=False),
        sa.Column("uid_validity", sa.BigInteger(), nullable=False),
        sa.Column("last_uid", sa.BigInteger(), nullable=False),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_mail_folder_state_user_id_users")
        ),
        sa.PrimaryKeyConstraint(
            "user_id", "account_key", "folder", name=op.f("pk_mail_folder_state")
        ),
    )


def downgrade() -> None:
    op.drop_table("mail_folder_state")
    op.drop_index("ix_mail_messages_sent", table_name="mail_messages")
    op.drop_table("mail_messages")
