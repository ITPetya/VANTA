"""Mail: one-time tidy-up of the older inbox (jobs, folders, groups, items)

Revision ID: 0022
Revises: 0021
Create Date: 2026-11-30
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "0022"
down_revision: str | None = "0021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _user_fk(table: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["user_id"], ["users.id"], name=op.f(f"fk_{table}_user_id_users")
    )


def upgrade() -> None:
    op.create_table(
        "mail_cleanup_jobs",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("account_key", sa.String(length=40), nullable=False),
        sa.Column("status", sa.String(length=10), nullable=False),
        sa.Column("days", sa.Integer(), nullable=False),
        sa.Column("per_run", sa.Integer(), nullable=False),
        sa.Column("error", sa.String(length=300), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('running', 'done', 'cancelled')",
            name=op.f("ck_mail_cleanup_jobs_status_known"),
        ),
        sa.CheckConstraint("days BETWEEN 1 AND 1095", name=op.f("ck_mail_cleanup_jobs_days_range")),
        sa.CheckConstraint(
            "per_run BETWEEN 1 AND 5000", name=op.f("ck_mail_cleanup_jobs_per_run_range")
        ),
        _user_fk("mail_cleanup_jobs"),
        sa.PrimaryKeyConstraint("user_id", "account_key", name=op.f("pk_mail_cleanup_jobs")),
    )
    op.create_table(
        "mail_cleanup_folders",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("account_key", sa.String(length=40), nullable=False),
        sa.Column("folder", sa.String(length=100), nullable=False),
        sa.Column("uid_validity", sa.BigInteger(), nullable=False),
        sa.Column("last_uid", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("total", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("fetched", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("is_sent", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("done", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        _user_fk("mail_cleanup_folders"),
        sa.PrimaryKeyConstraint(
            "user_id", "account_key", "folder", name=op.f("pk_mail_cleanup_folders")
        ),
    )
    op.create_table(
        "mail_cleanup_groups",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("account_key", sa.String(length=40), nullable=False),
        sa.Column("payload", sa.LargeBinary(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        _user_fk("mail_cleanup_groups"),
        sa.PrimaryKeyConstraint("user_id", "id", name=op.f("pk_mail_cleanup_groups")),
    )
    op.create_table(
        "mail_cleanup_items",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("mail_id", sa.Uuid(), nullable=False),
        sa.Column("account_key", sa.String(length=40), nullable=False),
        sa.Column("status", sa.String(length=8), nullable=False),
        sa.Column("group_id", sa.Uuid(), nullable=True),
        sa.Column("confidence", sa.SmallInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("ai_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "status IN ('new', 'proposed', 'skipped', 'sort', 'keep')",
            name=op.f("ck_mail_cleanup_items_status_known"),
        ),
        sa.CheckConstraint(
            "confidence BETWEEN 0 AND 100", name=op.f("ck_mail_cleanup_items_confidence_range")
        ),
        sa.ForeignKeyConstraint(
            ["user_id", "group_id"],
            ["mail_cleanup_groups.user_id", "mail_cleanup_groups.id"],
            name=op.f("fk_mail_cleanup_items_user_id_group_id_mail_cleanup_groups"),
        ),
        _user_fk("mail_cleanup_items"),
        sa.PrimaryKeyConstraint("user_id", "mail_id", name=op.f("pk_mail_cleanup_items")),
    )
    op.create_index(
        "ix_mail_cleanup_items_status", "mail_cleanup_items", ["user_id", "account_key", "status"]
    )
    op.create_index("ix_mail_cleanup_items_group", "mail_cleanup_items", ["user_id", "group_id"])


def downgrade() -> None:
    op.drop_index("ix_mail_cleanup_items_group", table_name="mail_cleanup_items")
    op.drop_index("ix_mail_cleanup_items_status", table_name="mail_cleanup_items")
    op.drop_table("mail_cleanup_items")
    op.drop_table("mail_cleanup_groups")
    op.drop_table("mail_cleanup_folders")
    op.drop_table("mail_cleanup_jobs")
