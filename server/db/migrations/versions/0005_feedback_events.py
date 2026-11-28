"""Feedback: reaction "delivered" and reaction time (seconds_to_open)

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-28
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD = "reaction IN ('opened', 'useful', 'not_useful', 'dismissed', 'ignored')"
_NEW = "reaction IN ('delivered', 'opened', 'useful', 'not_useful', 'dismissed', 'ignored')"


def upgrade() -> None:
    op.add_column("feedback", sa.Column("seconds_to_open", sa.Float(), nullable=True))
    op.create_check_constraint(
        op.f("ck_feedback_seconds_to_open_nonnegative"), "feedback", "seconds_to_open >= 0"
    )
    op.drop_constraint(op.f("ck_feedback_reaction_known"), "feedback", type_="check")
    op.create_check_constraint(op.f("ck_feedback_reaction_known"), "feedback", _NEW)


def downgrade() -> None:
    op.drop_constraint(op.f("ck_feedback_reaction_known"), "feedback", type_="check")
    op.execute("DELETE FROM feedback WHERE reaction = 'delivered'")
    op.create_check_constraint(op.f("ck_feedback_reaction_known"), "feedback", _OLD)
    op.drop_constraint(op.f("ck_feedback_seconds_to_open_nonnegative"), "feedback", type_="check")
    op.drop_column("feedback", "seconds_to_open")
