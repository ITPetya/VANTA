"""Lab reports: remembered spellings and own parameters of the user

Revision ID: 0019
Revises: 0018
Create Date: 2026-11-30
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "0019"
down_revision: str | None = "0018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "lab_synonyms",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("text", sa.String(length=100), nullable=False),
        sa.Column("parameter", sa.String(length=50), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_lab_synonyms_user_id_users")
        ),
        sa.PrimaryKeyConstraint("user_id", "text", name=op.f("pk_lab_synonyms")),
    )
    op.create_table(
        "lab_custom_parameters",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("parameter", sa.String(length=50), nullable=False),
        sa.Column("label", sa.String(length=100), nullable=False),
        sa.Column("unit", sa.String(length=32), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_lab_custom_parameters_user_id_users")
        ),
        sa.PrimaryKeyConstraint("user_id", "parameter", name=op.f("pk_lab_custom_parameters")),
    )


def downgrade() -> None:
    op.drop_table("lab_custom_parameters")
    op.drop_table("lab_synonyms")
