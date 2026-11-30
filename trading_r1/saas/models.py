# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""SQLAlchemy schema definitions for the ``qua`` multi-tenant PostgreSQL schema."""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

from trading_r1.saas.wiki import models as wiki

metadata = sa.MetaData(schema="qua")

users = sa.Table(
    "users",
    metadata,
    sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
    sa.Column("identity_issuer", sa.Text, nullable=False),
    sa.Column("identity_subject", sa.Text, nullable=False),
    sa.Column("email", sa.Text, nullable=True),
    sa.Column("display_name", sa.Text, nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    sa.UniqueConstraint("identity_issuer", "identity_subject", name="uq_users_identity"),
)

workspaces = sa.Table(
    "workspaces",
    metadata,
    sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
    sa.Column("slug", sa.Text, nullable=False),
    sa.Column("name", sa.Text, nullable=False),
    sa.Column("state", sa.Text, nullable=False, server_default=sa.text("'active'")),
    sa.Column("default_period_budget", sa.BigInteger, nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    sa.UniqueConstraint("slug", name="uq_workspaces_slug"),
    sa.CheckConstraint("state IN ('active', 'deleting', 'deleted')", name="ck_workspaces_state"),
    sa.CheckConstraint("default_period_budget >= 0", name="ck_workspaces_budget"),
)

workspace_ideas = sa.Table(
    "workspace_ideas",
    metadata,
    sa.Column(
        "workspace_id",
        pg.UUID(as_uuid=True),
        sa.ForeignKey("qua.workspaces.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
    sa.Column("name", sa.Text, nullable=False),
    sa.Column("description", sa.Text, nullable=False),
    sa.Column("instructions", sa.Text, nullable=False),
)
sa.Index(
    "uq_workspace_ideas_name",
    workspace_ideas.c.workspace_id,
    sa.func.lower(workspace_ideas.c.name),
    unique=True,
)

memberships = sa.Table(
    "memberships",
    metadata,
    sa.Column(
        "workspace_id",
        pg.UUID(as_uuid=True),
        sa.ForeignKey("qua.workspaces.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    sa.Column(
        "user_id",
        pg.UUID(as_uuid=True),
        sa.ForeignKey("qua.users.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    sa.Column("role", sa.Text, nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
    sa.CheckConstraint("role IN ('owner', 'member')", name="ck_memberships_role"),
)
sa.Index(
    "ix_memberships_user_active",
    memberships.c.user_id,
    memberships.c.workspace_id,
    postgresql_where=sa.text("revoked_at IS NULL"),
)

workspace_invites = sa.Table(
    "workspace_invites",
    metadata,
    sa.Column(
        "workspace_id",
        pg.UUID(as_uuid=True),
        sa.ForeignKey("qua.workspaces.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
    sa.Column("token_digest", sa.Text, nullable=False),
    sa.Column("role", sa.Text, nullable=False),
    sa.Column("email_hint", sa.Text, nullable=True),
    sa.Column("created_by", pg.UUID(as_uuid=True), nullable=False),
    sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
    sa.Column(
        "consumed_by",
        pg.UUID(as_uuid=True),
        sa.ForeignKey("qua.users.id"),
        nullable=True,
    ),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.UniqueConstraint("token_digest", name="uq_workspace_invites_digest"),
    sa.CheckConstraint("role IN ('owner', 'member')", name="ck_invites_role"),
    sa.ForeignKeyConstraint(
        ["workspace_id", "created_by"],
        ["qua.memberships.workspace_id", "qua.memberships.user_id"],
        name="fk_invites_creator_membership",
    ),
)

audit_events = sa.Table(
    "audit_events",
    metadata,
    sa.Column(
        "workspace_id",
        pg.UUID(as_uuid=True),
        sa.ForeignKey("qua.workspaces.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
    sa.Column("actor_user_id", pg.UUID(as_uuid=True), sa.ForeignKey("qua.users.id"), nullable=True),
    sa.Column("action", sa.Text, nullable=False),
    sa.Column("target_type", sa.Text, nullable=False),
    sa.Column("target_id", sa.Text, nullable=False),
    sa.Column("metadata", pg.JSONB, nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
)
sa.Index(
    "ix_audit_events_ws_created",
    audit_events.c.workspace_id,
    audit_events.c.created_at.desc(),
)

workspace_quota_periods = sa.Table(
    "workspace_quota_periods",
    metadata,
    sa.Column(
        "workspace_id",
        pg.UUID(as_uuid=True),
        sa.ForeignKey("qua.workspaces.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    sa.Column("period_start", sa.DateTime(timezone=True), primary_key=True),
    sa.Column("budget_limit", sa.BigInteger, nullable=False),
    sa.Column("reserved", sa.BigInteger, nullable=False, server_default=sa.text("0")),
    sa.Column("used", sa.BigInteger, nullable=False, server_default=sa.text("0")),
    sa.CheckConstraint(
        "budget_limit >= 0 AND reserved >= 0 AND used >= 0",
        name="ck_quota_nonneg",
    ),
)

sessions = sa.Table(
    "sessions",
    metadata,
    sa.Column(
        "workspace_id",
        pg.UUID(as_uuid=True),
        sa.ForeignKey("qua.workspaces.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
    sa.Column("title", sa.Text, nullable=False),
    sa.Column("created_by", pg.UUID(as_uuid=True), nullable=False),
    sa.Column("context_version", sa.BigInteger, nullable=False, server_default=sa.text("0")),
    sa.Column("next_evidence_num", sa.BigInteger, nullable=False, server_default=sa.text("1")),
    sa.Column("compaction_summary", pg.JSONB, nullable=True),
    sa.Column("compaction_through_seq", sa.BigInteger, nullable=True),
    sa.Column("decision_checkpoint", pg.JSONB, nullable=True),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(
        ["workspace_id", "created_by"],
        ["qua.memberships.workspace_id", "qua.memberships.user_id"],
        name="fk_sessions_creator_membership",
    ),
)
sa.Index(
    "ix_sessions_ws_updated",
    sessions.c.workspace_id,
    sessions.c.updated_at.desc(),
    sessions.c.id,
)

runs = sa.Table(
    "runs",
    metadata,
    sa.Column(
        "workspace_id",
        pg.UUID(as_uuid=True),
        sa.ForeignKey("qua.workspaces.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
    sa.Column("session_id", pg.UUID(as_uuid=True), nullable=False),
    sa.Column("requested_by", pg.UUID(as_uuid=True), nullable=False),
    sa.Column("retry_of_run_id", pg.UUID(as_uuid=True), nullable=True),
    sa.Column("quota_period_start", sa.DateTime(timezone=True), nullable=False),
    sa.Column("workflow_id", sa.Text, nullable=False),
    sa.Column("status", sa.Text, nullable=False),
    sa.Column("question", sa.Text, nullable=False),
    sa.Column("mode", sa.Text, nullable=False),
    sa.Column("profile_snapshot", pg.JSONB, nullable=False),
    sa.Column("idea_snapshot", pg.JSONB(none_as_null=True), nullable=True),
    sa.Column("request_key", sa.Text, nullable=False),
    sa.Column("request_fingerprint", sa.Text, nullable=False),
    sa.Column("base_context_version", sa.BigInteger, nullable=False),
    sa.Column("session_seq", sa.BigInteger, nullable=False),
    sa.Column("reserved_amount", sa.BigInteger, nullable=False),
    sa.Column("settled_amount", sa.BigInteger, nullable=True),
    sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
    sa.Column("usage_status", sa.Text, nullable=False, server_default=sa.text("'pending'")),
    sa.Column("token_usage", pg.JSONB, nullable=True),
    sa.Column("continuation_messages", pg.JSONB, nullable=True),
    sa.Column("clarification", pg.JSONB(none_as_null=True), nullable=True),
    sa.Column("error_code", sa.Text, nullable=True),
    sa.Column("error_message", sa.Text, nullable=True),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
    sa.Column("cancel_requested_at", sa.DateTime(timezone=True), nullable=True),
    sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
    sa.UniqueConstraint("workflow_id", name="uq_runs_workflow_id"),
    sa.UniqueConstraint("workspace_id", "session_id", "id", name="uq_runs_ws_session_id"),
    sa.UniqueConstraint("workspace_id", "session_id", "session_seq", name="uq_runs_ws_session_seq"),
    sa.UniqueConstraint("workspace_id", "requested_by", "request_key", name="uq_runs_idempotency"),
    sa.CheckConstraint(
        "status IN ('queued', 'running', 'completed', 'failed', 'interrupted', 'cancelled')",
        name="ck_runs_status",
    ),
    sa.CheckConstraint(
        "usage_status IN ('pending', 'reported', 'estimated', 'unknown')",
        name="ck_runs_usage_status",
    ),
    sa.ForeignKeyConstraint(
        ["workspace_id", "session_id"],
        ["qua.sessions.workspace_id", "qua.sessions.id"],
        ondelete="CASCADE",
        name="fk_runs_session",
    ),
    sa.ForeignKeyConstraint(
        ["workspace_id", "requested_by"],
        ["qua.memberships.workspace_id", "qua.memberships.user_id"],
        name="fk_runs_membership",
    ),
    sa.ForeignKeyConstraint(
        ["workspace_id", "quota_period_start"],
        ["qua.workspace_quota_periods.workspace_id", "qua.workspace_quota_periods.period_start"],
        name="fk_runs_quota_period",
    ),
    sa.ForeignKeyConstraint(
        ["workspace_id", "session_id", "retry_of_run_id"],
        ["qua.runs.workspace_id", "qua.runs.session_id", "qua.runs.id"],
        ondelete="SET NULL (retry_of_run_id)",
        name="fk_runs_retry_parent",
    ),
)
sa.Index(
    "uq_runs_active_session",
    runs.c.workspace_id,
    runs.c.session_id,
    unique=True,
    postgresql_where=sa.text("status IN ('queued', 'running')"),
)
sa.Index("ix_runs_ws_status", runs.c.workspace_id, runs.c.status, runs.c.created_at)

run_events = sa.Table(
    "run_events",
    metadata,
    sa.Column("workspace_id", pg.UUID(as_uuid=True), primary_key=True),
    sa.Column("run_id", pg.UUID(as_uuid=True), primary_key=True),
    sa.Column("seq", sa.BigInteger, primary_key=True),
    sa.Column("kind", sa.Text, nullable=False),
    sa.Column("data", pg.JSONB, nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(
        ["workspace_id", "run_id"],
        ["qua.runs.workspace_id", "qua.runs.id"],
        ondelete="CASCADE",
        name="fk_run_events_run",
    ),
)

evidence_records = sa.Table(
    "evidence_records",
    metadata,
    sa.Column("workspace_id", pg.UUID(as_uuid=True), primary_key=True),
    sa.Column("session_id", pg.UUID(as_uuid=True), primary_key=True),
    sa.Column("evidence_id", sa.Text, primary_key=True),
    sa.Column("run_id", pg.UUID(as_uuid=True), nullable=False),
    sa.Column("tool", sa.Text, nullable=False),
    sa.Column("args", pg.JSONB, nullable=False),
    sa.Column("payload", pg.JSONB, nullable=False),
    sa.Column("output", sa.Text, nullable=False),
    sa.Column("inputs", pg.JSONB, nullable=False),
    sa.Column("provenance", pg.JSONB, nullable=False),
    sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(
        ["workspace_id", "session_id"],
        ["qua.sessions.workspace_id", "qua.sessions.id"],
        ondelete="CASCADE",
        name="fk_evidence_session",
    ),
    sa.ForeignKeyConstraint(
        ["workspace_id", "session_id", "run_id"],
        ["qua.runs.workspace_id", "qua.runs.session_id", "qua.runs.id"],
        ondelete="CASCADE",
        name="fk_evidence_run",
    ),
)

session_sources = sa.Table(
    "session_sources",
    metadata,
    sa.Column("workspace_id", pg.UUID(as_uuid=True), primary_key=True),
    sa.Column("session_id", pg.UUID(as_uuid=True), primary_key=True),
    sa.Column("source_index", sa.Integer, primary_key=True),
    sa.Column("url", sa.Text, nullable=False),
    sa.Column("title", sa.Text, nullable=False),
    sa.Column(
        "wiki_source_revision_id",
        pg.UUID(as_uuid=True),
        sa.ForeignKey(
            wiki.source_revisions.c.id, ondelete="SET NULL", name="fk_sources_wiki_revision"
        ),
    ),
    sa.Column("revision_tag", sa.Text),
    sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
    sa.Column("as_of", sa.Text, nullable=True),
    sa.Column("evidence_id", sa.Text, nullable=True),
    sa.Column("first_run_id", pg.UUID(as_uuid=True), nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(
        ["workspace_id", "session_id"],
        ["qua.sessions.workspace_id", "qua.sessions.id"],
        ondelete="CASCADE",
        name="fk_sources_session",
    ),
    sa.ForeignKeyConstraint(
        ["workspace_id", "session_id", "first_run_id"],
        ["qua.runs.workspace_id", "qua.runs.session_id", "qua.runs.id"],
        ondelete="CASCADE",
        name="fk_sources_run",
    ),
    sa.ForeignKeyConstraint(
        ["workspace_id", "session_id", "evidence_id"],
        [
            "qua.evidence_records.workspace_id",
            "qua.evidence_records.session_id",
            "qua.evidence_records.evidence_id",
        ],
        ondelete="CASCADE",
        name="fk_sources_evidence",
    ),
)
sa.Index(
    "uq_session_sources_url_rev",
    session_sources.c.workspace_id,
    session_sources.c.session_id,
    session_sources.c.url,
    sa.text("COALESCE(revision_tag, '')"),
    unique=True,
)

session_attachments = sa.Table(
    "session_attachments",
    metadata,
    sa.Column(
        "workspace_id",
        pg.UUID(as_uuid=True),
        sa.ForeignKey("qua.workspaces.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
    sa.Column("session_id", pg.UUID(as_uuid=True), nullable=True),
    sa.Column("uploaded_by", pg.UUID(as_uuid=True), nullable=False),
    sa.Column("filename", sa.Text, nullable=False),
    sa.Column("media_type", sa.Text, nullable=False),
    sa.Column("kind", sa.Text, nullable=False),
    sa.Column("size_bytes", sa.BigInteger, nullable=False),
    sa.Column("sha256", sa.Text, nullable=False),
    sa.Column("content_bytes", sa.LargeBinary, nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.CheckConstraint("kind IN ('image', 'pdf', 'text')", name="ck_attachments_kind"),
    sa.CheckConstraint("size_bytes > 0", name="ck_attachments_size"),
    sa.ForeignKeyConstraint(
        ["workspace_id", "uploaded_by"],
        ["qua.memberships.workspace_id", "qua.memberships.user_id"],
        name="fk_attachments_uploader_membership",
    ),
    sa.ForeignKeyConstraint(
        ["workspace_id", "session_id"],
        ["qua.sessions.workspace_id", "qua.sessions.id"],
        ondelete="CASCADE",
        name="fk_attachments_session",
    ),
)
sa.Index(
    "ix_session_attachments_ws_session",
    session_attachments.c.workspace_id,
    session_attachments.c.session_id,
)

run_attachments = sa.Table(
    "run_attachments",
    metadata,
    sa.Column("workspace_id", pg.UUID(as_uuid=True), primary_key=True),
    sa.Column("run_id", pg.UUID(as_uuid=True), primary_key=True),
    sa.Column("attachment_id", pg.UUID(as_uuid=True), primary_key=True),
    sa.Column("position", sa.Integer, nullable=False),
    sa.CheckConstraint("position >= 0", name="ck_run_attachments_pos"),
    sa.ForeignKeyConstraint(
        ["workspace_id", "run_id"],
        ["qua.runs.workspace_id", "qua.runs.id"],
        ondelete="CASCADE",
        name="fk_run_attachments_run",
    ),
    sa.ForeignKeyConstraint(
        ["workspace_id", "attachment_id"],
        ["qua.session_attachments.workspace_id", "qua.session_attachments.id"],
        ondelete="CASCADE",
        name="fk_run_attachments_attachment",
    ),
)
sa.Index(
    "ix_run_attachments_ws_run_pos",
    run_attachments.c.workspace_id,
    run_attachments.c.run_id,
    run_attachments.c.position,
)

reports = sa.Table(
    "reports",
    metadata,
    sa.Column("workspace_id", pg.UUID(as_uuid=True), primary_key=True),
    sa.Column("run_id", pg.UUID(as_uuid=True), primary_key=True),
    sa.Column("body_markdown", sa.Text, nullable=False),
    sa.Column("citations", pg.JSONB, nullable=False),
    sa.Column("data_summary", pg.JSONB, nullable=False),
    sa.Column("summary", pg.JSONB(none_as_null=True), nullable=True),
    sa.Column("model", sa.Text, nullable=False),
    sa.Column("mode", sa.Text, nullable=False),
    sa.Column("elapsed_s", sa.Float, nullable=True),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(
        ["workspace_id", "run_id"],
        ["qua.runs.workspace_id", "qua.runs.id"],
        ondelete="CASCADE",
        name="fk_reports_run",
    ),
)

wiki_saved_scans = sa.Table(
    "wiki_saved_scans",
    metadata,
    sa.Column(
        "workspace_id",
        pg.UUID(as_uuid=True),
        sa.ForeignKey("qua.workspaces.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
    sa.Column("name", sa.Text, nullable=False),
    sa.Column("universe_key", sa.Text, nullable=False),
    sa.Column("definition", pg.JSONB, nullable=False),
    sa.Column("created_by", pg.UUID(as_uuid=True), nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(
        ["workspace_id", "created_by"],
        ["qua.memberships.workspace_id", "qua.memberships.user_id"],
        name="fk_wiki_saved_scans_creator",
    ),
)

wiki_scan_runs = sa.Table(
    "wiki_scan_runs",
    metadata,
    sa.Column(
        "workspace_id",
        pg.UUID(as_uuid=True),
        sa.ForeignKey("qua.workspaces.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
    sa.Column("scan_id", pg.UUID(as_uuid=True), nullable=False),
    sa.Column("membership_as_of", sa.Date, nullable=False),
    sa.Column("wiki_commit_seq", sa.ForeignKey(wiki.commits.c.commit_seq), nullable=False),
    sa.Column("coverage_summary", pg.JSONB, nullable=False),
    sa.Column("results", pg.JSONB, nullable=False),
    sa.Column("created_by", pg.UUID(as_uuid=True), nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(
        ["workspace_id", "scan_id"],
        ["qua.wiki_saved_scans.workspace_id", "qua.wiki_saved_scans.id"],
        ondelete="CASCADE",
        name="fk_wiki_scan_runs_scan",
    ),
    sa.ForeignKeyConstraint(
        ["workspace_id", "created_by"],
        ["qua.memberships.workspace_id", "qua.memberships.user_id"],
        name="fk_wiki_scan_runs_creator",
    ),
)

wiki_review_checkpoints = sa.Table(
    "wiki_review_checkpoints",
    metadata,
    sa.Column("workspace_id", pg.UUID(as_uuid=True), primary_key=True),
    sa.Column("user_id", pg.UUID(as_uuid=True), primary_key=True),
    sa.Column("scope_kind", sa.Text, primary_key=True),
    sa.Column("scope_key", sa.Text, primary_key=True),
    sa.Column("last_commit_seq", sa.ForeignKey(wiki.commits.c.commit_seq), nullable=False),
    sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=False),
    sa.CheckConstraint(
        "scope_kind IN ('entity', 'universe', 'scan', 'global')",
        name="ck_wiki_review_checkpoints_scope",
    ),
    sa.ForeignKeyConstraint(
        ["workspace_id", "user_id"],
        ["qua.memberships.workspace_id", "qua.memberships.user_id"],
        ondelete="CASCADE",
        name="fk_wiki_review_checkpoints_membership",
    ),
)

wiki_workspace_notes = sa.Table(
    "wiki_workspace_notes",
    metadata,
    sa.Column(
        "workspace_id",
        pg.UUID(as_uuid=True),
        sa.ForeignKey("qua.workspaces.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
    sa.Column("entity_id", sa.ForeignKey(wiki.entities.c.id, ondelete="CASCADE"), nullable=False),
    sa.Column("section_key", sa.Text),
    sa.Column("body_markdown", sa.Text, nullable=False),
    sa.Column("source_refs", pg.JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
    sa.Column("created_by", pg.UUID(as_uuid=True), nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(
        ["workspace_id", "created_by"],
        ["qua.memberships.workspace_id", "qua.memberships.user_id"],
        name="fk_wiki_workspace_notes_creator",
    ),
)
