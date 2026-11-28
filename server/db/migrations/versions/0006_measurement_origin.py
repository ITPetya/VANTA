"""Measurements: origin (source of the value, e.g. device) is part of the key

Revision ID: 0006
Revises: 0005
Create Date: 2026-11-28
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "measurements",
        sa.Column("origin", sa.String(length=100), nullable=False, server_default="unknown"),
    )
    op.drop_constraint(op.f("pk_measurements"), "measurements", type_="primary")
    op.create_primary_key(
        op.f("pk_measurements"),
        "measurements",
        ["user_id", "source_id", "metric_type", "origin", "time"],
    )


def downgrade() -> None:
    # Several origins at the same time would violate the old key: keep one row per key.
    op.execute(
        "DELETE FROM measurements m USING measurements d"
        " WHERE m.user_id = d.user_id AND m.source_id = d.source_id"
        " AND m.metric_type = d.metric_type AND m.time = d.time AND m.origin > d.origin"
    )
    op.drop_constraint(op.f("pk_measurements"), "measurements", type_="primary")
    op.create_primary_key(
        op.f("pk_measurements"), "measurements", ["user_id", "source_id", "metric_type", "time"]
    )
    op.drop_column("measurements", "origin")
