# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""DBOS jobs for shared wiki refreshes and Stage 3 feeds."""

from __future__ import annotations

import asyncio
from collections.abc import Collection
from contextlib import suppress
from datetime import datetime
from functools import partial
from typing import Any

from dbos import DBOS, DBOSClient, EnqueueOptions
from dbos._error import DBOSQueueDeduplicatedError
from sqlalchemy.pool import NullPool

from trading_r1.saas.config import HostedConfig
from trading_r1.saas.db import create_hosted_async_engine, normalize_sqlalchemy_url, utc_now
from trading_r1.saas.wiki import adapters, query
from trading_r1.saas.wiki.crawler import (
    NewsCrawlSummary,
    PeriodicFetchSummary,
    crawl_news_feeds,
    run_periodic_bist_fetch,
)
from trading_r1.saas.wiki.deep_dives import (
    CompanyDeepDiveBuilder,
    DeepDiveBuildResult,
    DeepDiveMode,
    decide_deep_dive_mode,
)
from trading_r1.saas.wiki.radar import CatalystRadarCurator, RadarResult
from trading_r1.saas.wiki.service import (
    BACKGROUND_REFRESH_TIMEOUT_S,
    SourceRefresher,
)
from trading_r1.state import credentials

REFRESH_WORKFLOW_NAME = "qua_wiki_refresh_batch"
NEWS_CRAWL_WORKFLOW_NAME = "qua_wiki_news_crawl"
PERIODIC_FETCH_WORKFLOW_NAME = "qua_wiki_periodic_fetch"
RADAR_WORKFLOW_NAME = "qua_wiki_catalyst_radar"
DEEP_DIVE_WORKFLOW_NAME = "qua_wiki_deep_dive_build"
DEEP_DIVE_SWEEP_WORKFLOW_NAME = "qua_wiki_deep_dive_sweep"


def create_wiki_client(config: HostedConfig) -> DBOSClient:
    return DBOSClient(
        system_database_url=normalize_sqlalchemy_url(config.effective_worker_url()),
        application_name="qua-saas",
        lazy=True,
        retry_connection_errors=False,
    )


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


def register_refresh_workflow(config: HostedConfig) -> None:
    borsapy_semaphore = asyncio.Semaphore(4)

    @DBOS.step(name="qua_wiki_refresh_sources", retries_allowed=True)
    async def refresh_sources(symbols: list[str], data_family: str) -> int:
        # Honor the cutover even for work queued by an older worker.
        if data_family in {"kap_disclosures", "daily_ratios"}:
            return 0
        db = create_hosted_async_engine(config.effective_worker_url(), poolclass=NullPool)
        sources = SourceRefresher(db, enable_kap=False)

        async def refresh(symbol: str) -> str | None:
            async with borsapy_semaphore:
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
            return sum(result is None for result in results)
        finally:
            await db.dispose()

    @DBOS.workflow(name=REFRESH_WORKFLOW_NAME)
    async def refresh_workflow(symbols: list[str], data_family: str) -> int:
        return await refresh_sources(symbols, data_family)


async def _run_news_crawl(config: HostedConfig) -> NewsCrawlSummary:
    db = create_hosted_async_engine(config.effective_worker_url(), poolclass=NullPool)
    try:
        return await crawl_news_feeds(db, config.wiki_news_feeds)
    finally:
        await db.dispose()


async def _run_periodic_fetch(
    config: HostedConfig, client: DBOSClient | None, as_of: datetime | None
) -> PeriodicFetchSummary:
    db = create_hosted_async_engine(config.effective_worker_url(), poolclass=NullPool)
    refresh_hook = (
        partial(enqueue_refresh_batch, client, config.wiki_refresh_queue) if client else None
    )
    try:
        with credentials.scoped(config.provider_credentials):
            return await run_periodic_bist_fetch(
                db,
                extra_symbols=config.wiki_deep_dive_symbols
                if config.wiki_deep_dive_enabled
                else (),
                enqueue_refresh=refresh_hook,
                now=as_of,
            )
    finally:
        await db.dispose()


async def _run_catalyst_radar(config: HostedConfig) -> RadarResult:
    db = create_hosted_async_engine(config.effective_worker_url(), poolclass=NullPool)
    try:
        with credentials.scoped(config.provider_credentials):
            return await CatalystRadarCurator(
                db,
                model_profile=config.wiki_radar_model_profile or config.wiki_model_profile,
                provider_credentials=config.provider_credentials,
            ).curate()
    finally:
        await db.dispose()


async def enqueue_deep_dive(
    client: DBOSClient,
    queue: str,
    *,
    symbol: str,
    mode: DeepDiveMode | None = None,
    dedup_key: str,
) -> None:
    options: EnqueueOptions = {
        "workflow_name": DEEP_DIVE_WORKFLOW_NAME,
        "queue_name": queue,
        "deduplication_id": dedup_key,
    }
    await client.enqueue_async(options, adapters.bist_key(symbol), mode)


async def _run_deep_dive_build(
    config: HostedConfig, symbol: str, force_mode: DeepDiveMode | None = None
) -> DeepDiveBuildResult:
    db = create_hosted_async_engine(config.effective_worker_url(), poolclass=NullPool)
    try:
        return await CompanyDeepDiveBuilder(
            db,
            model_profile=config.wiki_deep_dive_model_profile or config.model_profile,
            reader_profile=config.reader_profile,
            enable_kap=False,
            allowed_tools=config.allowed_tools,
            provider_credentials=config.provider_credentials,
            full_rebuild_days=config.wiki_deep_dive_full_rebuild_days,
        ).build(symbol, force_mode=force_mode)
    finally:
        await db.dispose()


async def run_deep_dive_sweep(
    config: HostedConfig, client: DBOSClient | None, as_of: datetime | None = None
) -> int:
    if not config.wiki_deep_dive_enabled or not config.wiki_deep_dive_symbols or client is None:
        return 0
    now = as_of or utc_now()
    db = create_hosted_async_engine(config.effective_worker_url(), poolclass=NullPool)
    queued = 0
    try:
        for raw_symbol in config.wiki_deep_dive_symbols:
            key = adapters.bist_key(raw_symbol)
            async with db.connect() as conn:
                _, entity = await query.resolve_entity_key(conn, key)
                if entity is None:
                    mode: DeepDiveMode | None = "full"
                    seq = 0
                else:
                    entity_id = entity["id"]
                    current = await query.read_active_deep_dive(conn, entity_id)
                    seq = await query.latest_entity_commit_seq(conn, entity_id)
                    after_seq = int(current["as_of_commit_seq"]) if current else 0
                    new_events = await query.read_build_events(
                        conn, entity_id, after_commit_seq=after_seq, through_commit_seq=seq
                    )
                    mode = decide_deep_dive_mode(
                        current,
                        new_events,
                        now=now,
                        full_rebuild_days=config.wiki_deep_dive_full_rebuild_days,
                    )
            if mode is None:
                continue
            with suppress(DBOSQueueDeduplicatedError):
                await enqueue_deep_dive(
                    client,
                    config.wiki_deep_dive_queue,
                    symbol=key,
                    mode=mode,
                    dedup_key=f"deep-dive:{key}:{mode}:{seq}",
                )
                queued += 1
        return queued
    finally:
        await db.dispose()


def register_deep_dive_workflows(
    config: HostedConfig, client: DBOSClient | None = None
) -> tuple[Any, Any]:
    @DBOS.step(name="qua_wiki_run_deep_dive_build", retries_allowed=True)
    def run_build_step(symbol: str, force_mode: DeepDiveMode | None = None) -> str:
        result = asyncio.run(_run_deep_dive_build(config, symbol, force_mode))
        if result.status == "failed":
            raise RuntimeError(result.error or f"Deep-dive build failed for {symbol}.")
        return result.status

    @DBOS.workflow(name=DEEP_DIVE_WORKFLOW_NAME)
    def deep_dive_build_workflow(symbol: str, force_mode: DeepDiveMode | None = None) -> str:
        return run_build_step(symbol, force_mode)

    @DBOS.step(name="qua_wiki_run_deep_dive_sweep", retries_allowed=True)
    def run_sweep_step(scheduled_time: datetime | None = None) -> int:
        return asyncio.run(run_deep_dive_sweep(config, client, scheduled_time))

    @DBOS.workflow(name=DEEP_DIVE_SWEEP_WORKFLOW_NAME)
    def deep_dive_sweep_workflow(
        scheduled_time: datetime | None = None, context: Any = None
    ) -> int:
        del context
        return run_sweep_step(scheduled_time)

    return deep_dive_build_workflow, deep_dive_sweep_workflow


def register_crawl_workflows(
    config: HostedConfig, client: DBOSClient | None = None
) -> tuple[Any, Any, Any]:
    @DBOS.step(name="qua_wiki_run_news_crawl", retries_allowed=True)
    def run_news_crawl_step() -> int:
        return len(asyncio.run(_run_news_crawl(config)).changed_commits)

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

    @DBOS.step(name="qua_wiki_run_catalyst_radar", retries_allowed=True)
    def run_catalyst_radar_step() -> int:
        result = asyncio.run(_run_catalyst_radar(config))
        if result.error:
            raise RuntimeError(result.error)
        return result.active_themes + result.fresh_catalysts

    @DBOS.workflow(name=RADAR_WORKFLOW_NAME)
    def catalyst_radar_workflow(scheduled_time: datetime | None = None, context: Any = None) -> int:
        del scheduled_time, context
        return run_catalyst_radar_step()

    return news_crawl_workflow, periodic_fetch_workflow, catalyst_radar_workflow
