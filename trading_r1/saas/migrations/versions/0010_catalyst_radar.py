# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Add the singleton catalyst radar row."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0010_catalyst_radar"
down_revision = "0009_deterministic_bist_cache"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "catalyst_radar",
        sa.Column("id", sa.SmallInteger, primary_key=True, server_default=sa.text("1")),
        sa.Column("active_themes", pg.JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column(
            "fresh_catalysts", pg.JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")
        ),
        sa.Column("rendered_prompt", sa.Text, nullable=False, server_default=sa.text("''")),
        sa.Column("model", sa.Text),
        sa.Column("curated_at", sa.DateTime(timezone=True)),
        sa.Column("last_commit_seq", sa.BigInteger, nullable=False, server_default=sa.text("0")),
        sa.Column("last_error", sa.Text),
        sa.CheckConstraint("id = 1", name="ck_wiki_catalyst_radar_id"),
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
                EXECUTE format('GRANT SELECT ON wiki.catalyst_radar TO %I', grantee_name);
            END LOOP;
            FOR grantee_name IN
                SELECT grantee FROM information_schema.role_table_grants
                WHERE table_schema = 'wiki' AND table_name = 'entities'
                  AND privilege_type = 'UPDATE'
            LOOP
                EXECUTE format(
                    'GRANT SELECT, INSERT, UPDATE, DELETE ON wiki.catalyst_radar TO %I',
                    grantee_name
                );
            END LOOP;
        END $$
    """)


def downgrade() -> None:
    op.drop_table("catalyst_radar", schema="wiki")
