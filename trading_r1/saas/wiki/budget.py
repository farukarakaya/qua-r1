# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Shared daily token budget accounting for platform wiki LLM tasks."""

from __future__ import annotations

from datetime import date

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg
from sqlalchemy.ext.asyncio import AsyncEngine

from trading_r1.saas.db import utc_now
from trading_r1.saas.wiki import models as db


async def reserve_platform_tokens(
    db_engine: AsyncEngine,
    day: date,
    input_tokens: int,
    budget: int,
    *,
    output_limit: int | None = None,
    context_window: int | None = None,
) -> int | None:
    """Reserve prompt and output tokens, returning the allowance for the whole request."""
    table = db.platform_llm_usage
    async with db_engine.begin() as conn:
        await conn.execute(
            pg.insert(table)
            .values(usage_date=day, budget_tokens=budget, updated_at=utc_now())
            .on_conflict_do_nothing(index_elements=[table.c.usage_date])
        )
        available = (
            await conn.execute(
                sa.select(budget - table.c.reserved_tokens - table.c.used_tokens)
                .where(table.c.usage_date == day)
                .with_for_update()
            )
        ).scalar_one()
        tokens = (
            input_tokens + output_limit
            if output_limit is not None
            else min(available, context_window if context_window is not None else available)
        )
        if not input_tokens < tokens <= available:
            return None
        await conn.execute(
            sa.update(table)
            .where(table.c.usage_date == day)
            .values(
                budget_tokens=budget,
                reserved_tokens=table.c.reserved_tokens + tokens,
                updated_at=utc_now(),
            )
        )
        return tokens


async def settle_platform_tokens(
    db_engine: AsyncEngine,
    day: date,
    reserved: int,
    used: int,
) -> None:
    """Release ``reserved`` tokens and add actual ``used`` tokens for ``day``."""
    table = db.platform_llm_usage
    async with db_engine.begin() as conn:
        await conn.execute(
            sa.update(table)
            .where(table.c.usage_date == day)
            .values(
                reserved_tokens=sa.func.greatest(0, table.c.reserved_tokens - reserved),
                used_tokens=table.c.used_tokens + used,
                updated_at=utc_now(),
            )
        )
