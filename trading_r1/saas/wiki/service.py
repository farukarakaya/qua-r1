# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Hosted per-run wiki service and lazy dataset cache."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Mapping
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from datetime import date, datetime, time
from typing import Any, Protocol

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from trading_r1.contract.spec import ToolError
from trading_r1.saas.db import utc_now
from trading_r1.saas.wiki import adapters
from trading_r1.saas.wiki import query as wiki_query
from trading_r1.saas.wiki.freshness import (
    FreshnessDecision,
    is_coverage_fresh,
    is_coverage_usable,
    is_refresh_due,
)
from trading_r1.saas.wiki.ingestion import CoverageWindow, IngestBatch, IngestionService
from trading_r1.saas.wiki.radar import prune_radar_view
from trading_r1.tools.data import bist
from trading_r1.tools.data.market import bist_data, istfin
from trading_r1.tools.data.wiki_port import WikiPort

_LOG = logging.getLogger(__name__)
BACKGROUND_REFRESH_TIMEOUT_S = 60.0
SOURCE_PROVIDERS = {
    "kap_disclosures": "istfin",
    "daily_prices": "borsapy",
    "financial_statements": "borsapy",
    "daily_ratios": "istfin",
    "index_roster": "borsapy",
    "profile": "borsapy",
}
_CACHEABLE_DATASETS = frozenset(
    bist_data._CACHEABLE_DATASETS | {"istfin_disclosure", "istfin_ratios"}
)
type Row = dict[str, Any]


class EnqueueRefresh(Protocol):
    async def __call__(
        self, *, symbols: Collection[str], data_family: str, dedup_key: str
    ) -> None: ...


def _cache_target(tool_name: str, args: Row, payload: Row) -> tuple[str, str, str] | None:
    if tool_name == "data.market.bist":
        dataset = payload.get("dataset") or args.get("dataset")
        if not dataset:
            return None
        if dataset == "disclosure":
            disclosure_id = args.get("disclosure_id")
            return ("borsapy", dataset, f"KAP:{disclosure_id}") if disclosure_id else None
        symbol = payload.get("symbol") or args.get("symbol")
        return ("borsapy", dataset, adapters.bist_key(symbol)) if symbol else None
    if tool_name == "data.market.istfin_disclosure":
        return "istfin", "istfin_disclosure", f"KAP:{args['disclosure_id']}"
    if tool_name == "data.market.istfin_ratios":
        return "istfin", "istfin_ratios", adapters.bist_key(args["symbol"])
    if tool_name == "data.market.istfin_news":
        symbols = args.get("symbols") or []
        key = adapters.bist_key(symbols[0]) if len(symbols) == 1 else "global:kap"
        return "istfin", "istfin_news", key
    return None


def _cache_fresh(
    row: Row | None, dataset: str, now: datetime, *, force: bool = False
) -> FreshnessDecision:
    if row is None:
        return FreshnessDecision(False, "unchecked")
    if dataset == "istfin_ratios":
        as_of = row.get("as_of")
        try:
            day = date.fromisoformat(str(as_of)[:10])
        except ValueError:
            day = None
        covered_through = (
            datetime.combine(day, time.max, tzinfo=bist.istanbul()) if day is not None else None
        )
        return is_coverage_usable(
            "daily_ratios",
            {
                **row,
                "last_checked_at": row["fetched_at"],
                "covered_through": covered_through,
            },
            now=now,
            force_refresh=force,
        )
    return is_coverage_fresh(
        dataset,
        row["fetched_at"],
        now=now,
        invalidated_at=row["invalidated_at"],
        force_refresh=force,
    )


class SourceRefresher:
    """Coordinate single-flight provider reads for batch refreshes."""

    def __init__(
        self,
        worker_db: AsyncEngine,
        *,
        fetchers: Mapping[str, Callable[[str], Awaitable[IngestBatch]]] | None = None,
        enable_istfin: bool = True,
        fetch_istfin_news: Callable[[istfin.NewsRequest], Awaitable[istfin.NewsOutput]]
        | None = None,
        fetch_istfin_ratios: Callable[[istfin.RatiosRequest], Awaitable[istfin.RatiosOutput]]
        | None = None,
    ) -> None:
        self.worker_db = worker_db
        self.fetchers = fetchers or {}
        self.enable_istfin = enable_istfin
        self.fetch_istfin_news = fetch_istfin_news
        self.fetch_istfin_ratios = fetch_istfin_ratios
        self.ingestion = IngestionService()

    @asynccontextmanager
    async def refresh_lock(
        self, key: str, deadline: float
    ) -> AsyncIterator[AsyncConnection | None]:
        # A session lock holds the flight across provider calls without holding a transaction.
        lock_key = sa.func.hashtextextended(f"qua:wiki:refresh:{key}", 0)
        async with self.worker_db.connect() as conn:
            acquired = False
            try:
                try:
                    async with asyncio.timeout_at(deadline):
                        while not acquired:
                            async with conn.begin():
                                acquired = bool(
                                    await conn.scalar(
                                        sa.select(sa.func.pg_try_advisory_lock(lock_key))
                                    )
                                )
                            if not acquired:
                                await asyncio.sleep(0.05)
                except TimeoutError:
                    if not acquired:
                        await conn.invalidate()
                except BaseException:
                    if not acquired:
                        await conn.invalidate()
                    raise
                yield conn if acquired else None
            finally:
                if acquired:
                    try:
                        await conn.execute(sa.select(sa.func.pg_advisory_unlock(lock_key)))
                    except BaseException:
                        await conn.invalidate()
                        raise

    @staticmethod
    async def coverage(conn: AsyncConnection, key: str) -> dict[str, Row]:
        return {
            row["data_family"]: row
            for row in await wiki_query.fetch_coverage(conn, key)
            if SOURCE_PROVIDERS.get(row["data_family"]) == row["provider"]
        }

    def enabled(self, family: str) -> bool:
        return self.enable_istfin or SOURCE_PROVIDERS[family] != "istfin"

    @staticmethod
    def fresh(family: str, row: Row, now: datetime, *, force: bool = False) -> FreshnessDecision:
        return is_coverage_fresh(
            family,
            row.get("last_checked_at"),
            now=now,
            covered_through=row.get("covered_through"),
            invalidated_at=row.get("invalidated_at"),
            status=row.get("status", "ok"),
            force_refresh=force,
        )

    async def _fetch_batch(
        self,
        key: str,
        family: str,
        entity: Row,
        coverage_row: Mapping[str, Any],
        deadline: float,
        *,
        existing_members: Mapping[str, date] | None = None,
    ) -> IngestBatch | ToolError:
        fetch = self.fetchers.get(family)
        try:
            if family == "kap_disclosures" and fetch is None:
                # The pager retains verified pages when its remaining time expires.
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise TimeoutError
                return await adapters.fetch_istfin_kap_batch(
                    key,
                    fetch=self.fetch_istfin_news,
                    timeout_s=remaining,
                    cursor_state=coverage_row.get("cursor_state"),
                )
            async with asyncio.timeout_at(deadline):
                if fetch is not None:
                    return await fetch(key)
                if family == "index_roster":
                    return await adapters.fetch_bist_index_roster_batch(
                        key, existing_members=existing_members
                    )
                if family == "daily_prices":
                    return await adapters.fetch_bist_prices_batch(key)
                if family == "daily_ratios":
                    return await adapters.fetch_istfin_ratios_batch(
                        key, fetch=self.fetch_istfin_ratios
                    )
                return await adapters.fetch_bist_statements_batch(
                    key,
                    financial_group=entity.get("financial_group"),
                    sector=entity.get("sector"),
                    explicit_group=wiki_query.has_explicit_reporting_group(entity),
                )
        except TimeoutError:
            return ToolError("Source refresh timed out.", code="wiki_timeout")
        except ToolError as exc:
            return exc
        except Exception as exc:
            _LOG.warning(
                "Wiki source refresh failed for %s %s (%s)", key, family, type(exc).__name__
            )
            return ToolError(f"Source refresh failed for {family}.", code="wiki_provider_error")

    async def _ingest_refresh(
        self,
        conn: AsyncConnection,
        key: str,
        family: str,
        batch: IngestBatch | ToolError,
        checked_at: datetime,
    ) -> str | None:
        async with conn.begin():
            if isinstance(batch, ToolError):
                await self.ingestion.record_coverage_failure(
                    conn,
                    provider=SOURCE_PROVIDERS[family],
                    data_family=family,
                    subject_key=key,
                    error_code=batch.code or "wiki_provider_error",
                    error_message=str(batch),
                    checked_at=checked_at,
                )
                return str(batch)
            await self.ingestion.ingest_batch(conn, batch)
            return batch.coverage.error_message

    async def refresh_subject(
        self, key: str, family: str, deadline: float, *, actor_kind: str = "on_demand"
    ) -> str | None:
        if not self.enabled(family):
            return "The source provider is disabled."
        async with self.refresh_lock(key, deadline) as conn:
            if conn is None:
                return "Timed out waiting for the source refresh."
            now = utc_now()
            async with conn.begin():
                coverage = (await self.coverage(conn, key)).get(family, {})
                refresh = is_refresh_due(family, coverage, now=now)
                if not refresh.due:
                    if coverage.get("status") == "ok":
                        return None
                    return coverage.get("error_message") or coverage.get("status")
                if family == "index_roster":
                    existing = await wiki_query.resolve_active_members(
                        conn, key, now.astimezone(bist.istanbul()).date()
                    )
                    entity = None
                else:
                    _, entity = await wiki_query.resolve_entity_key(conn, key)
                    existing = None
            batch = await self._fetch_batch(
                key, family, entity or {}, coverage, deadline, existing_members=existing
            )
            if isinstance(batch, IngestBatch) and batch.actor_kind != actor_kind:
                batch = replace(batch, actor_kind=actor_kind)
            return await self._ingest_refresh(conn, key, family, batch, now)


class WikiService(WikiPort):
    def __init__(
        self,
        worker_db: AsyncEngine,
        *,
        fetchers: Mapping[str, Callable[[str], Awaitable[IngestBatch]]] | None = None,
        enable_istfin: bool = True,
    ) -> None:
        self.worker_db = worker_db
        self.enable_istfin = enable_istfin
        self.sources = SourceRefresher(
            worker_db,
            fetchers=fetchers,
            enable_istfin=enable_istfin,
        )

    async def read_cached_fetch(self, tool_name: str, args: Row) -> Row | None:
        target = _cache_target(tool_name, args, {})
        if target is None:
            return None
        provider, dataset, key = target
        async with self.worker_db.connect() as conn:
            row = await wiki_query.read_dataset_cache(
                conn,
                provider=provider,
                dataset=dataset,
                canonical_key=key,
                params_hash=wiki_query.params_hash(args),
            )
        if row is None:
            return None
        return row["payload"] if _cache_fresh(row, dataset, utc_now()).fresh else None

    async def record_tool_fetch(
        self, tool_name: str, args: Row, result_payload: Row, *, as_of: str | None = None
    ) -> None:
        await self._persist_tool_fetch(
            tool_name, args, result_payload, as_of=as_of, raise_on_error=False
        )

    async def _persist_tool_fetch(
        self,
        tool_name: str,
        args: Row,
        result_payload: Row,
        *,
        as_of: str | None = None,
        raise_on_error: bool = True,
    ) -> None:
        try:
            target = _cache_target(tool_name, args, result_payload)
            if target is None:
                return
            provider, dataset, key = target
            sector = financial_group = None
            if tool_name == "data.market.bist" and dataset in (
                "income_statement",
                "balance_sheet",
                "cash_flow",
            ):
                async with self.worker_db.connect() as conn:
                    _, entity = await wiki_query.resolve_entity_key(conn, key)
                sector = entity["sector"] if entity else None
                financial_group = entity.get("financial_group") if entity else None
            batch = self._tool_batch(tool_name, args, result_payload, sector, financial_group)
            now = utc_now()
            async with self.worker_db.begin() as conn:
                if batch is not None:
                    await self.sources.ingestion.ingest_batch(conn, batch, update_coverage=False)
                if dataset in _CACHEABLE_DATASETS:
                    await wiki_query.upsert_dataset_cache(
                        conn,
                        provider=provider,
                        dataset=dataset,
                        canonical_key=key,
                        params=args,
                        payload=result_payload,
                        as_of=as_of,
                        fetched_at=now,
                    )
        except Exception as exc:
            if raise_on_error:
                raise
            _LOG.warning("Wiki write-through failed for %s (%s)", tool_name, type(exc).__name__)

    @staticmethod
    def _tool_batch(
        tool_name: str,
        args: Row,
        payload: Row,
        sector: str | None,
        financial_group: str | None = None,
    ) -> IngestBatch | None:
        match tool_name:
            case "data.market.istfin_news":
                symbols = args.get("symbols") or []
                batch = adapters.normalize_istfin_disclosures(
                    symbols[0] if len(symbols) == 1 else None, payload["items"]
                )
            case "data.market.istfin_disclosure":
                batch = adapters.normalize_istfin_disclosures(None, [payload["disclosure"]])
            case "data.market.istfin_ratios":
                batch = adapters.normalize_istfin_ratios(payload["symbol"], payload["rows"])
            case "data.market.bist" if payload["dataset"] in (
                "income_statement",
                "balance_sheet",
                "cash_flow",
            ):
                batch = adapters.normalize_bist_statements(
                    payload["symbol"],
                    financial_group=args.get("financial_group") or financial_group,
                    sector=sector,
                    cadence=args.get("cadence", "annual"),
                    income_rows=payload["rows"] if payload["dataset"] == "income_statement" else [],
                    balance_rows=payload["rows"] if payload["dataset"] == "balance_sheet" else [],
                    cash_flow_rows=payload["rows"] if payload["dataset"] == "cash_flow" else [],
                )
            case "data.market.bist" if payload["dataset"] == "profile" and payload.get("symbol"):
                key = adapters.bist_key(payload["symbol"])
                profile = payload["rows"][0]
                if key.startswith("XIST:XU") or profile.get("quoteType") == "INDEX":
                    return None
                batch = IngestBatch(
                    actor_kind="write_through",
                    summary=f"BIST profile for {key}",
                    coverage=CoverageWindow(
                        provider="borsapy", data_family="profile", subject_key=key
                    ),
                    entities=(
                        adapters.bist_entity(
                            key,
                            name=profile.get("longName") or profile.get("shortName"),
                            sector=profile.get("sector"),
                        ),
                    ),
                )
            case _:
                return None
        return replace(batch, actor_kind="write_through")

    async def read_bist_dossier(self, symbol: str, *, force_refresh: bool = False) -> Row:
        key = adapters.bist_key(symbol)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 20
        errors: dict[str, str] = {}
        async with self.worker_db.connect() as conn:
            key, entity = await wiki_query.resolve_entity_key(conn, key)
            needs_refresh = entity is None
            if entity is not None:
                expected_hashes = wiki_query.dossier_params_hashes(key, entity)
                bundle = await wiki_query.read_entity_cache_bundle(
                    conn, key, expected_hashes=expected_hashes
                )
                coverage = await self.sources.coverage(conn, key)
                needs_refresh = bool(
                    self._missing_datasets(
                        bundle,
                        coverage,
                        utc_now(),
                        force_refresh,
                        expected_hashes,
                        entity=entity,
                    )
                )
        if entity is None:
            timeout_message = f"Timed out waiting for company profile for {key}."
            async with self.sources.refresh_lock(key, deadline) as conn:
                if conn is None:
                    raise ToolError(timeout_message, code="wiki_timeout")
                try:
                    async with asyncio.timeout_at(deadline):
                        async with conn.begin():
                            key, entity = await wiki_query.resolve_entity_key(conn, key)
                        if entity is None:
                            await self._refresh_bist_dataset(key, "profile")
                            async with conn.begin():
                                key, entity = await wiki_query.resolve_entity_key(conn, key)
                except TimeoutError:
                    raise ToolError(timeout_message, code="wiki_timeout") from None
                except Exception:
                    raise ToolError(
                        f"No company profile available for {key}.", code="wiki_entity_unavailable"
                    ) from None
            if entity is None:
                raise ToolError(
                    f"No company data available for {key}.", code="wiki_entity_unavailable"
                )

        if needs_refresh:
            async with self.sources.refresh_lock(key, deadline) as conn:
                if conn is None:
                    errors["refresh"] = "Timed out waiting for the company source refresh."
                else:
                    async with conn.begin():
                        key, latest_entity = await wiki_query.resolve_entity_key(conn, key)
                        current_entity = latest_entity or entity
                        expected_hashes = wiki_query.dossier_params_hashes(key, current_entity)
                        bundle = await wiki_query.read_entity_cache_bundle(
                            conn, key, expected_hashes=expected_hashes
                        )
                        coverage = await self.sources.coverage(conn, key)
                    now = utc_now()
                    pending = self._missing_datasets(
                        bundle,
                        coverage,
                        now,
                        force_refresh,
                        expected_hashes,
                        entity=current_entity,
                    )
                    resolved_group, _ = adapters.resolve_bist_reporting_group(
                        key,
                        financial_group=current_entity.get("financial_group"),
                        sector=current_entity.get("sector"),
                        explicit_group=wiki_query.has_explicit_reporting_group(current_entity),
                    )
                    if "financial_statements" in pending and resolved_group is None:
                        # Discover/revalidate the reporting group before annual statement jobs so
                        # their cache keys match the final dossier read.
                        try:
                            await self._refresh_dataset(key, "financial_statements", deadline)
                        except BaseException as exc:
                            if isinstance(exc, asyncio.CancelledError):
                                raise
                            errors["financial_statements"] = (
                                str(exc)
                                if isinstance(exc, ToolError)
                                else f"{type(exc).__name__}: refresh failed"
                            )
                        async with conn.begin():
                            key, latest_entity = await wiki_query.resolve_entity_key(conn, key)
                            current_entity = latest_entity or current_entity
                            expected_hashes = wiki_query.dossier_params_hashes(key, current_entity)
                            bundle = await wiki_query.read_entity_cache_bundle(
                                conn, key, expected_hashes=expected_hashes
                            )
                            coverage = await self.sources.coverage(conn, key)
                        pending = [
                            dataset
                            for dataset in self._missing_datasets(
                                bundle,
                                coverage,
                                utc_now(),
                                force_refresh,
                                expected_hashes,
                                entity=current_entity,
                            )
                            if dataset != "financial_statements"
                        ]
                    results = await asyncio.gather(
                        *(self._refresh_dataset(key, dataset, deadline) for dataset in pending),
                        return_exceptions=True,
                    )
                    for dataset, result in zip(pending, results, strict=True):
                        if isinstance(result, asyncio.CancelledError):
                            raise result
                        if isinstance(result, BaseException):
                            errors[dataset] = (
                                str(result)
                                if isinstance(result, ToolError)
                                else f"{type(result).__name__}: refresh failed"
                            )

        now = utc_now()
        async with self.worker_db.connect() as conn:
            key, entity = await wiki_query.resolve_entity_key(conn, key)
            if entity is None:
                raise ToolError(
                    f"No company data available for {key}.", code="wiki_entity_unavailable"
                )
            expected_hashes = wiki_query.dossier_params_hashes(key, entity)
            bundle = await wiki_query.read_entity_cache_bundle(
                conn, key, expected_hashes=expected_hashes
            )
            view = await wiki_query.fetch_dossier_view(conn, entity, bundle)
            coverage = await self.sources.coverage(conn, key)
        view["freshness"] = {
            dataset: asdict(_cache_fresh(bundle.get(dataset), dataset, now))
            for dataset in expected_hashes
        }
        view["freshness"]["financial_statements"] = asdict(
            self.sources.fresh(
                "financial_statements", coverage.get("financial_statements", {}), now
            )
        )
        view["freshness"]["daily_prices"] = asdict(
            is_coverage_usable("daily_prices", coverage.get("daily_prices", {}), now=now)
        )
        if self.enable_istfin:
            view["freshness"]["daily_ratios"] = asdict(
                is_coverage_usable("daily_ratios", coverage.get("daily_ratios", {}), now=now)
            )
            view["freshness"]["kap_disclosures"] = asdict(
                self.sources.fresh("kap_disclosures", coverage.get("kap_disclosures", {}), now)
            )
        view["refresh_errors"] = errors
        return view

    async def search_news_radar(
        self,
        *,
        query: str | None = None,
        symbol: str | None = None,
        days: int = 14,
        limit: int = 12,
    ) -> Row:
        async with self.worker_db.connect() as conn:
            row = await wiki_query.read_catalyst_radar(conn)
            radar = prune_radar_view(row, utc_now())
            revision_ids = {
                revision_id
                for item in (*radar["active_themes"], *radar["fresh_catalysts"])
                if isinstance(ids := item.get("source_revision_ids"), list)
                for revision_id in ids
                if isinstance(revision_id, str)
            }
            source_revisions = await wiki_query.fetch_source_revisions_by_ids(conn, revision_ids)
            articles = await wiki_query.search_stored_news(
                conn, query=query, canonical_key=symbol, days=days, limit=limit
            )
        curated_at = radar.get("curated_at")
        return {
            "active_themes": radar["active_themes"],
            "fresh_catalysts": radar["fresh_catalysts"],
            "curated_at": (
                curated_at.isoformat() if isinstance(curated_at, date | datetime) else curated_at
            ),
            "articles": articles,
            "source_revisions": source_revisions,
        }

    def _missing_datasets(
        self,
        bundle: Mapping[str, Row],
        coverage: Mapping[str, Row],
        now: datetime,
        force_refresh: bool,
        datasets: Collection[str],
        *,
        entity: Mapping[str, Any] | None = None,
    ) -> list[str]:
        missing = [
            dataset
            for dataset in datasets
            if not _cache_fresh(bundle.get(dataset), dataset, now, force=force_refresh).fresh
        ]
        needs_group_revalidation = bool(
            entity
            and entity.get("financial_group") == "UFRS"
            and adapters._ambiguous_financial_sector(entity.get("sector"))
            and not wiki_query.has_explicit_reporting_group(entity)
        )
        if (
            needs_group_revalidation
            or not self.sources.fresh(
                "financial_statements",
                coverage.get("financial_statements", {}),
                now,
                force=force_refresh,
            ).fresh
        ):
            missing.append("financial_statements")
        if not is_coverage_usable(
            "daily_prices",
            coverage.get("daily_prices", {}),
            now=now,
            force_refresh=force_refresh,
        ).fresh:
            missing.append("daily_prices")
        if self.enable_istfin:
            if not is_coverage_usable(
                "daily_ratios",
                coverage.get("daily_ratios", {}),
                now=now,
                force_refresh=force_refresh,
            ).fresh:
                missing.append("daily_ratios")
            if not self.sources.fresh(
                "kap_disclosures",
                coverage.get("kap_disclosures", {}),
                now,
                force=force_refresh,
            ).fresh:
                missing.append("kap_disclosures")
        return missing

    async def _refresh_dataset(self, key: str, dataset: str, deadline: float) -> None:
        async with asyncio.timeout_at(deadline):
            if dataset == "financial_statements":
                async with self.worker_db.connect() as conn:
                    _, entity = await wiki_query.resolve_entity_key(conn, key)
                batch = await adapters.fetch_bist_statements_batch(
                    key,
                    financial_group=entity.get("financial_group") if entity else None,
                    sector=entity.get("sector") if entity else None,
                    explicit_group=wiki_query.has_explicit_reporting_group(entity),
                )
                async with self.worker_db.begin() as conn:
                    await self.sources.ingestion.ingest_batch(conn, batch)
                return
            if dataset == "daily_prices":
                batch = await adapters.fetch_bist_prices_batch(key)
                async with self.worker_db.begin() as conn:
                    await self.sources.ingestion.ingest_batch(conn, batch)
                return
            if dataset == "daily_ratios":
                batch = await adapters.fetch_istfin_ratios_batch(key)
                async with self.worker_db.begin() as conn:
                    await self.sources.ingestion.ingest_batch(conn, batch)
                return
            if dataset == "kap_disclosures":
                remaining = max(0.0, deadline - asyncio.get_running_loop().time())
                batch = await adapters.fetch_istfin_kap_batch(key, timeout_s=remaining)
                async with self.worker_db.begin() as conn:
                    await self.sources.ingestion.ingest_batch(conn, batch)
                return
            await self._refresh_bist_dataset(key, dataset)

    async def _refresh_bist_dataset(self, key: str, dataset: str) -> None:
        async with self.worker_db.connect() as conn:
            _, entity = await wiki_query.resolve_entity_key(conn, key)
        req = wiki_query.dossier_dataset_request(key, dataset, entity or {})
        if req is None:
            return
        result = await bist_data.fetch_bist_data(req, ticker=key.removeprefix("XIST:"), subject=key)
        payload = result.payload
        rows = payload["rows"]
        as_of = rows[0].get("Date") if dataset == "corporate_actions" and rows else None
        await self._persist_tool_fetch(
            "data.market.bist",
            req.model_dump(mode="json"),
            payload,
            as_of=as_of,
            raise_on_error=True,
        )

    async def read_bist_deep_dive(self, symbol: str) -> Row:
        key = adapters.bist_key(symbol)
        async with self.worker_db.connect() as conn:
            _, entity = await wiki_query.resolve_entity_key(conn, key)
            if entity is None:
                return {
                    "symbol": key,
                    "available": False,
                    "new_events_since": [],
                    "source_revisions": [],
                }
            entity_id = entity["id"]
            row = await wiki_query.read_active_deep_dive(conn, entity_id)
            if row is None:
                return {
                    "symbol": key,
                    "entity": {
                        "canonical_key": entity["canonical_key"],
                        "name": entity["name"],
                        "ticker": entity["ticker"],
                        "sector": entity["sector"],
                    },
                    "available": False,
                    "new_events_since": [],
                    "source_revisions": [],
                }
            new_events, revisions = await wiki_query.read_entity_events_since(
                conn, entity_id, after_commit_seq=int(row["as_of_commit_seq"])
            )
            return {
                "symbol": key,
                "entity": {
                    "canonical_key": entity["canonical_key"],
                    "name": entity["name"],
                    "ticker": entity["ticker"],
                    "sector": entity["sector"],
                },
                "available": True,
                "version": int(row["version"]),
                "build_mode": row["build_mode"],
                "as_of_period": row.get("as_of_period"),
                "as_of_commit_seq": int(row["as_of_commit_seq"]),
                "built_at": row["built_at"],
                "last_full_built_at": row["last_full_built_at"],
                "verified": bool(row["verified"]),
                "model": row.get("model"),
                "sections": row["sections"],
                "sources": row["sources"],
                "new_events_since": new_events,
                "source_revisions": revisions,
            }
