# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Initial ``qua`` schema tables, composite constraints, and fail-closed RLS policies."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0001_initial_qua_saas"
down_revision = None
branch_labels = None
depends_on = None

_TENANT_POLICY = "workspace_id = NULLIF(current_setting('app.workspace_id', true), '')::uuid"


def upgrade() -> None:
    op.execute("CREATE SCHEMA IF NOT EXISTS qua")

    op.create_table(
        "users",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("identity_issuer", sa.Text, nullable=False),
        sa.Column("identity_subject", sa.Text, nullable=False),
        sa.Column("email", sa.Text, nullable=True),
        sa.Column("display_name", sa.Text, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("identity_issuer", "identity_subject", name="uq_users_identity"),
        schema="qua",
    )

    op.create_table(
        "workspaces",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("slug", sa.Text, nullable=False),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("state", sa.Text, nullable=False, server_default=sa.text("'active'")),
        sa.Column("default_period_budget", sa.BigInteger, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("slug", name="uq_workspaces_slug"),
        sa.CheckConstraint(
            "state IN ('active', 'deleting', 'deleted')",
            name="ck_workspaces_state",
        ),
        sa.CheckConstraint("default_period_budget >= 0", name="ck_workspaces_budget"),
        schema="qua",
    )

    op.create_table(
        "memberships",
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
        schema="qua",
    )
    op.create_index(
        "ix_memberships_user_active",
        "memberships",
        ["user_id", "workspace_id"],
        schema="qua",
        postgresql_where=sa.text("revoked_at IS NULL"),
    )

    op.create_table(
        "workspace_invites",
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
        schema="qua",
    )

    op.create_table(
        "audit_events",
        sa.Column(
            "workspace_id",
            pg.UUID(as_uuid=True),
            sa.ForeignKey("qua.workspaces.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "actor_user_id",
            pg.UUID(as_uuid=True),
            sa.ForeignKey("qua.users.id"),
            nullable=True,
        ),
        sa.Column("action", sa.Text, nullable=False),
        sa.Column("target_type", sa.Text, nullable=False),
        sa.Column("target_id", sa.Text, nullable=False),
        sa.Column("metadata", pg.JSONB, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        schema="qua",
    )
    op.create_index(
        "ix_audit_events_ws_created",
        "audit_events",
        ["workspace_id", sa.text("created_at DESC")],
        schema="qua",
    )

    op.create_table(
        "workspace_quota_periods",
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
        schema="qua",
    )

    op.create_table(
        "sessions",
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
        schema="qua",
    )
    op.create_index(
        "ix_sessions_ws_updated",
        "sessions",
        ["workspace_id", sa.text("updated_at DESC"), "id"],
        schema="qua",
    )

    op.create_table(
        "runs",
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
        sa.Column("error_code", sa.Text, nullable=True),
        sa.Column("error_message", sa.Text, nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancel_requested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("workflow_id", name="uq_runs_workflow_id"),
        sa.UniqueConstraint("workspace_id", "session_id", "id", name="uq_runs_ws_session_id"),
        sa.UniqueConstraint(
            "workspace_id", "session_id", "session_seq", name="uq_runs_ws_session_seq"
        ),
        sa.UniqueConstraint(
            "workspace_id", "requested_by", "request_key", name="uq_runs_idempotency"
        ),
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
            name="fk_runs_session",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "requested_by"],
            ["qua.memberships.workspace_id", "qua.memberships.user_id"],
            name="fk_runs_membership",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "quota_period_start"],
            [
                "qua.workspace_quota_periods.workspace_id",
                "qua.workspace_quota_periods.period_start",
            ],
            name="fk_runs_quota_period",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "session_id", "retry_of_run_id"],
            ["qua.runs.workspace_id", "qua.runs.session_id", "qua.runs.id"],
            name="fk_runs_retry_parent",
        ),
        schema="qua",
    )
    op.create_index(
        "uq_runs_active_session",
        "runs",
        ["workspace_id", "session_id"],
        unique=True,
        schema="qua",
        postgresql_where=sa.text("status IN ('queued', 'running')"),
    )
    op.create_index(
        "ix_runs_ws_status",
        "runs",
        ["workspace_id", "status", "created_at"],
        schema="qua",
    )

    op.create_table(
        "run_events",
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
        schema="qua",
    )

    op.create_table(
        "evidence_records",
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
        schema="qua",
    )

    op.create_table(
        "session_sources",
        sa.Column("workspace_id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("session_id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("source_index", sa.Integer, primary_key=True),
        sa.Column("url", sa.Text, nullable=False),
        sa.Column("title", sa.Text, nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("as_of", sa.Text, nullable=True),
        sa.Column("evidence_id", sa.Text, nullable=True),
        sa.Column("first_run_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("workspace_id", "session_id", "url", name="uq_session_sources_url"),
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
            name="fk_sources_evidence",
        ),
        schema="qua",
    )

    op.create_table(
        "reports",
        sa.Column("workspace_id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("run_id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("body_markdown", sa.Text, nullable=False),
        sa.Column("citations", pg.JSONB, nullable=False),
        sa.Column("data_summary", pg.JSONB, nullable=False),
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
        schema="qua",
    )

    # Row-level security across all workspace-owned tables (forced, fail-closed).
    for table_name in (
        "workspaces",
        "memberships",
        "workspace_invites",
        "audit_events",
        "workspace_quota_periods",
        "sessions",
        "runs",
        "run_events",
        "evidence_records",
        "session_sources",
        "reports",
    ):
        op.execute(f"ALTER TABLE qua.{table_name} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE qua.{table_name} FORCE ROW LEVEL SECURITY")

    op.execute(
        """
        CREATE POLICY qua_workspaces_select ON qua.workspaces FOR SELECT USING (
            id = NULLIF(current_setting('app.workspace_id', true), '')::uuid
            OR EXISTS (
                SELECT 1 FROM qua.memberships m
                WHERE m.workspace_id = workspaces.id
                  AND m.user_id = NULLIF(current_setting('app.user_id', true), '')::uuid
                  AND m.revoked_at IS NULL
            )
        )
        """
    )
    op.execute(
        """
        CREATE POLICY qua_workspaces_insert ON qua.workspaces FOR INSERT WITH CHECK (
            id = NULLIF(current_setting('app.workspace_id', true), '')::uuid
        )
        """
    )
    op.execute(
        """
        CREATE POLICY qua_workspaces_update ON qua.workspaces FOR UPDATE
        USING (id = NULLIF(current_setting('app.workspace_id', true), '')::uuid)
        WITH CHECK (id = NULLIF(current_setting('app.workspace_id', true), '')::uuid)
        """
    )
    op.execute(
        """
        CREATE POLICY qua_workspaces_delete ON qua.workspaces FOR DELETE
        USING (id = NULLIF(current_setting('app.workspace_id', true), '')::uuid)
        """
    )

    op.execute(
        """
        CREATE POLICY qua_memberships_select ON qua.memberships FOR SELECT USING (
            workspace_id = NULLIF(current_setting('app.workspace_id', true), '')::uuid
            OR user_id = NULLIF(current_setting('app.user_id', true), '')::uuid
        )
        """
    )
    op.execute(
        f"""
        CREATE POLICY qua_memberships_insert ON qua.memberships FOR INSERT
        WITH CHECK ({_TENANT_POLICY})
        """
    )
    op.execute(
        f"""
        CREATE POLICY qua_memberships_update ON qua.memberships FOR UPDATE
        USING ({_TENANT_POLICY}) WITH CHECK ({_TENANT_POLICY})
        """
    )
    op.execute(
        f"""
        CREATE POLICY qua_memberships_delete ON qua.memberships FOR DELETE
        USING ({_TENANT_POLICY})
        """
    )

    op.execute(
        """
        CREATE POLICY qua_invites_select ON qua.workspace_invites FOR SELECT USING (
            workspace_id = NULLIF(current_setting('app.workspace_id', true), '')::uuid
            OR token_digest = NULLIF(current_setting('app.invite_token_digest', true), '')
        )
        """
    )
    op.execute(
        f"""
        CREATE POLICY qua_invites_insert ON qua.workspace_invites FOR INSERT
        WITH CHECK ({_TENANT_POLICY})
        """
    )
    op.execute(
        f"""
        CREATE POLICY qua_invites_update ON qua.workspace_invites FOR UPDATE
        USING ({_TENANT_POLICY}) WITH CHECK ({_TENANT_POLICY})
        """
    )
    op.execute(
        f"""
        CREATE POLICY qua_invites_delete ON qua.workspace_invites FOR DELETE
        USING ({_TENANT_POLICY})
        """
    )

    for table_name in (
        "audit_events",
        "workspace_quota_periods",
        "sessions",
        "runs",
        "run_events",
        "evidence_records",
        "session_sources",
        "reports",
    ):
        op.execute(
            f"""
            CREATE POLICY qua_{table_name}_scope ON qua.{table_name} FOR ALL
            USING ({_TENANT_POLICY}) WITH CHECK ({_TENANT_POLICY})
            """
        )


def downgrade() -> None:
    for table_name in (
        "reports",
        "session_sources",
        "evidence_records",
        "run_events",
        "runs",
        "sessions",
        "workspace_quota_periods",
        "audit_events",
        "workspace_invites",
        "memberships",
        "workspaces",
        "users",
    ):
        op.drop_table(table_name, schema="qua")
