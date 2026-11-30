# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Store an optional structured summary on hosted reports for verdict headers."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0007_report_summary"
down_revision = "0006_workspace_ideas"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("reports", sa.Column("summary", pg.JSONB, nullable=True), schema="qua")


def downgrade() -> None:
    op.drop_column("reports", "summary", schema="qua")
