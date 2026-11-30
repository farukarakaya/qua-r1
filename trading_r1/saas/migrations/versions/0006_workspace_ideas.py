# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Store workspace Ideas and the recipe selected for each hosted run."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0006_workspace_ideas"
down_revision = "0005_run_clarification"
branch_labels = None
depends_on = None

_TENANT_POLICY = "workspace_id = NULLIF(current_setting('app.workspace_id', true), '')::uuid"


def upgrade() -> None:
    op.create_table(
        "workspace_ideas",
        sa.Column("workspace_id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("description", sa.Text, nullable=False),
        sa.Column("instructions", sa.Text, nullable=False),
        sa.ForeignKeyConstraint(["workspace_id"], ["qua.workspaces.id"], ondelete="CASCADE"),
        schema="qua",
    )
    op.create_index(
        "uq_workspace_ideas_name",
        "workspace_ideas",
        ["workspace_id", sa.text("lower(name)")],
        unique=True,
        schema="qua",
    )
    op.execute("ALTER TABLE qua.workspace_ideas ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE qua.workspace_ideas FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY qua_workspace_ideas_scope ON qua.workspace_ideas FOR ALL "
        f"USING ({_TENANT_POLICY}) WITH CHECK ({_TENANT_POLICY})"
    )
    op.add_column("runs", sa.Column("idea_snapshot", pg.JSONB, nullable=True), schema="qua")


def downgrade() -> None:
    op.drop_column("runs", "idea_snapshot", schema="qua")
    op.drop_table("workspace_ideas", schema="qua")
