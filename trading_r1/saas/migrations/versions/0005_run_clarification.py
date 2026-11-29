# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Store a pending clarification on a hosted run."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0005_run_clarification"
down_revision = "0004_wiki_event_redirects"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("runs", sa.Column("clarification", pg.JSONB, nullable=True), schema="qua")


def downgrade() -> None:
    op.drop_column("runs", "clarification", schema="qua")
