"""Mail sorting: state, log, questions, rules, labels and model

Revision ID: 0021
Revises: 0020
Create Date: 2026-11-30
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "0021"
down_revision: str | None = "0020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _mail_fk(table: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["user_id", "mail_id"],
        ["mail_messages.user_id", "mail_messages.id"],
        name=op.f(f"fk_{table}_user_id_mail_id_mail_messages"),
    )


def _user_fk(table: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["user_id"], ["users.id"], name=op.f(f"fk_{table}_user_id_users")
    )


def upgrade() -> None:
    op.create_table(
        "mail_sort_state",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("account_key", sa.String(length=40), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        _user_fk("mail_sort_state"),
        sa.PrimaryKeyConstraint("user_id", "account_key", name=op.f("pk_mail_sort_state")),
    )
    op.create_table(
        "mail_sort_log",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("mail_id", sa.Uuid(), nullable=False),
        sa.Column("account_key", sa.String(length=40), nullable=False),
        sa.Column("status", sa.String(length=10), nullable=False),
        sa.Column("reason", sa.String(length=6), nullable=False),
        sa.Column("confidence", sa.SmallInteger(), nullable=False),
        sa.Column("payload", sa.LargeBinary(), nullable=False),
        sa.Column("moved_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("restored_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('pending', 'moved', 'restore', 'restored')",
            name=op.f("ck_mail_sort_log_status_known"),
        ),
        sa.CheckConstraint(
            "reason IN ('auto', 'answer')", name=op.f("ck_mail_sort_log_reason_known")
        ),
        sa.CheckConstraint(
            "confidence BETWEEN 0 AND 100", name=op.f("ck_mail_sort_log_confidence_range")
        ),
        _mail_fk("mail_sort_log"),
        _user_fk("mail_sort_log"),
        sa.PrimaryKeyConstraint("user_id", "mail_id", name=op.f("pk_mail_sort_log")),
    )
    op.create_index("ix_mail_sort_log_time", "mail_sort_log", ["user_id", "moved_at"])
    op.create_table(
        "mail_sort_questions",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("mail_id", sa.Uuid(), nullable=False),
        sa.Column("account_key", sa.String(length=40), nullable=False),
        sa.Column("status", sa.String(length=7), nullable=False),
        sa.Column("confidence", sa.SmallInteger(), nullable=False),
        sa.Column("payload", sa.LargeBinary(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("answered_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('open', 'sort', 'keep', 'expired')",
            name=op.f("ck_mail_sort_questions_status_known"),
        ),
        sa.CheckConstraint(
            "confidence BETWEEN 0 AND 100", name=op.f("ck_mail_sort_questions_confidence_range")
        ),
        _mail_fk("mail_sort_questions"),
        _user_fk("mail_sort_questions"),
        sa.PrimaryKeyConstraint("user_id", "mail_id", name=op.f("pk_mail_sort_questions")),
    )
    op.create_index(
        "ix_mail_sort_questions_status",
        "mail_sort_questions",
        ["user_id", "status", "created_at"],
    )
    op.create_table(
        "mail_sort_rules",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=6), nullable=False),
        sa.Column("verdict", sa.String(length=6), nullable=False),
        sa.Column("payload", sa.LargeBinary(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "kind IN ('sender', 'domain')", name=op.f("ck_mail_sort_rules_kind_known")
        ),
        sa.CheckConstraint(
            "verdict IN ('always', 'never')", name=op.f("ck_mail_sort_rules_verdict_known")
        ),
        _user_fk("mail_sort_rules"),
        sa.PrimaryKeyConstraint("user_id", "id", name=op.f("pk_mail_sort_rules")),
    )
    op.create_index("ix_mail_sort_rules_user", "mail_sort_rules", ["user_id"])
    op.create_table(
        "mail_sort_labels",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("mail_id", sa.Uuid(), nullable=False),
        sa.Column("is_promotional", sa.Boolean(), nullable=False),
        sa.Column("payload", sa.LargeBinary(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        _mail_fk("mail_sort_labels"),
        _user_fk("mail_sort_labels"),
        sa.PrimaryKeyConstraint("user_id", "mail_id", name=op.f("pk_mail_sort_labels")),
    )
    op.create_table(
        "mail_sort_models",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("payload", sa.LargeBinary(), nullable=False),
        sa.Column("label_count", sa.Integer(), nullable=False),
        sa.Column("trained_at", sa.DateTime(timezone=True), nullable=False),
        _user_fk("mail_sort_models"),
        sa.PrimaryKeyConstraint("user_id", name=op.f("pk_mail_sort_models")),
    )


def downgrade() -> None:
    op.drop_table("mail_sort_models")
    op.drop_table("mail_sort_labels")
    op.drop_index("ix_mail_sort_rules_user", table_name="mail_sort_rules")
    op.drop_table("mail_sort_rules")
    op.drop_index("ix_mail_sort_questions_status", table_name="mail_sort_questions")
    op.drop_table("mail_sort_questions")
    op.drop_index("ix_mail_sort_log_time", table_name="mail_sort_log")
    op.drop_table("mail_sort_log")
    op.drop_table("mail_sort_state")
