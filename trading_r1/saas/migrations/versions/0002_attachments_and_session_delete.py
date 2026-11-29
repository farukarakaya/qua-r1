# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Add session attachment storage and cascading session hard deletion."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0002_attachments_and_delete"
down_revision = "0001_initial_qua_saas"
branch_labels = None
depends_on = None

_TENANT_POLICY = "workspace_id = NULLIF(current_setting('app.workspace_id', true), '')::uuid"


def upgrade() -> None:
    op.drop_constraint("fk_runs_session", "runs", schema="qua", type_="foreignkey")
    op.create_foreign_key(
        "fk_runs_session",
        "runs",
        "sessions",
        ["workspace_id", "session_id"],
        ["workspace_id", "id"],
        source_schema="qua",
        referent_schema="qua",
        ondelete="CASCADE",
    )

    op.drop_constraint("fk_runs_retry_parent", "runs", schema="qua", type_="foreignkey")
    op.create_foreign_key(
        "fk_runs_retry_parent",
        "runs",
        "runs",
        ["workspace_id", "session_id", "retry_of_run_id"],
        ["workspace_id", "session_id", "id"],
        source_schema="qua",
        referent_schema="qua",
        ondelete="SET NULL (retry_of_run_id)",
    )

    op.drop_constraint("fk_sources_evidence", "session_sources", schema="qua", type_="foreignkey")
    op.create_foreign_key(
        "fk_sources_evidence",
        "session_sources",
        "evidence_records",
        ["workspace_id", "session_id", "evidence_id"],
        ["workspace_id", "session_id", "evidence_id"],
        source_schema="qua",
        referent_schema="qua",
        ondelete="CASCADE",
    )

    op.create_table(
        "session_attachments",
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
        schema="qua",
    )
    op.create_index(
        "ix_session_attachments_ws_session",
        "session_attachments",
        ["workspace_id", "session_id"],
        schema="qua",
    )

    op.create_table(
        "run_attachments",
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
        schema="qua",
    )
    op.create_index(
        "ix_run_attachments_ws_run_pos",
        "run_attachments",
        ["workspace_id", "run_id", "position"],
        schema="qua",
    )

    for table_name in ("session_attachments", "run_attachments"):
        op.execute(f"ALTER TABLE qua.{table_name} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE qua.{table_name} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"""
            CREATE POLICY qua_{table_name}_scope ON qua.{table_name} FOR ALL
            USING ({_TENANT_POLICY}) WITH CHECK ({_TENANT_POLICY})
            """
        )


def downgrade() -> None:
    op.drop_table("run_attachments", schema="qua")
    op.drop_table("session_attachments", schema="qua")

    op.drop_constraint("fk_sources_evidence", "session_sources", schema="qua", type_="foreignkey")
    op.create_foreign_key(
        "fk_sources_evidence",
        "session_sources",
        "evidence_records",
        ["workspace_id", "session_id", "evidence_id"],
        ["workspace_id", "session_id", "evidence_id"],
        source_schema="qua",
        referent_schema="qua",
    )

    op.drop_constraint("fk_runs_retry_parent", "runs", schema="qua", type_="foreignkey")
    op.create_foreign_key(
        "fk_runs_retry_parent",
        "runs",
        "runs",
        ["workspace_id", "session_id", "retry_of_run_id"],
        ["workspace_id", "session_id", "id"],
        source_schema="qua",
        referent_schema="qua",
    )

    op.drop_constraint("fk_runs_session", "runs", schema="qua", type_="foreignkey")
    op.create_foreign_key(
        "fk_runs_session",
        "runs",
        "sessions",
        ["workspace_id", "session_id"],
        ["workspace_id", "id"],
        source_schema="qua",
        referent_schema="qua",
    )
