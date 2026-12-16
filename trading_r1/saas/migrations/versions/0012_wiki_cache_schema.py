# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Upgrade the wiki cache while retaining legacy research data."""

import sqlalchemy as sa
from alembic import op

revision = "0012_wiki_cache_schema"
down_revision = "0011_company_deep_dives"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The cache stores one observation per key. Keep older versions for recovery.
    op.execute("LOCK TABLE wiki.observations IN SHARE ROW EXCLUSIVE MODE")
    op.execute("""
        CREATE TABLE wiki.observation_history (LIKE wiki.observations INCLUDING CONSTRAINTS)
    """)
    op.execute("""
        WITH superseded AS (
            DELETE FROM wiki.observations WHERE superseded_by IS NOT NULL RETURNING *
        )
        INSERT INTO wiki.observation_history SELECT * FROM superseded
    """)
    op.drop_index("uq_wiki_observations_active", table_name="observations", schema="wiki")
    op.drop_index("ix_wiki_observations_scan", table_name="observations", schema="wiki")
    op.create_unique_constraint(
        "uq_wiki_observations_key",
        "observations",
        ["entity_id", "metric_key", "period_type", "period_end", "reporting_basis"],
        schema="wiki",
    )
    op.create_index(
        "ix_wiki_entities_ticker",
        "entities",
        ["ticker"],
        schema="wiki",
        postgresql_where=sa.text("ticker IS NOT NULL"),
    )

    # Legacy commit records remain available. New writes allocate IDs from the sequence.
    for table, column in (
        ("source_revisions", "commit_seq"),
        ("observations", "commit_seq"),
        ("events", "commit_seq"),
        ("source_coverage", "last_commit_seq"),
    ):
        op.drop_constraint(f"{table}_{column}_fkey", table, type_="foreignkey", schema="wiki")
    op.execute("CREATE SEQUENCE wiki.commit_seq")
    op.execute("""
        SELECT setval(
            'wiki.commit_seq',
            GREATEST(
                (SELECT next_seq FROM wiki.commit_counter WHERE id = 1),
                (SELECT MAX(commit_seq) + 1 FROM wiki.commits),
                1
            ),
            false
        )
    """)

    # Keep the existing wiki read/write role split, including custom worker roles.
    op.execute("""
        DO $$
        DECLARE worker_role text;
        BEGIN
            FOR worker_role IN
                SELECT grantee FROM information_schema.role_table_grants
                WHERE table_schema = 'wiki' AND table_name = 'entities'
                  AND privilege_type = 'UPDATE'
            LOOP
                EXECUTE format(
                    'GRANT USAGE, SELECT ON SEQUENCE wiki.commit_seq TO %I', worker_role
                );
            END LOOP;
        END $$
    """)


def downgrade() -> None:
    raise NotImplementedError("Restore a pre-upgrade database backup to roll back this migration.")
