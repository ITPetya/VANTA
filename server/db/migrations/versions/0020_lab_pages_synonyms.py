"""Lab reports: several pages per document, own parameters, remembered spellings

Revision ID: 0020
Revises: 0019
Create Date: 2026-11-30
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "0020"
down_revision: str | None = "0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("lab_results", sa.Column("label", sa.String(length=100), nullable=True))
    op.create_table(
        "lab_document_pages",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("document_id", sa.Uuid(), nullable=False),
        sa.Column("page", sa.SmallInteger(), nullable=False),
        sa.Column("raw_item_id", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("page >= 2", name=op.f("ck_lab_document_pages_page_after_first")),
        sa.ForeignKeyConstraint(
            ["user_id", "document_id"],
            ["lab_documents.user_id", "lab_documents.id"],
            name=op.f("fk_lab_document_pages_user_id_document_id_lab_documents"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id", "raw_item_id"],
            ["raw_items.user_id", "raw_items.id"],
            name=op.f("fk_lab_document_pages_user_id_raw_item_id_raw_items"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_lab_document_pages_user_id_users")
        ),
        sa.PrimaryKeyConstraint(
            "user_id", "document_id", "page", name=op.f("pk_lab_document_pages")
        ),
    )
    op.create_table(
        "lab_synonyms",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("synonym", sa.String(length=100), nullable=False),
        sa.Column("parameter", sa.String(length=50), nullable=False),
        sa.Column("label", sa.String(length=100), nullable=True),
        sa.Column("unit", sa.String(length=32), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_lab_synonyms_user_id_users")
        ),
        sa.PrimaryKeyConstraint("user_id", "synonym", name=op.f("pk_lab_synonyms")),
    )


def downgrade() -> None:
    op.drop_table("lab_synonyms")
    op.drop_table("lab_document_pages")
    op.drop_column("lab_results", "label")
