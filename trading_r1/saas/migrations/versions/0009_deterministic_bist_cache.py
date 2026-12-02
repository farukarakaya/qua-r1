# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Replace LLM briefs, scans, and notes with the deterministic dataset cache."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0009_deterministic_bist_cache"
down_revision = "0008_wiki_brief_recovery"
branch_labels = None
depends_on = None

_TENANT_POLICY = "workspace_id = NULLIF(current_setting('app.workspace_id', true), '')::uuid"
_OVERLAYS = (
    "wiki_saved_scans",
    "wiki_scan_runs",
    "wiki_review_checkpoints",
    "wiki_workspace_notes",
)


def upgrade() -> None:
    for table in (
        "brief_provider_cooldowns",
        "brief_section_state",
        "brief_sections",
        "platform_llm_usage",
        "event_redirects",
    ):
        op.drop_table(table, schema="wiki")
    for table in (
        "wiki_scan_runs",
        "wiki_saved_scans",
        "wiki_review_checkpoints",
        "wiki_workspace_notes",
    ):
        op.drop_table(table, schema="qua")

    op.create_table(
        "dataset_cache",
        sa.Column("provider", sa.Text, primary_key=True),
        sa.Column("dataset", sa.Text, primary_key=True),
        sa.Column("canonical_key", sa.Text, primary_key=True),
        sa.Column("params_hash", sa.Text, primary_key=True),
        sa.Column("params", pg.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("payload", pg.JSONB, nullable=False),
        sa.Column("content_sha256", sa.Text, nullable=False),
        sa.Column("as_of", sa.Text),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("invalidated_at", sa.DateTime(timezone=True)),
        schema="wiki",
    )
    op.create_index(
        "ix_wiki_dataset_cache_key",
        "dataset_cache",
        ["canonical_key", "dataset"],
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
                EXECUTE format('GRANT SELECT ON wiki.dataset_cache TO %I', grantee_name);
            END LOOP;
            FOR grantee_name IN
                SELECT grantee FROM information_schema.role_table_grants
                WHERE table_schema = 'wiki' AND table_name = 'entities'
                  AND privilege_type = 'UPDATE'
            LOOP
                EXECUTE format(
                    'GRANT SELECT, INSERT, UPDATE, DELETE ON wiki.dataset_cache TO %I',
                    grantee_name
                );
            END LOOP;
        END $$
    """)


def downgrade() -> None:
    op.drop_index("ix_wiki_dataset_cache_key", table_name="dataset_cache", schema="wiki")
    op.drop_table("dataset_cache", schema="wiki")

    op.create_table(
        "platform_llm_usage",
        sa.Column("usage_date", sa.Date(), nullable=False),
        sa.Column("budget_tokens", sa.BigInteger(), nullable=False),
        sa.Column("reserved_tokens", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("used_tokens", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("reserved_tokens >= 0", name="ck_wiki_platform_llm_reserved_nonneg"),
        sa.PrimaryKeyConstraint("usage_date"),
        schema="wiki",
    )
    op.create_table(
        "brief_sections",
        sa.Column("id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("entity_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("section_key", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("body_markdown", sa.Text(), nullable=False),
        sa.Column(
            "structured_data", pg.JSONB, server_default=sa.text("'{}'::jsonb"), nullable=False
        ),
        sa.Column("citations", pg.JSONB, server_default=sa.text("'[]'::jsonb"), nullable=False),
        sa.Column(
            "input_versions", pg.JSONB, server_default=sa.text("'{}'::jsonb"), nullable=False
        ),
        sa.Column("basis_hash", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("generated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("commit_seq", sa.BigInteger(), nullable=False),
        sa.CheckConstraint(
            "section_key IN ('key_metrics', 'overview', 'latest_earnings', 'recent_developments',"
            " 'risks_and_uncertainties')",
            name="ck_wiki_brief_sections_key",
        ),
        sa.CheckConstraint(
            "status IN ('current', 'superseded', 'failed')", name="ck_wiki_brief_sections_status"
        ),
        sa.ForeignKeyConstraint(["commit_seq"], ["wiki.commits.commit_seq"]),
        sa.ForeignKeyConstraint(["entity_id"], ["wiki.entities.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("entity_id", "section_key", "version"),
        schema="wiki",
    )
    op.create_table(
        "brief_section_state",
        sa.Column("entity_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("section_key", sa.Text(), nullable=False),
        sa.Column("current_section_id", pg.UUID(as_uuid=True), nullable=True),
        sa.Column("pending_basis_hash", sa.Text(), nullable=True),
        sa.Column("pending_since", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("last_error_code", sa.Text, nullable=True),
        sa.Column("retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["current_section_id"], ["wiki.brief_sections.id"]),
        sa.ForeignKeyConstraint(["entity_id"], ["wiki.entities.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("entity_id", "section_key"),
        schema="wiki",
    )
    op.create_table(
        "brief_provider_cooldowns",
        sa.Column("profile", sa.Text(), primary_key=True),
        sa.Column("retry_at", sa.DateTime(timezone=True), nullable=False),
        schema="wiki",
    )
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
    op.create_table(
        "wiki_saved_scans",
        sa.Column("workspace_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("universe_key", sa.Text(), nullable=False),
        sa.Column("definition", pg.JSONB, nullable=False),
        sa.Column("created_by", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id", "created_by"],
            ["qua.memberships.workspace_id", "qua.memberships.user_id"],
            name="fk_wiki_saved_scans_creator",
        ),
        sa.ForeignKeyConstraint(["workspace_id"], ["qua.workspaces.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("workspace_id", "id"),
        schema="qua",
    )
    op.create_table(
        "wiki_scan_runs",
        sa.Column("workspace_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("scan_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("membership_as_of", sa.Date(), nullable=False),
        sa.Column("wiki_commit_seq", sa.BigInteger(), nullable=False),
        sa.Column("coverage_summary", pg.JSONB, nullable=False),
        sa.Column("results", pg.JSONB, nullable=False),
        sa.Column("created_by", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["wiki_commit_seq"], ["wiki.commits.commit_seq"]),
        sa.ForeignKeyConstraint(
            ["workspace_id", "created_by"],
            ["qua.memberships.workspace_id", "qua.memberships.user_id"],
            name="fk_wiki_scan_runs_creator",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "scan_id"],
            ["qua.wiki_saved_scans.workspace_id", "qua.wiki_saved_scans.id"],
            name="fk_wiki_scan_runs_scan",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(["workspace_id"], ["qua.workspaces.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("workspace_id", "id"),
        schema="qua",
    )
    op.create_table(
        "wiki_review_checkpoints",
        sa.Column("workspace_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("scope_kind", sa.Text(), nullable=False),
        sa.Column("scope_key", sa.Text(), nullable=False),
        sa.Column("last_commit_seq", sa.BigInteger(), nullable=False),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "scope_kind IN ('entity', 'universe', 'scan', 'global')",
            name="ck_wiki_review_checkpoints_scope",
        ),
        sa.ForeignKeyConstraint(["last_commit_seq"], ["wiki.commits.commit_seq"]),
        sa.ForeignKeyConstraint(
            ["workspace_id", "user_id"],
            ["qua.memberships.workspace_id", "qua.memberships.user_id"],
            name="fk_wiki_review_checkpoints_membership",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("workspace_id", "user_id", "scope_kind", "scope_key"),
        schema="qua",
    )
    op.create_table(
        "wiki_workspace_notes",
        sa.Column("workspace_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("entity_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("section_key", sa.Text(), nullable=True),
        sa.Column("body_markdown", sa.Text(), nullable=False),
        sa.Column("source_refs", pg.JSONB, server_default=sa.text("'[]'::jsonb"), nullable=False),
        sa.Column("created_by", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["entity_id"], ["wiki.entities.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["workspace_id", "created_by"],
            ["qua.memberships.workspace_id", "qua.memberships.user_id"],
            name="fk_wiki_workspace_notes_creator",
        ),
        sa.ForeignKeyConstraint(["workspace_id"], ["qua.workspaces.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("workspace_id", "id"),
        schema="qua",
    )

    for name in _OVERLAYS:
        op.execute(f"ALTER TABLE qua.{name} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE qua.{name} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant_isolation ON qua.{name} FOR ALL "
            f"USING ({_TENANT_POLICY}) WITH CHECK ({_TENANT_POLICY})"
        )
