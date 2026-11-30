"""Untis timetable lessons, change log and state

Revision ID: 0015
Revises: 0014
Create Date: 2026-11-30
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "untis_lessons",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("lesson_key", sa.LargeBinary(), nullable=False),
        sa.Column("lesson_date", sa.Date(), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("details", sa.LargeBinary(), nullable=False),
        sa.Column("raw_item_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "first_seen_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("starts_at <= ends_at", name=op.f("ck_untis_lessons_span_ordered")),
        sa.CheckConstraint(
            "status IN ('normal', 'cancelled', 'substitution', 'changed')",
            name=op.f("ck_untis_lessons_status_known"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id", "raw_item_id"],
            ["raw_items.user_id", "raw_items.id"],
            name=op.f("fk_untis_lessons_user_id_raw_items"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_untis_lessons_user_id_users")
        ),
        sa.PrimaryKeyConstraint("user_id", "id", name=op.f("pk_untis_lessons")),
        sa.UniqueConstraint(
            "user_id", "lesson_key", name=op.f("uq_untis_lessons_user_id_lesson_key")
        ),
    )
    op.create_index("ix_untis_lessons_date", "untis_lessons", ["user_id", "lesson_date"])
    op.create_table(
        "untis_changes",
        sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("lesson_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("urgent", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("detected_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("lesson_date", sa.Date(), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.CheckConstraint(
            "kind IN ('new', 'changed', 'cancelled', 'deleted')",
            name=op.f("ck_untis_changes_kind_known"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id", "lesson_id"],
            ["untis_lessons.user_id", "untis_lessons.id"],
            name=op.f("fk_untis_changes_user_id_untis_lessons"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_untis_changes_user_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_untis_changes")),
    )
    op.create_index("ix_untis_changes_detected", "untis_changes", ["user_id", "detected_at"])
    op.create_table(
        "untis_state",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("last_fetch_hash", sa.LargeBinary(), nullable=True),
        sa.Column("last_applied_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_untis_state_user_id_users")
        ),
        sa.PrimaryKeyConstraint("user_id", name=op.f("pk_untis_state")),
    )


def downgrade() -> None:
    op.drop_table("untis_state")
    op.drop_index("ix_untis_changes_detected", table_name="untis_changes")
    op.drop_table("untis_changes")
    op.drop_index("ix_untis_lessons_date", table_name="untis_lessons")
    op.drop_table("untis_lessons")
