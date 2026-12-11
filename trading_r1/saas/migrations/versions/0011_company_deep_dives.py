# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Add versioned per-company structural deep-dive dossiers to the stock wiki."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0011_company_deep_dives"
down_revision = "0010_catalyst_radar"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "company_deep_dives",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "entity_id",
            pg.UUID(as_uuid=True),
            sa.ForeignKey("wiki.entities.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer, nullable=False, server_default=sa.text("1")),
        sa.Column("build_mode", sa.Text, nullable=False),
        sa.Column("as_of_period", sa.Text),
        sa.Column("as_of_commit_seq", sa.BigInteger, nullable=False, server_default=sa.text("0")),
        sa.Column("sections", pg.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("sources", pg.JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("model", sa.Text),
        sa.Column("verified", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("built_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_full_built_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "superseded_by",
            pg.UUID(as_uuid=True),
            sa.ForeignKey("wiki.company_deep_dives.id", ondelete="SET NULL"),
        ),
        sa.CheckConstraint("build_mode IN ('full', 'delta')", name="ck_wiki_deep_dives_mode"),
        sa.CheckConstraint("version >= 1", name="ck_wiki_deep_dives_version"),
        schema="wiki",
    )
    op.create_index(
        "uq_wiki_company_deep_dives_active",
        "company_deep_dives",
        ["entity_id"],
        unique=True,
        schema="wiki",
        postgresql_where=sa.text("superseded_by IS NULL"),
    )
    op.create_index(
        "ix_wiki_company_deep_dives_entity_ver",
        "company_deep_dives",
        ["entity_id", "version"],
        schema="wiki",
    )
    # Match the read/write split already granted on shared wiki facts.
    op.execute("""
        DO $$
        DECLARE grantee_name text;
        BEGIN
            FOR grantee_name IN
                SELECT grantee FROM information_schema.role_table_grants
                WHERE table_schema = 'wiki' AND table_name = 'entities'
                  AND privilege_type = 'SELECT'
            LOOP
                EXECUTE format(
                    'GRANT SELECT ON wiki.company_deep_dives TO %I', grantee_name
                );
            END LOOP;
            FOR grantee_name IN
                SELECT grantee FROM information_schema.role_table_grants
                WHERE table_schema = 'wiki' AND table_name = 'entities'
                  AND privilege_type = 'UPDATE'
            LOOP
                EXECUTE format(
                    'GRANT SELECT, INSERT, UPDATE, DELETE ON wiki.company_deep_dives TO %I',
                    grantee_name
                );
            END LOOP;
        END $$
    """)


def downgrade() -> None:
    op.drop_index(
        "ix_wiki_company_deep_dives_entity_ver",
        table_name="company_deep_dives",
        schema="wiki",
    )
    op.drop_index(
        "uq_wiki_company_deep_dives_active",
        table_name="company_deep_dives",
        schema="wiki",
    )
    op.drop_table("company_deep_dives", schema="wiki")
