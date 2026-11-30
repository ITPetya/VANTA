"""Calendar events, change log and snapshot state

Revision ID: 0014
Revises: 0013
Create Date: 2026-11-30
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "calendar_events",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("event_key", sa.LargeBinary(), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("all_day", sa.Boolean(), nullable=False),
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
        sa.CheckConstraint("starts_at <= ends_at", name=op.f("ck_calendar_events_span_ordered")),
        sa.ForeignKeyConstraint(
            ["user_id", "raw_item_id"],
            ["raw_items.user_id", "raw_items.id"],
            name=op.f("fk_calendar_events_user_id_raw_items"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_calendar_events_user_id_users")
        ),
        sa.PrimaryKeyConstraint("user_id", "id", name=op.f("pk_calendar_events")),
        sa.UniqueConstraint(
            "user_id", "event_key", name=op.f("uq_calendar_events_user_id_event_key")
        ),
    )
    op.create_index("ix_calendar_events_start", "calendar_events", ["user_id", "starts_at"])
    op.create_table(
        "calendar_changes",
        sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("event_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("urgent", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("detected_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "kind IN ('new', 'changed', 'deleted')", name=op.f("ck_calendar_changes_kind_known")
        ),
        sa.ForeignKeyConstraint(
            ["user_id", "event_id"],
            ["calendar_events.user_id", "calendar_events.id"],
            name=op.f("fk_calendar_changes_user_id_calendar_events"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_calendar_changes_user_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_calendar_changes")),
    )
    op.create_index("ix_calendar_changes_detected", "calendar_changes", ["user_id", "detected_at"])
    op.create_table(
        "calendar_state",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("last_generated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_calendar_state_user_id_users")
        ),
        sa.PrimaryKeyConstraint("user_id", name=op.f("pk_calendar_state")),
    )


def downgrade() -> None:
    op.drop_table("calendar_state")
    op.drop_index("ix_calendar_changes_detected", table_name="calendar_changes")
    op.drop_table("calendar_changes")
    op.drop_index("ix_calendar_events_start", table_name="calendar_events")
    op.drop_table("calendar_events")
