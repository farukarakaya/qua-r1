# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Short-read SSE replay and live streaming over ``qua.run_events``."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from fastapi import HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncEngine

from trading_r1.saas.config import HostedConfig
from trading_r1.saas.db import workspace_tx
from trading_r1.saas.events import format_sse
from trading_r1.saas.models import memberships, run_events, runs, workspaces

_TERMINAL = frozenset({"completed", "failed", "interrupted", "cancelled"})


async def prepare_sse_cursor(
    engine: AsyncEngine,
    *,
    workspace_id: UUID,
    run_id: UUID,
    last_event_id_raw: str | None,
) -> int:
    """Validate ``Last-Event-ID`` and detect pruned event history (``410 cursor_expired``)."""
    cursor = 0
    if last_event_id_raw is not None and last_event_id_raw.strip():
        try:
            cursor = int(last_event_id_raw.strip())
        except ValueError as err:
            raise HTTPException(
                status_code=400,
                detail={"code": "invalid_cursor", "message": "Last-Event-ID must be an integer."},
            ) from err
        if cursor < 0:
            raise HTTPException(
                status_code=400,
                detail={"code": "invalid_cursor", "message": "Last-Event-ID must be >= 0."},
            )

    async with workspace_tx(engine, workspace_id) as conn:
        exists = await conn.scalar(
            sa.select(runs.c.id).where(runs.c.workspace_id == workspace_id, runs.c.id == run_id)
        )
        if exists is None:
            raise HTTPException(status_code=404, detail="Resource not found.")
        min_seq = await conn.scalar(
            sa.select(sa.func.min(run_events.c.seq)).where(
                run_events.c.workspace_id == workspace_id,
                run_events.c.run_id == run_id,
            )
        )

    if cursor > 0 and (min_seq is None or cursor + 1 < int(min_seq)):
        raise HTTPException(
            status_code=410,
            detail={
                "code": "cursor_expired",
                "message": "Requested event cursor predates retained events. Reload run snapshot.",
            },
        )
    return cursor


async def stream_run_events(
    engine: AsyncEngine,
    *,
    config: HostedConfig,
    workspace_id: UUID,
    user_id: UUID,
    run_id: UUID,
    start_cursor: int,
    request: Request | None = None,
) -> AsyncIterator[str]:
    """Stream committed events from PostgreSQL using short read transactions only."""
    cursor = start_cursor
    started = time.monotonic()
    last_ping = started
    last_auth = started

    async def _next_batch(check_auth: bool) -> tuple[bool, list[Any], Any]:
        async with workspace_tx(engine, workspace_id) as conn:
            if check_auth:
                role = await conn.scalar(
                    sa.select(memberships.c.role)
                    .select_from(
                        memberships.join(workspaces, workspaces.c.id == memberships.c.workspace_id)
                    )
                    .where(
                        memberships.c.workspace_id == workspace_id,
                        memberships.c.user_id == user_id,
                        memberships.c.revoked_at.is_(None),
                        workspaces.c.state == "active",
                    )
                )
                if role is None:
                    return False, [], None
            status = await conn.scalar(
                sa.select(runs.c.status).where(
                    runs.c.workspace_id == workspace_id,
                    runs.c.id == run_id,
                )
            )
            rows = (
                await conn.execute(
                    sa.select(run_events.c.seq, run_events.c.kind, run_events.c.data)
                    .where(
                        run_events.c.workspace_id == workspace_id,
                        run_events.c.run_id == run_id,
                        run_events.c.seq > cursor,
                    )
                    .order_by(run_events.c.seq.asc())
                    .limit(100)
                )
            ).all()
            return True, list(rows), status

    while True:
        now = time.monotonic()
        if now - started >= config.sse_max_stream_s:
            break
        if request is not None and await request.is_disconnected():
            break

        check_auth = now - last_auth >= config.sse_membership_check_s
        if check_auth:
            last_auth = now

        authorized, rows, status = await _next_batch(check_auth)
        if not authorized:
            break

        if rows:
            saw_done = False
            for seq, kind, data in rows:
                cursor = int(seq)
                yield format_sse(cursor, str(kind), dict(data))
                if kind == "done" and data.get("status") in _TERMINAL:
                    saw_done = True
            last_ping = time.monotonic()
            if saw_done:
                break
            continue

        if status is None or str(status) in _TERMINAL:
            break

        if now - last_ping >= config.sse_heartbeat_s:
            last_ping = now
            yield ": ping\n\n"

        await asyncio.sleep(config.sse_poll_s)
