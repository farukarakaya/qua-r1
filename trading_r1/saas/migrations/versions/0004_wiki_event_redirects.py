# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Preserve news event identities after clustering."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0004_wiki_event_redirects"
down_revision = "0003_stock_wiki"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("events", sa.Column("cluster_reviewed_seq", sa.BigInteger), schema="wiki")
    op.create_table(
        "event_redirects",
        sa.Column("source_event_id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "target_event_id",
            pg.UUID(as_uuid=True),
            sa.ForeignKey("wiki.events.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.CheckConstraint("source_event_id <> target_event_id"),
        schema="wiki",
    )
    op.create_index(
        "ix_wiki_event_redirects_target",
        "event_redirects",
        ["target_event_id"],
        unique=False,
        schema="wiki",
    )
    # Copy runtime grants from the event table for already provisioned deployments.
    op.execute("""
        DO $$ DECLARE permission record; BEGIN
          FOR permission IN
            SELECT grantee, privilege_type FROM information_schema.role_table_grants
            WHERE table_schema = 'wiki' AND table_name = 'events'
              AND privilege_type IN ('SELECT', 'INSERT', 'UPDATE', 'DELETE')
          LOOP
            EXECUTE format('GRANT %s ON wiki.event_redirects TO %I',
                           permission.privilege_type, permission.grantee);
          END LOOP;
        END $$
    """)
    op.execute("""
        UPDATE wiki.source_coverage SET cursor_state = '{}'::jsonb
        WHERE provider = 'platform' AND data_family = 'news_clustering'
          AND subject_key = 'global:news'
    """)


def downgrade() -> None:
    op.drop_table("event_redirects", schema="wiki")
    op.drop_column("events", "cluster_reviewed_seq", schema="wiki")
