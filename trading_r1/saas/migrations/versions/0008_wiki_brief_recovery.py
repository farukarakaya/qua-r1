# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Persist wiki brief failures, retry times, and provider cooldowns."""

import sqlalchemy as sa
from alembic import op

revision = "0008_wiki_brief_recovery"
down_revision = "0007_report_summary"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("brief_section_state", sa.Column("last_error_code", sa.Text), schema="wiki")
    op.add_column(
        "brief_section_state", sa.Column("retry_at", sa.DateTime(timezone=True)), schema="wiki"
    )
    op.create_table(
        "brief_provider_cooldowns",
        sa.Column("profile", sa.Text, primary_key=True),
        sa.Column("retry_at", sa.DateTime(timezone=True), nullable=False),
        schema="wiki",
    )
    op.execute("""
        UPDATE wiki.brief_section_state
        SET last_error_code = 'legacy_failure',
            retry_at = CASE WHEN last_error IN (
                'The wiki model could not draft this section.',
                'The platform wiki token budget is exhausted.'
            ) THEN now() END
        WHERE pending_basis_hash IS NOT NULL AND last_error IS NOT NULL
    """)
    # Existing deployments may use a separate worker role. Match its current wiki grants.
    op.execute("""
        DO $$
        DECLARE grantee_name text;
        BEGIN
            FOR grantee_name IN
                SELECT grantee FROM information_schema.role_table_grants
                WHERE table_schema = 'wiki' AND table_name = 'brief_section_state'
                  AND privilege_type = 'UPDATE'
            LOOP
                EXECUTE format(
                    'GRANT SELECT, INSERT, UPDATE ON wiki.brief_provider_cooldowns TO %I',
                    grantee_name
                );
            END LOOP;
        END $$
    """)


def downgrade() -> None:
    op.drop_table("brief_provider_cooldowns", schema="wiki")
    op.drop_column("brief_section_state", "retry_at", schema="wiki")
    op.drop_column("brief_section_state", "last_error_code", schema="wiki")
