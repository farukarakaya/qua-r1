# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Transactional sequence allocation for shared wiki mutations."""

from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncConnection

from trading_r1.saas.db import utc_now
from trading_r1.saas.wiki.models import commit_counter, commits


async def _lock_commit_counter(conn: AsyncConnection) -> int:
    return (
        await conn.execute(
            sa.select(commit_counter.c.next_seq).where(commit_counter.c.id == 1).with_for_update()
        )
    ).scalar_one()


async def allocate_commit_seq(
    conn: AsyncConnection,
    *,
    actor_kind: str,
    provider: str | None,
    summary: str,
    committed_at: datetime | None = None,
) -> int:
    """Allocate a ledger entry in the caller's transaction."""
    seq = await _lock_commit_counter(conn)
    await conn.execute(
        sa.update(commit_counter).where(commit_counter.c.id == 1).values(next_seq=seq + 1)
    )
    await conn.execute(
        sa.insert(commits).values(
            commit_seq=seq,
            actor_kind=actor_kind,
            provider=provider,
            summary=summary,
            committed_at=committed_at if committed_at is not None else utc_now(),
        )
    )
    return seq
