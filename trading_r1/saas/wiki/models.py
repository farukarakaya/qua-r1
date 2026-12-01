# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""SQLAlchemy schema definitions for shared stock wiki facts and briefs."""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

wiki_metadata = sa.MetaData(schema="wiki")

commit_counter = sa.Table(
    "commit_counter",
    wiki_metadata,
    sa.Column("id", sa.SmallInteger, primary_key=True, server_default=sa.text("1")),
    sa.Column("next_seq", sa.BigInteger, nullable=False, server_default=sa.text("1")),
    sa.CheckConstraint("id = 1", name="ck_wiki_commit_counter_id"),
)

commits = sa.Table(
    "commits",
    wiki_metadata,
    sa.Column("commit_seq", sa.BigInteger, primary_key=True, autoincrement=False),
    sa.Column("actor_kind", sa.Text, nullable=False),
    sa.Column("provider", sa.Text),
    sa.Column("summary", sa.Text, nullable=False),
    sa.Column("committed_at", sa.DateTime(timezone=True), nullable=False),
    sa.CheckConstraint(
        "actor_kind IN ('on_demand', 'write_through', 'brief_writer', 'crawler',"
        " 'fetcher', 'backfill')",
        name="ck_wiki_commits_actor",
    ),
)

entities = sa.Table(
    "entities",
    wiki_metadata,
    sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
    sa.Column("entity_kind", sa.Text, nullable=False),
    sa.Column("canonical_key", sa.Text, nullable=False, unique=True),
    sa.Column("exchange", sa.Text),
    sa.Column("ticker", sa.Text),
    sa.Column("isin", sa.Text),
    sa.Column("name", sa.Text, nullable=False),
    sa.Column("currency", sa.Text),
    sa.Column("sector", sa.Text),
    sa.Column("financial_group", sa.Text),
    sa.Column("metadata", pg.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    sa.CheckConstraint(
        "entity_kind IN ('company', 'instrument', 'sector', 'macro_topic', 'index')",
        name="ck_wiki_entities_kind",
    ),
    sa.CheckConstraint("financial_group IN ('XI_29', 'UFRS')", name="ck_wiki_entities_group"),
)

entity_aliases = sa.Table(
    "entity_aliases",
    wiki_metadata,
    sa.Column("alias_kind", sa.Text, primary_key=True),
    sa.Column("alias_value", sa.Text, primary_key=True),
    sa.Column("entity_id", sa.ForeignKey("wiki.entities.id", ondelete="CASCADE"), nullable=False),
    sa.CheckConstraint(
        "alias_kind IN ('ticker', 'isin', 'provider_code', 'name_norm')",
        name="ck_wiki_entity_aliases_kind",
    ),
)

source_revisions = sa.Table(
    "source_revisions",
    wiki_metadata,
    sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
    sa.Column("provider", sa.Text, nullable=False),
    sa.Column("source_kind", sa.Text, nullable=False),
    sa.Column("external_id", sa.Text, nullable=False),
    sa.Column("url", sa.Text),
    sa.Column("revision_key", sa.Text, nullable=False),
    sa.Column("content_sha256", sa.Text, nullable=False),
    sa.Column("reuse_policy", sa.Text, nullable=False),
    sa.Column("retention_mode", sa.Text, nullable=False),
    sa.Column("title", sa.Text, nullable=False),
    sa.Column("published_at", sa.DateTime(timezone=True)),
    sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("raw_payload", pg.JSONB(none_as_null=True)),
    sa.Column("excerpt", sa.Text),
    sa.Column("is_update", sa.Boolean, nullable=False, server_default=sa.false()),
    sa.Column("is_correction", sa.Boolean, nullable=False, server_default=sa.false()),
    sa.Column("supersedes_revision_id", sa.ForeignKey("wiki.source_revisions.id")),
    sa.Column("commit_seq", sa.ForeignKey("wiki.commits.commit_seq"), nullable=False),
    sa.UniqueConstraint("provider", "source_kind", "external_id", "revision_key"),
    sa.CheckConstraint(
        "reuse_policy IN ('public_factual', 'licensed_shared', 'metadata_only')",
        name="ck_wiki_source_revisions_reuse",
    ),
    sa.CheckConstraint(
        "(retention_mode = 'full_structured' AND excerpt IS NULL) OR "
        "(retention_mode = 'metadata_excerpt' AND raw_payload IS NULL)",
        name="ck_wiki_source_revisions_retention",
    ),
)
sa.Index("ix_wiki_source_revisions_commit", source_revisions.c.commit_seq)
sa.Index(
    "ix_wiki_source_revisions_url",
    source_revisions.c.url,
    postgresql_where=source_revisions.c.url.is_not(None),
)

universe_memberships = sa.Table(
    "universe_memberships",
    wiki_metadata,
    sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
    sa.Column(
        "universe_entity_id", sa.ForeignKey("wiki.entities.id", ondelete="CASCADE"), nullable=False
    ),
    sa.Column(
        "member_entity_id", sa.ForeignKey("wiki.entities.id", ondelete="CASCADE"), nullable=False
    ),
    sa.Column("effective_from", sa.Date, nullable=False),
    sa.Column("effective_to", sa.Date),
    sa.Column("source_revision_id", sa.ForeignKey("wiki.source_revisions.id"), nullable=False),
    sa.Column("commit_seq", sa.ForeignKey("wiki.commits.commit_seq"), nullable=False),
    sa.CheckConstraint("effective_to >= effective_from", name="ck_wiki_universe_memberships_dates"),
)
sa.Index(
    "ix_wiki_universe_active",
    universe_memberships.c.universe_entity_id,
    universe_memberships.c.effective_from,
    universe_memberships.c.effective_to,
)

observations = sa.Table(
    "observations",
    wiki_metadata,
    sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
    sa.Column("entity_id", sa.ForeignKey("wiki.entities.id", ondelete="CASCADE"), nullable=False),
    sa.Column("metric_key", sa.Text, nullable=False),
    sa.Column("period_type", sa.Text, nullable=False),
    sa.Column("period_start", sa.Date),
    sa.Column("period_end", sa.Date, nullable=False),
    sa.Column("reporting_basis", sa.Text, nullable=False),
    sa.Column("status", sa.Text, nullable=False),
    sa.Column("inapplicable_reason", sa.Text),
    sa.Column("value_numeric", sa.Numeric),
    sa.Column("unit", sa.Text, nullable=False),
    sa.Column("currency", sa.Text),
    sa.Column("source_revision_id", sa.ForeignKey("wiki.source_revisions.id"), nullable=False),
    sa.Column("derived_from", pg.JSONB(none_as_null=True)),
    sa.Column("published_at", sa.DateTime(timezone=True)),
    sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("superseded_by", sa.ForeignKey("wiki.observations.id")),
    sa.Column("commit_seq", sa.ForeignKey("wiki.commits.commit_seq"), nullable=False),
    sa.CheckConstraint(
        "period_type IN ('instant', 'quarter', 'annual', 'ttm')",
        name="ck_wiki_observations_period",
    ),
    sa.CheckConstraint(
        "(status = 'available' AND value_numeric IS NOT NULL) OR "
        "(status IN ('inapplicable', 'missing') AND value_numeric IS NULL)",
        name="ck_wiki_observations_value",
    ),
)
OBSERVATION_KEY = ("entity_id", "metric_key", "period_type", "period_end", "reporting_basis")
sa.Index(
    "uq_wiki_observations_active",
    *(observations.c[key] for key in OBSERVATION_KEY),
    unique=True,
    postgresql_where=observations.c.superseded_by.is_(None),
)
sa.Index("ix_wiki_observations_commit", observations.c.commit_seq)
sa.Index(
    "ix_wiki_observations_scan",
    observations.c.metric_key,
    observations.c.period_type,
    observations.c.period_end,
    observations.c.reporting_basis,
    postgresql_where=observations.c.superseded_by.is_(None),
)

events = sa.Table(
    "events",
    wiki_metadata,
    sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
    sa.Column("event_kind", sa.Text, nullable=False),
    sa.Column("primary_filing_key", sa.Text, unique=True),
    sa.Column("title", sa.Text, nullable=False),
    sa.Column("summary", sa.Text, nullable=False),
    sa.Column("event_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("confidence", sa.Numeric(3, 2), nullable=False, server_default=sa.text("1.00")),
    sa.Column("grouping_tier", sa.Text, nullable=False, server_default=sa.text("'deterministic'")),
    sa.Column("cluster_reviewed_seq", sa.BigInteger),
    sa.Column("commit_seq", sa.ForeignKey("wiki.commits.commit_seq"), nullable=False),
    sa.CheckConstraint(
        "event_kind IN ('filing', 'earnings', 'corporate_action', 'news', 'macro_release',"
        " 'price_move')",
        name="ck_wiki_events_kind",
    ),
    sa.CheckConstraint(
        "grouping_tier IN ('deterministic', 'llm_clustered')", name="ck_wiki_events_grouping"
    ),
)
sa.Index("ix_wiki_events_commit_seq", events.c.commit_seq)
sa.Index("ix_wiki_events_event_at", events.c.event_at)

event_redirects = sa.Table(
    "event_redirects",
    wiki_metadata,
    sa.Column("source_event_id", pg.UUID(as_uuid=True), primary_key=True),
    sa.Column(
        "target_event_id",
        pg.UUID(as_uuid=True),
        sa.ForeignKey("wiki.events.id", ondelete="CASCADE"),
        nullable=False,
    ),
    sa.CheckConstraint("source_event_id <> target_event_id"),
)
sa.Index("ix_wiki_event_redirects_target", event_redirects.c.target_event_id)

event_entities = sa.Table(
    "event_entities",
    wiki_metadata,
    sa.Column("event_id", sa.ForeignKey("wiki.events.id", ondelete="CASCADE"), primary_key=True),
    sa.Column("entity_id", sa.ForeignKey("wiki.entities.id", ondelete="CASCADE"), primary_key=True),
    sa.Column("role", sa.Text, primary_key=True, server_default=sa.text("'subject'")),
    sa.Column("confidence", sa.Numeric(3, 2), nullable=False, server_default=sa.text("1.00")),
)
sa.Index("ix_wiki_event_entities_entity", event_entities.c.entity_id, event_entities.c.event_id)

event_sources = sa.Table(
    "event_sources",
    wiki_metadata,
    sa.Column("event_id", sa.ForeignKey("wiki.events.id", ondelete="CASCADE"), primary_key=True),
    sa.Column(
        "source_revision_id",
        sa.ForeignKey("wiki.source_revisions.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    sa.Column("is_primary", sa.Boolean, nullable=False, server_default=sa.false()),
    sa.Column("attribution", sa.Text),
)

source_coverage = sa.Table(
    "source_coverage",
    wiki_metadata,
    sa.Column("provider", sa.Text, primary_key=True),
    sa.Column("data_family", sa.Text, primary_key=True),
    sa.Column("subject_key", sa.Text, primary_key=True),
    sa.Column("scope_params", pg.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
    sa.Column("covered_from", sa.DateTime(timezone=True)),
    sa.Column("covered_through", sa.DateTime(timezone=True)),
    sa.Column("last_checked_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("last_changed_at", sa.DateTime(timezone=True)),
    sa.Column("last_commit_seq", sa.ForeignKey("wiki.commits.commit_seq")),
    sa.Column("status", sa.Text, nullable=False),
    sa.Column("error_code", sa.Text),
    sa.Column("error_message", sa.Text),
    sa.Column("cursor_state", pg.JSONB(none_as_null=True)),
    sa.Column("invalidated_at", sa.DateTime(timezone=True)),
    sa.CheckConstraint("status IN ('ok', 'partial', 'error')", name="ck_wiki_coverage_status"),
)

brief_sections = sa.Table(
    "brief_sections",
    wiki_metadata,
    sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
    sa.Column("entity_id", sa.ForeignKey("wiki.entities.id", ondelete="CASCADE"), nullable=False),
    sa.Column("section_key", sa.Text, nullable=False),
    sa.Column("version", sa.Integer, nullable=False),
    sa.Column("status", sa.Text, nullable=False),
    sa.Column("body_markdown", sa.Text, nullable=False),
    sa.Column("structured_data", pg.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
    sa.Column("citations", pg.JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
    sa.Column("input_versions", pg.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
    sa.Column("basis_hash", sa.Text, nullable=False),
    sa.Column("model", sa.Text, nullable=False),
    sa.Column("generated_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("commit_seq", sa.ForeignKey("wiki.commits.commit_seq"), nullable=False),
    sa.UniqueConstraint("entity_id", "section_key", "version"),
    sa.CheckConstraint(
        "section_key IN ('key_metrics', 'overview', 'latest_earnings', 'recent_developments',"
        " 'risks_and_uncertainties')",
        name="ck_wiki_brief_sections_key",
    ),
    sa.CheckConstraint(
        "status IN ('current', 'superseded', 'failed')", name="ck_wiki_brief_sections_status"
    ),
)

brief_section_state = sa.Table(
    "brief_section_state",
    wiki_metadata,
    sa.Column("entity_id", sa.ForeignKey("wiki.entities.id", ondelete="CASCADE"), primary_key=True),
    sa.Column("section_key", sa.Text, primary_key=True),
    sa.Column("current_section_id", sa.ForeignKey("wiki.brief_sections.id")),
    sa.Column("pending_basis_hash", sa.Text),
    sa.Column("pending_since", sa.DateTime(timezone=True)),
    sa.Column("last_error", sa.Text),
    sa.Column("last_error_code", sa.Text),
    sa.Column("retry_at", sa.DateTime(timezone=True)),
)

brief_provider_cooldowns = sa.Table(
    "brief_provider_cooldowns",
    wiki_metadata,
    sa.Column("profile", sa.Text, primary_key=True),
    sa.Column("retry_at", sa.DateTime(timezone=True), nullable=False),
)

platform_llm_usage = sa.Table(
    "platform_llm_usage",
    wiki_metadata,
    sa.Column("usage_date", sa.Date, primary_key=True),
    sa.Column("budget_tokens", sa.BigInteger, nullable=False),
    sa.Column("reserved_tokens", sa.BigInteger, nullable=False, server_default=sa.text("0")),
    sa.Column("used_tokens", sa.BigInteger, nullable=False, server_default=sa.text("0")),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    sa.CheckConstraint("reserved_tokens >= 0", name="ck_wiki_platform_llm_reserved_nonneg"),
)
