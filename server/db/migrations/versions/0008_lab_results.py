"""Lab reports: documents and confirmed values

Revision ID: 0008
Revises: 0007
Create Date: 2026-11-29
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "lab_documents",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("raw_item_id", sa.BigInteger(), nullable=True),
        sa.Column("status", sa.String(length=16), server_default="pending", nullable=False),
        sa.Column("proposal", sa.LargeBinary(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('pending', 'parsed', 'unreadable', 'confirmed')",
            name=op.f("ck_lab_documents_status_known"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id", "raw_item_id"],
            ["raw_items.user_id", "raw_items.id"],
            name=op.f("fk_lab_documents_user_id_raw_item_id_raw_items"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_lab_documents_user_id_users")
        ),
        sa.PrimaryKeyConstraint("user_id", "id", name=op.f("pk_lab_documents")),
        sa.UniqueConstraint(
            "user_id", "raw_item_id", name=op.f("uq_lab_documents_user_id_raw_item_id")
        ),
    )
    op.create_table(
        "lab_results",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("document_id", sa.Uuid(), nullable=False),
        sa.Column("parameter", sa.String(length=50), nullable=False),
        sa.Column("value", sa.Float(), nullable=False),
        sa.Column("unit", sa.String(length=32), nullable=False),
        sa.Column("reference_low", sa.Float(), nullable=True),
        sa.Column("reference_high", sa.Float(), nullable=True),
        sa.Column("collected_on", sa.Date(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "reference_low IS NULL OR reference_high IS NULL OR reference_low <= reference_high",
            name=op.f("ck_lab_results_reference_ordered"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id", "document_id"],
            ["lab_documents.user_id", "lab_documents.id"],
            name=op.f("fk_lab_results_user_id_document_id_lab_documents"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_lab_results_user_id_users")
        ),
        sa.PrimaryKeyConstraint("user_id", "document_id", "parameter", name=op.f("pk_lab_results")),
    )
    op.create_index(
        "ix_lab_results_parameter", "lab_results", ["user_id", "parameter", "collected_on"]
    )


def downgrade() -> None:
    op.drop_index("ix_lab_results_parameter", table_name="lab_results")
    op.drop_table("lab_results")
    op.drop_table("lab_documents")
