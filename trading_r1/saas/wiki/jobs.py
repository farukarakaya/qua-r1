# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""DBOS jobs for shared wiki refreshes, brief sections, and Stage 3 feeds."""

from __future__ import annotations

import asyncio
from collections.abc import Collection
from contextlib import suppress
from datetime import datetime, timedelta
from functools import partial
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from dbos import DBOS, DBOSClient, EnqueueOptions
from dbos._error import DBOSQueueDeduplicatedError
from sqlalchemy.pool import NullPool

from trading_r1.saas.config import HostedConfig
from trading_r1.saas.db import create_hosted_async_engine, utc_now
from trading_r1.saas.wiki import models as wiki_models
from trading_r1.saas.wiki.briefs import BriefResult, BriefWriter, provider_retry_at
from trading_r1.saas.wiki.clustering import EventClusterer
from trading_r1.saas.wiki.crawler import (
    NewsCrawlSummary,
    PeriodicFetchSummary,
    crawl_news_feeds,
    run_periodic_bist_fetch,
)
from trading_r1.saas.wiki.service import (
    BACKGROUND_REFRESH_TIMEOUT_S,
    SOURCE_PROVIDERS,
    SourceRefresher,
)
from trading_r1.state import credentials

BRIEF_WORKFLOW_NAME = "qua_wiki_brief_section"
REFRESH_WORKFLOW_NAME = "qua_wiki_refresh_batch"
NEWS_CRAWL_WORKFLOW_NAME = "qua_wiki_news_crawl"
PERIODIC_FETCH_WORKFLOW_NAME = "qua_wiki_periodic_fetch"
BRIEF_RECOVERY_SCHEDULE = "qua_wiki_brief_recovery"


def _options(queue: str, entity_id: str, section: str, basis: str) -> EnqueueOptions:
    return {
        "workflow_name": BRIEF_WORKFLOW_NAME,
        "queue_name": queue,
        "deduplication_id": f"{entity_id}:{section}:{basis}",
    }


async def enqueue_brief(
    client: DBOSClient, queue: str, entity_id: UUID, section: str, basis: str
) -> None:
    entity = str(entity_id)
    with suppress(DBOSQueueDeduplicatedError):
        await client.enqueue_async(_options(queue, entity, section, basis), entity, section, basis)


async def enqueue_refresh_batch(
    client: DBOSClient, queue: str, *, symbols: Collection[str], data_family: str, dedup_key: str
) -> None:
    options: EnqueueOptions = {
        "workflow_name": REFRESH_WORKFLOW_NAME,
        "queue_name": queue,
        "deduplication_id": dedup_key,
    }
    if symbols:
        with suppress(DBOSQueueDeduplicatedError):
            await client.enqueue_async(options, sorted(set(symbols)), data_family)


def register_refresh_workflow(config: HostedConfig, client: DBOSClient | None = None) -> None:
    # Async DBOS workflows share the worker event loop and these provider limits.
    semaphores = {"istfin": asyncio.Semaphore(2), "borsapy": asyncio.Semaphore(4)}

    @DBOS.step(name="qua_wiki_refresh_sources", retries_allowed=True)
    async def refresh_sources(symbols: list[str], data_family: str) -> int:
        semaphore = semaphores[SOURCE_PROVIDERS[data_family]]
        db = create_hosted_async_engine(config.effective_worker_url(), poolclass=NullPool)
        sources = SourceRefresher(
            db,
            enqueue_brief=partial(enqueue_brief, client, config.wiki_briefs_queue)
            if client
            else None,
            enable_istfin=config.enable_istfin,
        )

        async def refresh(symbol: str) -> str | None:
            async with semaphore:
                deadline = asyncio.get_running_loop().time() + BACKGROUND_REFRESH_TIMEOUT_S
                return await sources.refresh_subject(
                    symbol, data_family, deadline, actor_kind="fetcher"
                )

        try:
            with credentials.scoped(config.provider_credentials):
                results = await asyncio.gather(
                    *(refresh(symbol) for symbol in symbols), return_exceptions=True
                )
            # Wait for every transaction to finish before disposing the engine or retrying.
            for result in results:
                if isinstance(result, BaseException):
                    raise result
            await sources.enqueue_dirty(set(symbols))
            return sum(result is None for result in results)
        finally:
            await db.dispose()

    @DBOS.workflow(name=REFRESH_WORKFLOW_NAME)
    async def refresh_workflow(symbols: list[str], data_family: str) -> int:
        return await refresh_sources(symbols, data_family)


async def _write_section(
    config: HostedConfig, entity: str, section: str, basis: str
) -> BriefResult:
    db = create_hosted_async_engine(config.effective_worker_url(), poolclass=NullPool)
    try:
        return await BriefWriter(
            db,
            wiki_model_profile=config.wiki_brief_model_profile or config.wiki_model_profile,
            platform_daily_token_budget=config.wiki_platform_daily_token_budget,
            provider_credentials=config.provider_credentials,
        ).write_section(UUID(entity), section, basis)
    finally:
        await db.dispose()


async def _recover_pending_briefs(config: HostedConfig, client: DBOSClient) -> int:
    if config.wiki_platform_daily_token_budget == 0:
        return 0
    db = create_hosted_async_engine(config.effective_worker_url(), poolclass=NullPool)
    state = wiki_models.brief_section_state
    now = utc_now()
    try:
        async with db.connect() as conn:
            profile = config.wiki_brief_model_profile or config.wiki_model_profile
            cooldown = await provider_retry_at(conn, profile)
            if cooldown is not None and cooldown > now:
                return 0
            ready = (
                await conn.execute(
                    sa.select(state.c.entity_id, state.c.section_key, state.c.pending_basis_hash)
                    .where(
                        state.c.pending_basis_hash.is_not(None),
                        sa.or_(
                            state.c.retry_at <= now,
                            sa.and_(
                                state.c.last_error_code.is_(None),
                                state.c.retry_at.is_(None),
                                state.c.pending_since <= now - timedelta(minutes=15),
                            ),
                        ),
                    )
                    .order_by(
                        sa.func.coalesce(state.c.retry_at, state.c.pending_since),
                        state.c.entity_id,
                        state.c.section_key,
                    )
                    .limit(50)
                )
            ).all()
        for row in ready:
            await enqueue_brief(client, config.wiki_briefs_queue, *row)
        return len(ready)
    finally:
        await db.dispose()


def register_brief_workflow(config: HostedConfig, client: DBOSClient) -> Any:
    @DBOS.step(name="qua_wiki_write_brief_section")
    def write_section(entity: str, section: str, basis: str) -> BriefResult:
        return asyncio.run(_write_section(config, entity, section, basis))

    @DBOS.workflow(name=BRIEF_WORKFLOW_NAME)
    def brief_workflow(entity: str, section: str, basis: str) -> str:
        result = write_section(entity, section, basis)
        if result.requeue and (pending := result.pending_basis_hash):
            with suppress(DBOSQueueDeduplicatedError):
                client.enqueue(
                    _options(config.wiki_briefs_queue, entity, section, pending),
                    entity,
                    section,
                    pending,
                )
        if result.status == "failed":
            raise RuntimeError(f"Wiki brief failed ({result.error_code or 'generation_failed'}).")
        if result.status == "deferred":
            return f"deferred:{result.error_code}"
        return result.status

    @DBOS.step(name="qua_wiki_recover_pending_briefs")
    def recover_pending() -> int:
        return asyncio.run(_recover_pending_briefs(config, client))

    @DBOS.workflow(name=BRIEF_RECOVERY_SCHEDULE)
    def recover_workflow(scheduled_time: datetime | None = None, context: Any = None) -> int:
        del scheduled_time, context
        return recover_pending()

    return recover_workflow


async def _run_news_crawl(config: HostedConfig, client: DBOSClient | None) -> NewsCrawlSummary:
    db = create_hosted_async_engine(config.effective_worker_url(), poolclass=NullPool)
    enqueue = partial(enqueue_brief, client, config.wiki_briefs_queue) if client else None
    try:
        summary = await crawl_news_feeds(
            db,
            config.wiki_news_feeds,
            enqueue_brief=enqueue,
        )
        if config.wiki_news_tier2_enabled:
            cluster = await EventClusterer(
                db,
                wiki_model_profile=config.wiki_cluster_model_profile or config.wiki_model_profile,
                platform_daily_token_budget=config.wiki_platform_daily_token_budget,
                provider_credentials=config.provider_credentials,
            ).cluster_recent()
            if cluster.affected_entities and enqueue is not None:
                await SourceRefresher(db, enqueue_brief=enqueue).enqueue_dirty(
                    set(cluster.affected_entities)
                )
        return summary
    finally:
        await db.dispose()


async def _run_periodic_fetch(
    config: HostedConfig, client: DBOSClient | None, as_of: datetime | None
) -> PeriodicFetchSummary:
    db = create_hosted_async_engine(config.effective_worker_url(), poolclass=NullPool)
    brief_hook = partial(enqueue_brief, client, config.wiki_briefs_queue) if client else None
    refresh_hook = (
        partial(enqueue_refresh_batch, client, config.wiki_refresh_queue) if client else None
    )
    try:
        with credentials.scoped(config.provider_credentials):
            return await run_periodic_bist_fetch(
                db,
                enable_istfin=config.enable_istfin,
                enqueue_brief=brief_hook,
                enqueue_refresh=refresh_hook,
                now=as_of,
            )
    finally:
        await db.dispose()


def register_crawl_workflows(
    config: HostedConfig, client: DBOSClient | None = None
) -> tuple[Any, Any]:
    @DBOS.step(name="qua_wiki_run_news_crawl", retries_allowed=True)
    def run_news_crawl_step() -> int:
        return len(asyncio.run(_run_news_crawl(config, client)).changed_commits)

    @DBOS.workflow(name=NEWS_CRAWL_WORKFLOW_NAME)
    def news_crawl_workflow(scheduled_time: datetime | None = None, context: Any = None) -> int:
        del scheduled_time, context
        return run_news_crawl_step()

    @DBOS.step(name="qua_wiki_run_periodic_fetch", retries_allowed=True)
    def run_periodic_fetch_step(scheduled_time: datetime | None = None) -> int:
        return sum(
            asyncio.run(
                _run_periodic_fetch(config, client, scheduled_time)
            ).queued_by_family.values()
        )

    @DBOS.workflow(name=PERIODIC_FETCH_WORKFLOW_NAME)
    def periodic_fetch_workflow(scheduled_time: datetime | None = None, context: Any = None) -> int:
        del context
        return run_periodic_fetch_step(scheduled_time)

    return news_crawl_workflow, periodic_fetch_workflow
