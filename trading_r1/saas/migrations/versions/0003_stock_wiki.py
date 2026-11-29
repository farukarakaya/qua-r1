# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Create the shared stock wiki, tenant overlays, and citation revision pins."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0003_stock_wiki"
down_revision = "0002_attachments_and_delete"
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
    op.execute("CREATE SCHEMA IF NOT EXISTS wiki")
    op.create_table(
        "commit_counter",
        sa.Column("id", sa.SmallInteger(), server_default=sa.text("1"), nullable=False),
        sa.Column("next_seq", sa.BigInteger(), server_default=sa.text("1"), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_wiki_commit_counter_id"),
        sa.PrimaryKeyConstraint("id"),
        schema="wiki",
    )
    op.create_table(
        "commits",
        sa.Column("commit_seq", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("actor_kind", sa.Text(), nullable=False),
        sa.Column("provider", sa.Text(), nullable=True),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("committed_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "actor_kind IN ('on_demand', 'write_through', 'brief_writer', 'crawler',"
            " 'fetcher', 'backfill')",
            name="ck_wiki_commits_actor",
        ),
        sa.PrimaryKeyConstraint("commit_seq"),
        schema="wiki",
    )
    op.create_table(
        "entities",
        sa.Column("id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("entity_kind", sa.Text(), nullable=False),
        sa.Column("canonical_key", sa.Text(), nullable=False),
        sa.Column("exchange", sa.Text(), nullable=True),
        sa.Column("ticker", sa.Text(), nullable=True),
        sa.Column("isin", sa.Text(), nullable=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("currency", sa.Text(), nullable=True),
        sa.Column("sector", sa.Text(), nullable=True),
        sa.Column("financial_group", sa.Text(), nullable=True),
        sa.Column("metadata", pg.JSONB, server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "entity_kind IN ('company', 'instrument', 'sector', 'macro_topic', 'index')",
            name="ck_wiki_entities_kind",
        ),
        sa.CheckConstraint("financial_group IN ('XI_29', 'UFRS')", name="ck_wiki_entities_group"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("canonical_key"),
        schema="wiki",
    )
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
        sa.ForeignKeyConstraint(
            ["commit_seq"],
            ["wiki.commits.commit_seq"],
        ),
        sa.ForeignKeyConstraint(["entity_id"], ["wiki.entities.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("entity_id", "section_key", "version"),
        schema="wiki",
    )
    op.create_table(
        "entity_aliases",
        sa.Column("alias_kind", sa.Text(), nullable=False),
        sa.Column("alias_value", sa.Text(), nullable=False),
        sa.Column("entity_id", pg.UUID(as_uuid=True), nullable=False),
        sa.CheckConstraint(
            "alias_kind IN ('ticker', 'isin', 'provider_code', 'name_norm')",
            name="ck_wiki_entity_aliases_kind",
        ),
        sa.ForeignKeyConstraint(["entity_id"], ["wiki.entities.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("alias_kind", "alias_value"),
        schema="wiki",
    )
    op.create_table(
        "events",
        sa.Column("id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("event_kind", sa.Text(), nullable=False),
        sa.Column("primary_filing_key", sa.Text(), nullable=True),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("event_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "confidence",
            sa.Numeric(precision=3, scale=2),
            server_default=sa.text("1.00"),
            nullable=False,
        ),
        sa.Column(
            "grouping_tier", sa.Text(), server_default=sa.text("'deterministic'"), nullable=False
        ),
        sa.Column("commit_seq", sa.BigInteger(), nullable=False),
        sa.CheckConstraint(
            "event_kind IN ('filing', 'earnings', 'corporate_action', 'news', 'macro_release',"
            " 'price_move')",
            name="ck_wiki_events_kind",
        ),
        sa.CheckConstraint(
            "grouping_tier IN ('deterministic', 'llm_clustered')", name="ck_wiki_events_grouping"
        ),
        sa.ForeignKeyConstraint(
            ["commit_seq"],
            ["wiki.commits.commit_seq"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("primary_filing_key"),
        schema="wiki",
    )
    op.create_index(
        "ix_wiki_events_commit_seq", "events", ["commit_seq"], unique=False, schema="wiki"
    )
    op.create_index("ix_wiki_events_event_at", "events", ["event_at"], unique=False, schema="wiki")
    op.create_table(
        "source_coverage",
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("data_family", sa.Text(), nullable=False),
        sa.Column("subject_key", sa.Text(), nullable=False),
        sa.Column("scope_params", pg.JSONB, server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column("covered_from", sa.DateTime(timezone=True), nullable=True),
        sa.Column("covered_through", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_checked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_changed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_commit_seq", sa.BigInteger(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("error_code", sa.Text(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("cursor_state", pg.JSONB(none_as_null=True), nullable=True),
        sa.Column("invalidated_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("status IN ('ok', 'partial', 'error')", name="ck_wiki_coverage_status"),
        sa.ForeignKeyConstraint(
            ["last_commit_seq"],
            ["wiki.commits.commit_seq"],
        ),
        sa.PrimaryKeyConstraint("provider", "data_family", "subject_key"),
        schema="wiki",
    )
    op.create_table(
        "source_revisions",
        sa.Column("id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("source_kind", sa.Text(), nullable=False),
        sa.Column("external_id", sa.Text(), nullable=False),
        sa.Column("url", sa.Text(), nullable=True),
        sa.Column("revision_key", sa.Text(), nullable=False),
        sa.Column("content_sha256", sa.Text(), nullable=False),
        sa.Column("reuse_policy", sa.Text(), nullable=False),
        sa.Column("retention_mode", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("raw_payload", pg.JSONB(none_as_null=True), nullable=True),
        sa.Column("excerpt", sa.Text(), nullable=True),
        sa.Column("is_update", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("is_correction", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("supersedes_revision_id", pg.UUID(as_uuid=True), nullable=True),
        sa.Column("commit_seq", sa.BigInteger(), nullable=False),
        sa.CheckConstraint(
            "(retention_mode = 'full_structured' AND excerpt IS NULL) OR "
            "(retention_mode = 'metadata_excerpt' AND raw_payload IS NULL)",
            name="ck_wiki_source_revisions_retention",
        ),
        sa.CheckConstraint(
            "reuse_policy IN ('public_factual', 'licensed_shared', 'metadata_only')",
            name="ck_wiki_source_revisions_reuse",
        ),
        sa.ForeignKeyConstraint(
            ["commit_seq"],
            ["wiki.commits.commit_seq"],
        ),
        sa.ForeignKeyConstraint(
            ["supersedes_revision_id"],
            ["wiki.source_revisions.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("provider", "source_kind", "external_id", "revision_key"),
        schema="wiki",
    )
    op.create_index(
        "ix_wiki_source_revisions_commit",
        "source_revisions",
        ["commit_seq"],
        unique=False,
        schema="wiki",
    )
    op.create_index(
        "ix_wiki_source_revisions_url",
        "source_revisions",
        ["url"],
        unique=False,
        schema="wiki",
        postgresql_where=sa.text("url IS NOT NULL"),
    )
    op.create_table(
        "brief_section_state",
        sa.Column("entity_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("section_key", sa.Text(), nullable=False),
        sa.Column("current_section_id", pg.UUID(as_uuid=True), nullable=True),
        sa.Column("pending_basis_hash", sa.Text(), nullable=True),
        sa.Column("pending_since", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(
            ["current_section_id"],
            ["wiki.brief_sections.id"],
        ),
        sa.ForeignKeyConstraint(["entity_id"], ["wiki.entities.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("entity_id", "section_key"),
        schema="wiki",
    )
    op.create_table(
        "event_entities",
        sa.Column("event_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("entity_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("role", sa.Text(), server_default=sa.text("'subject'"), nullable=False),
        sa.Column(
            "confidence",
            sa.Numeric(precision=3, scale=2),
            server_default=sa.text("1.00"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["entity_id"], ["wiki.entities.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["event_id"], ["wiki.events.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("event_id", "entity_id", "role"),
        schema="wiki",
    )
    op.create_index(
        "ix_wiki_event_entities_entity",
        "event_entities",
        ["entity_id", "event_id"],
        unique=False,
        schema="wiki",
    )
    op.create_table(
        "event_sources",
        sa.Column("event_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("source_revision_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("is_primary", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("attribution", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(["event_id"], ["wiki.events.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["source_revision_id"], ["wiki.source_revisions.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("event_id", "source_revision_id"),
        schema="wiki",
    )
    op.create_table(
        "observations",
        sa.Column("id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("entity_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("metric_key", sa.Text(), nullable=False),
        sa.Column("period_type", sa.Text(), nullable=False),
        sa.Column("period_start", sa.Date(), nullable=True),
        sa.Column("period_end", sa.Date(), nullable=False),
        sa.Column("reporting_basis", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("inapplicable_reason", sa.Text(), nullable=True),
        sa.Column("value_numeric", sa.Numeric(), nullable=True),
        sa.Column("unit", sa.Text(), nullable=False),
        sa.Column("currency", sa.Text(), nullable=True),
        sa.Column("source_revision_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("derived_from", pg.JSONB(none_as_null=True), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("superseded_by", pg.UUID(as_uuid=True), nullable=True),
        sa.Column("commit_seq", sa.BigInteger(), nullable=False),
        sa.CheckConstraint(
            "(status = 'available' AND value_numeric IS NOT NULL) OR "
            "(status IN ('inapplicable', 'missing') AND value_numeric IS NULL)",
            name="ck_wiki_observations_value",
        ),
        sa.CheckConstraint(
            "period_type IN ('instant', 'quarter', 'annual', 'ttm')",
            name="ck_wiki_observations_period",
        ),
        sa.ForeignKeyConstraint(
            ["commit_seq"],
            ["wiki.commits.commit_seq"],
        ),
        sa.ForeignKeyConstraint(["entity_id"], ["wiki.entities.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["source_revision_id"],
            ["wiki.source_revisions.id"],
        ),
        sa.ForeignKeyConstraint(
            ["superseded_by"],
            ["wiki.observations.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        schema="wiki",
    )
    op.create_index(
        "ix_wiki_observations_commit", "observations", ["commit_seq"], unique=False, schema="wiki"
    )
    op.create_index(
        "ix_wiki_observations_scan",
        "observations",
        ["metric_key", "period_type", "period_end", "reporting_basis"],
        unique=False,
        schema="wiki",
        postgresql_where=sa.text("superseded_by IS NULL"),
    )
    op.create_index(
        "uq_wiki_observations_active",
        "observations",
        ["entity_id", "metric_key", "period_type", "period_end", "reporting_basis"],
        unique=True,
        schema="wiki",
        postgresql_where=sa.text("superseded_by IS NULL"),
    )
    op.create_table(
        "universe_memberships",
        sa.Column("id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("universe_entity_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("member_entity_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("effective_from", sa.Date(), nullable=False),
        sa.Column("effective_to", sa.Date(), nullable=True),
        sa.Column("source_revision_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("commit_seq", sa.BigInteger(), nullable=False),
        sa.CheckConstraint(
            "effective_to >= effective_from", name="ck_wiki_universe_memberships_dates"
        ),
        sa.ForeignKeyConstraint(
            ["commit_seq"],
            ["wiki.commits.commit_seq"],
        ),
        sa.ForeignKeyConstraint(["member_entity_id"], ["wiki.entities.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["source_revision_id"],
            ["wiki.source_revisions.id"],
        ),
        sa.ForeignKeyConstraint(["universe_entity_id"], ["wiki.entities.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        schema="wiki",
    )
    op.create_index(
        "ix_wiki_universe_active",
        "universe_memberships",
        ["universe_entity_id", "effective_from", "effective_to"],
        unique=False,
        schema="wiki",
    )

    op.execute("INSERT INTO wiki.commit_counter (id, next_seq) VALUES (1, 1)")
    op.execute(
        """
        INSERT INTO wiki.entities
            (id, entity_kind, canonical_key, exchange, ticker, name, currency,
             created_at, updated_at)
        VALUES ('997a78e3-6cf1-5658-8e62-af1d411ac977', 'index', 'XIST:XU100', 'XIST', 'XU100',
                'BIST 100', 'TRY', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
        """
    )

    op.add_column(
        "session_sources", sa.Column("wiki_source_revision_id", pg.UUID(as_uuid=True)), schema="qua"
    )
    op.add_column("session_sources", sa.Column("revision_tag", sa.Text), schema="qua")
    op.create_foreign_key(
        "fk_sources_wiki_revision",
        "session_sources",
        "source_revisions",
        ["wiki_source_revision_id"],
        ["id"],
        source_schema="qua",
        referent_schema="wiki",
        ondelete="SET NULL",
    )
    op.drop_constraint("uq_session_sources_url", "session_sources", schema="qua", type_="unique")
    op.create_index(
        "uq_session_sources_url_rev",
        "session_sources",
        ["workspace_id", "session_id", "url", sa.text("COALESCE(revision_tag, '')")],
        unique=True,
        schema="qua",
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
        sa.ForeignKeyConstraint(
            ["wiki_commit_seq"],
            ["wiki.commits.commit_seq"],
        ),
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
        sa.ForeignKeyConstraint(
            ["last_commit_seq"],
            ["wiki.commits.commit_seq"],
        ),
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


def downgrade() -> None:
    for name in reversed(_OVERLAYS):
        op.drop_table(name, schema="qua")

    op.drop_index("uq_session_sources_url_rev", table_name="session_sources", schema="qua")
    # The URL-only constraint requires at most one revision per session and URL.
    op.create_unique_constraint(
        "uq_session_sources_url",
        "session_sources",
        ["workspace_id", "session_id", "url"],
        schema="qua",
    )
    op.drop_constraint(
        "fk_sources_wiki_revision", "session_sources", schema="qua", type_="foreignkey"
    )
    op.drop_column("session_sources", "revision_tag", schema="qua")
    op.drop_column("session_sources", "wiki_source_revision_id", schema="qua")

    for name in (
        "universe_memberships",
        "observations",
        "event_sources",
        "event_entities",
        "brief_section_state",
        "source_revisions",
        "source_coverage",
        "events",
        "entity_aliases",
        "brief_sections",
        "platform_llm_usage",
        "entities",
        "commits",
        "commit_counter",
    ):
        op.drop_table(name, schema="wiki")
    op.execute("DROP SCHEMA wiki")
