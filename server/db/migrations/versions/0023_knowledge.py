"""Knowledge base: entities, mentions, merge suggestions, cross references

Revision ID: 0023
Revises: 0022
Create Date: 2026-12-01
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "0023"
down_revision: str | None = "0022"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _user_fk(table: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["user_id"], ["users.id"], name=op.f(f"fk_{table}_user_id_users")
    )


def _now() -> sa.sql.elements.TextClause:
    return sa.text("now()")


def upgrade() -> None:
    op.create_table(
        "kg_entities",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=14), nullable=False),
        sa.Column("state", sa.String(length=8), server_default="active", nullable=False),
        sa.Column("payload", sa.LargeBinary(), nullable=False),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=_now(), nullable=False),
        sa.CheckConstraint(
            "kind IN ('person', 'place', 'organization', 'topic', 'event')",
            name=op.f("ck_kg_entities_kind_known"),
        ),
        sa.CheckConstraint(
            "state IN ('active', 'muted', 'deleted')", name=op.f("ck_kg_entities_state_known")
        ),
        _user_fk("kg_entities"),
        sa.PrimaryKeyConstraint("user_id", "id", name=op.f("pk_kg_entities")),
        sa.UniqueConstraint("user_id", "id", name=op.f("uq_kg_entities_user_id_id")),
    )
    op.create_index("ix_kg_entities_user_kind", "kg_entities", ["user_id", "kind"])

    op.create_table(
        "kg_mentions",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("entity_id", sa.Uuid(), nullable=False),
        sa.Column("source_type", sa.String(length=10), nullable=False),
        sa.Column("source_id", sa.String(length=64), nullable=False),
        sa.Column("relation", sa.String(length=16), nullable=False),
        sa.Column("seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("occurs_on", sa.Date(), nullable=True),
        sa.Column("sensitivity", sa.SmallInteger(), nullable=False),
        sa.Column("payload", sa.LargeBinary(), nullable=False),
        sa.CheckConstraint(
            "source_type IN ('mail', 'news', 'calendar', 'untis')",
            name=op.f("ck_kg_mentions_source_known"),
        ),
        sa.CheckConstraint(
            "sensitivity BETWEEN 1 AND 3", name=op.f("ck_kg_mentions_sensitivity_range")
        ),
        sa.ForeignKeyConstraint(
            ["user_id", "entity_id"],
            ["kg_entities.user_id", "kg_entities.id"],
            name=op.f("fk_kg_mentions_user_id_entity_id_kg_entities"),
            ondelete="CASCADE",
        ),
        _user_fk("kg_mentions"),
        sa.PrimaryKeyConstraint("user_id", "id", name=op.f("pk_kg_mentions")),
        sa.UniqueConstraint(
            "user_id",
            "entity_id",
            "source_type",
            "source_id",
            "relation",
            name=op.f("uq_kg_mentions_user_id_entity_id_source_type_source_id_relation"),
        ),
    )
    op.create_index("ix_kg_mentions_source", "kg_mentions", ["user_id", "source_type", "source_id"])
    op.create_index("ix_kg_mentions_entity", "kg_mentions", ["user_id", "entity_id", "seen_at"])

    op.create_table(
        "kg_processed",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("source_type", sa.String(length=10), nullable=False),
        sa.Column("source_id", sa.String(length=64), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column(
            "processed_at", sa.DateTime(timezone=True), server_default=_now(), nullable=False
        ),
        _user_fk("kg_processed"),
        sa.PrimaryKeyConstraint(
            "user_id", "source_type", "source_id", "version", name=op.f("pk_kg_processed")
        ),
    )

    op.create_table(
        "kg_suggestions",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("entity_a", sa.Uuid(), nullable=False),
        sa.Column("entity_b", sa.Uuid(), nullable=False),
        sa.Column("score", sa.Float(), nullable=False),
        sa.Column("state", sa.String(length=8), server_default="open", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=_now(), nullable=False),
        sa.CheckConstraint(
            "state IN ('open', 'accepted', 'rejected')", name=op.f("ck_kg_suggestions_state_known")
        ),
        sa.CheckConstraint("score BETWEEN 0 AND 1", name=op.f("ck_kg_suggestions_score_range")),
        sa.ForeignKeyConstraint(
            ["user_id", "entity_a"],
            ["kg_entities.user_id", "kg_entities.id"],
            name=op.f("fk_kg_suggestions_user_id_entity_a_kg_entities"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id", "entity_b"],
            ["kg_entities.user_id", "kg_entities.id"],
            name=op.f("fk_kg_suggestions_user_id_entity_b_kg_entities"),
            ondelete="CASCADE",
        ),
        _user_fk("kg_suggestions"),
        sa.PrimaryKeyConstraint("user_id", "id", name=op.f("pk_kg_suggestions")),
        sa.UniqueConstraint(
            "user_id",
            "entity_a",
            "entity_b",
            name=op.f("uq_kg_suggestions_user_id_entity_a_entity_b"),
        ),
    )

    op.create_table(
        "kg_links",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("link_key", sa.LargeBinary(), nullable=False),
        sa.Column("rule", sa.String(length=24), nullable=False),
        sa.Column("payload", sa.LargeBinary(), nullable=False),
        sa.Column("expires_on", sa.Date(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=_now(), nullable=False),
        _user_fk("kg_links"),
        sa.PrimaryKeyConstraint("user_id", "id", name=op.f("pk_kg_links")),
        sa.UniqueConstraint("user_id", "link_key", name=op.f("uq_kg_links_user_id_link_key")),
    )
    op.create_index("ix_kg_links_expires", "kg_links", ["user_id", "expires_on"])

    op.create_table(
        "kg_link_entities",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("link_id", sa.Uuid(), nullable=False),
        sa.Column("entity_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id", "link_id"],
            ["kg_links.user_id", "kg_links.id"],
            name=op.f("fk_kg_link_entities_user_id_link_id_kg_links"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id", "entity_id"],
            ["kg_entities.user_id", "kg_entities.id"],
            name=op.f("fk_kg_link_entities_user_id_entity_id_kg_entities"),
            ondelete="CASCADE",
        ),
        _user_fk("kg_link_entities"),
        sa.PrimaryKeyConstraint(
            "user_id", "link_id", "entity_id", name=op.f("pk_kg_link_entities")
        ),
    )


def downgrade() -> None:
    op.drop_table("kg_link_entities")
    op.drop_index("ix_kg_links_expires", table_name="kg_links")
    op.drop_table("kg_links")
    op.drop_table("kg_suggestions")
    op.drop_table("kg_processed")
    op.drop_index("ix_kg_mentions_entity", table_name="kg_mentions")
    op.drop_index("ix_kg_mentions_source", table_name="kg_mentions")
    op.drop_table("kg_mentions")
    op.drop_index("ix_kg_entities_user_kind", table_name="kg_entities")
    op.drop_table("kg_entities")
