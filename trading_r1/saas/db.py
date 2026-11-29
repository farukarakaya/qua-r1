# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Database engine, transaction-scoped PostgreSQL RLS helpers, and quota helpers."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from trading_r1.saas.models import workspace_quota_periods, workspaces


def normalize_sqlalchemy_url(url: str) -> str:
    """Normalize PostgreSQL URLs to the ``postgresql+psycopg://`` driver."""
    if url.startswith("postgresql+psycopg://"):
        return url
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url.removeprefix("postgresql://")
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url.removeprefix("postgres://")
    return url


def create_hosted_async_engine(url: str, **kwargs: object) -> AsyncEngine:
    """Build an async SQLAlchemy engine for PostgreSQL using psycopg v3."""
    return create_async_engine(
        normalize_sqlalchemy_url(url),
        pool_pre_ping=True,
        **kwargs,
    )


def utc_now() -> datetime:
    return datetime.now(UTC)


def current_period_start(now: datetime | None = None) -> datetime:
    """UTC month boundary used for ``workspace_quota_periods.period_start``."""
    ref = (now or utc_now()).astimezone(UTC)
    return ref.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


@contextlib.asynccontextmanager
async def workspace_tx(
    engine: AsyncEngine, workspace_id: UUID | str, user_id: UUID | str | None = None
) -> AsyncIterator[AsyncConnection]:
    """Run one transaction scoped via transaction-local PostgreSQL RLS settings."""
    async with engine.begin() as conn:
        await conn.execute(
            sa.text("SELECT set_config('app.workspace_id', :wid, true)"),
            {"wid": str(workspace_id)},
        )
        if user_id is not None:
            await conn.execute(
                sa.text("SELECT set_config('app.user_id', :uid, true)"),
                {"uid": str(user_id)},
            )
        yield conn


@contextlib.asynccontextmanager
async def actor_tx(engine: AsyncEngine, user_id: UUID | str) -> AsyncIterator[AsyncConnection]:
    """Run a pre-workspace transaction scoped strictly to ``app.user_id``."""
    async with engine.begin() as conn:
        await conn.execute(
            sa.text("SELECT set_config('app.user_id', :uid, true)"),
            {"uid": str(user_id)},
        )
        yield conn


@contextlib.asynccontextmanager
async def invite_tx(
    engine: AsyncEngine, user_id: UUID | str, token_digest: str
) -> AsyncIterator[AsyncConnection]:
    """Run an invite-acceptance transaction scoped to actor and single-use token digest."""
    async with engine.begin() as conn:
        await conn.execute(
            sa.text(
                "SELECT set_config('app.user_id', :uid, true), "
                "set_config('app.invite_token_digest', :dig, true)"
            ),
            {"uid": str(user_id), "dig": token_digest},
        )
        yield conn


@contextlib.asynccontextmanager
async def identity_tx(engine: AsyncEngine) -> AsyncIterator[AsyncConnection]:
    """Run an identity upsert transaction on ``qua.users`` (no workspace scope)."""
    async with engine.begin() as conn:
        yield conn


async def ensure_and_lock_quota_period(
    conn: AsyncConnection,
    workspace_id: UUID,
    period_start: datetime,
) -> sa.RowMapping:
    """Lazily initialize the current quota period row from workspace defaults and lock it."""
    default_budget = await conn.scalar(
        sa.select(workspaces.c.default_period_budget).where(workspaces.c.id == workspace_id)
    )
    if default_budget is None:
        raise LookupError(f"workspace {workspace_id} not found")
    insert_stmt = (
        pg.insert(workspace_quota_periods)
        .values(
            workspace_id=workspace_id,
            period_start=period_start,
            budget_limit=int(default_budget),
            reserved=0,
            used=0,
        )
        .on_conflict_do_nothing(index_elements=["workspace_id", "period_start"])
    )
    await conn.execute(insert_stmt)
    row = (
        (
            await conn.execute(
                sa.select(workspace_quota_periods)
                .where(
                    workspace_quota_periods.c.workspace_id == workspace_id,
                    workspace_quota_periods.c.period_start == period_start,
                )
                .with_for_update()
            )
        )
        .mappings()
        .one()
    )
    return row
