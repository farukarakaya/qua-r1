# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Hosted per-run wiki service and workspace overlays."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Mapping
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from datetime import date, datetime
from hashlib import sha256
from typing import Any, Protocol
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from trading_r1.contract.spec import ToolError
from trading_r1.saas.db import utc_now, workspace_tx
from trading_r1.saas.models import (
    wiki_review_checkpoints,
    wiki_saved_scans,
    wiki_scan_runs,
    wiki_workspace_notes,
)
from trading_r1.saas.wiki import adapters, query, scans
from trading_r1.saas.wiki.freshness import (
    FreshnessDecision,
    is_coverage_fresh,
    is_refresh_due,
)
from trading_r1.saas.wiki.ingestion import CoverageWindow, IngestBatch, IngestionService
from trading_r1.saas.wiki.models import brief_section_state, entities
from trading_r1.tools.data import bist
from trading_r1.tools.data.wiki_port import ScanDefinition, WikiPort

_LOG = logging.getLogger(__name__)
BACKGROUND_REFRESH_TIMEOUT_S = 60.0
SOURCE_PROVIDERS = {
    "kap_disclosures": "istfin",
    "daily_prices": "borsapy",
    "financial_statements": "borsapy",
    "daily_ratios": "istfin",
    "index_roster": "borsapy",
}
_REFRESH_WAVES = (("kap_disclosures",), ("daily_prices", "financial_statements"), ("daily_ratios",))
_BRIEF_FAMILIES = tuple(family for wave in _REFRESH_WAVES for family in wave)
type Row = dict[str, Any]
type EnqueueBrief = Callable[[UUID, str, str], Awaitable[None]]


class EnqueueRefresh(Protocol):
    async def __call__(
        self, *, symbols: Collection[str], data_family: str, dedup_key: str
    ) -> None: ...


def should_refresh_family(
    family: str,
    coverage_row: Mapping[str, Any],
    *,
    enabled: bool,
    now: datetime,
    started_at: datetime,
    force: bool = False,
) -> bool:
    """Decide whether a source family needs a refresh within the current wave."""
    if not enabled:
        return False
    fresh = is_coverage_fresh(
        family,
        coverage_row.get("last_checked_at"),
        now=now,
        covered_through=coverage_row.get("covered_through"),
        invalidated_at=coverage_row.get("invalidated_at"),
        status=coverage_row.get("status", "ok"),
        force_refresh=force,
    ).fresh
    if fresh:
        return False
    checked = coverage_row.get("last_checked_at")
    if checked is None or checked < started_at:
        return True
    invalidated = coverage_row.get("invalidated_at")
    return invalidated is not None and invalidated >= checked and not coverage_row.get("error_code")


class SourceRefresher:
    """Coordinate single-flight provider reads for briefs, scans, and batch jobs."""

    def __init__(
        self,
        worker_db: AsyncEngine,
        *,
        enqueue_brief: EnqueueBrief | None = None,
        fetchers: Mapping[str, Callable[[str], Awaitable[IngestBatch]]] | None = None,
        enable_istfin: bool = True,
    ) -> None:
        self.worker_db = worker_db
        self.enqueue_brief = enqueue_brief
        self.fetchers = fetchers or {}
        self.enable_istfin = enable_istfin
        self.ingestion = IngestionService()

    @asynccontextmanager
    async def _refresh_lock(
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
            for row in await query.fetch_coverage(conn, key)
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
                    key, timeout_s=remaining, cursor_state=coverage_row.get("cursor_state")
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
                    return await adapters.fetch_istfin_ratios_batch(key)
                return await adapters.fetch_bist_statements_batch(
                    key,
                    financial_group=entity.get("financial_group"),
                    sector=entity.get("sector"),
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
        async with self._refresh_lock(key, deadline) as conn:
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
                    existing = await scans.resolve_active_members(
                        conn, key, now.astimezone(bist.istanbul()).date()
                    )
                    entity = None
                else:
                    _, entity = await query.resolve_entity_key(conn, key)
                    existing = None
            batch = await self._fetch_batch(
                key, family, entity or {}, coverage, deadline, existing_members=existing
            )
            if isinstance(batch, IngestBatch) and batch.actor_kind != actor_kind:
                batch = replace(batch, actor_kind=actor_kind)
            return await self._ingest_refresh(conn, key, family, batch, now)

    async def refresh_brief(
        self, key: str, entity: Row, started_at: datetime, deadline: float, *, force: bool
    ) -> tuple[set[str], dict[str, str]]:
        affected = {key}
        errors: dict[str, str] = {}
        async with self._refresh_lock(key, deadline) as conn:
            if conn is None:
                return affected, {"refresh": "Timed out waiting for the company source refresh."}
            # A filing or close can invalidate another family in the next wave.
            for wave in _REFRESH_WAVES:
                async with conn.begin():
                    coverage = await self.coverage(conn, key)
                now = utc_now()
                stale = [
                    family
                    for family in wave
                    if should_refresh_family(
                        family,
                        coverage.get(family, {}),
                        enabled=self.enabled(family),
                        now=now,
                        started_at=started_at,
                        force=force,
                    )
                ]
                results = await asyncio.gather(
                    *(
                        self._fetch_batch(key, family, entity, coverage.get(family, {}), deadline)
                        for family in stale
                    )
                )
                for family, batch in zip(stale, results, strict=True):
                    if error := await self._ingest_refresh(conn, key, family, batch, now):
                        errors[family] = error
                    if isinstance(batch, IngestBatch):
                        affected.update(entity.canonical_key for entity in batch.entities)
        return affected, errors

    async def enqueue_dirty(self, keys: set[str]) -> None:
        if self.enqueue_brief is None or not keys:
            return
        table = brief_section_state
        try:
            async with self.worker_db.connect() as conn:
                jobs = (
                    await conn.execute(
                        sa.select(
                            table.c.entity_id, table.c.section_key, table.c.pending_basis_hash
                        )
                        .join(entities, entities.c.id == table.c.entity_id)
                        .where(
                            entities.c.canonical_key.in_(keys),
                            table.c.pending_basis_hash.is_not(None),
                            sa.or_(
                                table.c.last_error_code.is_(None), table.c.retry_at <= utc_now()
                            ),
                        )
                    )
                ).all()
            for job in jobs:
                await self.enqueue_brief(*job)
        except Exception as exc:
            _LOG.warning("Wiki brief enqueue failed (%s)", type(exc).__name__)


class WikiService(WikiPort):
    def __init__(
        self,
        worker_db: AsyncEngine,
        *,
        workspace_id: UUID | str,
        user_id: UUID | str,
        app_db: AsyncEngine | None = None,
        enqueue_brief: EnqueueBrief | None = None,
        enqueue_refresh: EnqueueRefresh | None = None,
        fetchers: Mapping[str, Callable[[str], Awaitable[IngestBatch]]] | None = None,
        refresh_timeout_s: float = 8,
        enable_istfin: bool = True,
    ) -> None:
        self.worker_db = worker_db
        self.app_db = app_db if app_db is not None else worker_db
        self.workspace_id, self.user_id = UUID(str(workspace_id)), UUID(str(user_id))
        self.enqueue_refresh = enqueue_refresh
        self.refresh_timeout_s = refresh_timeout_s
        self.sources = SourceRefresher(
            worker_db,
            enqueue_brief=enqueue_brief,
            fetchers=fetchers,
            enable_istfin=enable_istfin,
        )

    async def read_brief(
        self, symbol: str, *, force_refresh: bool = False, include_notes: bool = True
    ) -> Row:
        started_at = utc_now()
        deadline = asyncio.get_running_loop().time() + self.refresh_timeout_s
        async with self.worker_db.connect() as conn:
            key, entity = await query.resolve_entity_key(conn, symbol)
            coverage = await self.sources.coverage(conn, key)
        affected = {key}
        errors: dict[str, str] = {}
        if any(
            self.sources.enabled(family)
            and not self.sources.fresh(
                family, coverage.get(family, {}), started_at, force=force_refresh
            ).fresh
            for family in _BRIEF_FAMILIES
        ):
            affected, errors = await self.sources.refresh_brief(
                key, entity or {}, started_at, deadline, force=force_refresh
            )

        await self.sources.enqueue_dirty(affected)
        async with self.worker_db.connect() as conn:
            view = await query.fetch_company_brief_view(conn, key)
            coverage = await self.sources.coverage(conn, key)
        for family, row in coverage.items():
            if row.get("error_message") and self.sources.enabled(family):
                errors.setdefault(family, row["error_message"])
        if view is None:
            detail = " ".join(errors.values())
            message = f"No company data available for {key}."
            raise ToolError(f"{message} {detail}".strip(), code="wiki_entity_unavailable")

        now = utc_now()
        view["freshness"] = {
            family: asdict(self.sources.fresh(family, coverage.get(family, {}), now))
            if self.sources.enabled(family)
            else {"fresh": False, "reason": "disabled"}
            for family in _BRIEF_FAMILIES
        }
        view["refresh_errors"] = errors
        view["notes"] = await self._notes(UUID(view["entity"]["id"])) if include_notes else []
        return view

    async def _refresh_scan_members(
        self, stale: list[str], family: str
    ) -> tuple[set[str], dict[str, str]]:
        if not stale:
            return set(), {}
        if not self.sources.enabled(family):
            return set(), dict.fromkeys(stale, "The source provider is disabled.")
        if len(stale) > scans.INLINE_SCAN_REFRESH_LIMIT:
            if self.enqueue_refresh is not None:
                digest = sha256(",".join(sorted(stale)).encode()).hexdigest()
                try:
                    await self.enqueue_refresh(
                        symbols=stale, data_family=family, dedup_key=f"{family}:{digest}"
                    )
                    return set(stale), {}
                except Exception as exc:
                    _LOG.warning("Wiki batch enqueue failed (%s)", type(exc).__name__)
            return set(), dict.fromkeys(stale, "Could not queue the source refresh.")

        loop = asyncio.get_running_loop()
        deadline = loop.time() + 12
        semaphore = asyncio.Semaphore(4)
        errors: dict[str, str] = dict.fromkeys(stale, "Source refresh timed out.")

        async def refresh(key: str) -> None:
            async with semaphore:
                error = await self.sources.refresh_subject(
                    key, family, min(deadline, loop.time() + self.refresh_timeout_s)
                )
                if error:
                    errors[key] = error
                else:
                    errors.pop(key)

        try:
            async with asyncio.timeout_at(deadline):
                await asyncio.gather(*(refresh(key) for key in stale))
        except TimeoutError:
            pass
        await self.sources.enqueue_dirty(set(stale))
        return set(), errors

    async def run_scan(
        self,
        definition: ScanDefinition | None = None,
        *,
        save_as: str | None = None,
        scan_id: str | None = None,
    ) -> Row:
        scan_uuid = _scan_uuid(scan_id) if scan_id is not None else None
        if save_as is not None and not (save_as := save_as.strip()):
            raise ToolError("Provide a nonempty saved scan name.")
        if scan_uuid is not None:
            table = wiki_saved_scans
            async with workspace_tx(self.app_db, self.workspace_id, self.user_id) as conn:
                saved = await conn.scalar(
                    sa.select(table.c.definition).where(
                        table.c.workspace_id == self.workspace_id, table.c.id == scan_uuid
                    )
                )
            if saved is None and save_as is None:
                raise ToolError("Saved scan was not found.", code="wiki_scan_not_found")
            if saved is not None:
                overrides = definition.model_dump(exclude_unset=True) if definition else {}
                definition = ScanDefinition.model_validate({**saved, **overrides})

        definition = definition or ScanDefinition()
        key = adapters.bist_key(definition.universe_key)
        definition = definition.model_copy(update={"universe_key": key})
        family = scans.METRIC_DATA_FAMILY.get(definition.metric_key)
        if family is None:
            raise ToolError("Use a supported stock wiki metric.")
        provider = SOURCE_PROVIDERS[family]
        now = utc_now()
        as_of = definition.membership_as_of or now.astimezone(bist.istanbul()).date()
        async with self.worker_db.connect() as conn:
            roster = (await self.sources.coverage(conn, key)).get("index_roster", {})
        roster_error = None
        if not self.sources.fresh("index_roster", roster, now).fresh:
            deadline = asyncio.get_running_loop().time() + self.refresh_timeout_s
            roster_error = await self.sources.refresh_subject(key, "index_roster", deadline)

        async with self.worker_db.connect() as conn:
            members = await scans.resolve_active_members(conn, key, as_of)
            coverage = await scans.fetch_scan_coverage(conn, members.keys(), family, provider)
        now = utc_now()
        stale = [
            member
            for member in members
            if is_refresh_due(family, coverage.get(member, {}), now=now).due
        ]
        queued, refresh_errors = await self._refresh_scan_members(stale, family)

        async with self.worker_db.connect() as conn:
            await conn.execution_options(isolation_level="REPEATABLE READ")
            members = await scans.resolve_active_members(conn, key, as_of)
            if not members and roster_error:
                raise ToolError(roster_error, code="wiki_roster_unavailable")
            result = await scans.read_scan(
                conn,
                definition,
                members=members,
                membership_as_of=as_of,
                provider=provider,
                now=now,
                queued=queued,
                refresh_errors=refresh_errors,
                roster_error=roster_error,
            )
        if save_as is not None or scan_uuid is not None:
            if not result["wiki_commit_seq"]:
                raise ToolError("No stock wiki commit is available to save.")
            result["scan_id"], result["run_id"] = await self._save_scan(
                result, members.keys(), scan_uuid, save_as
            )
        return result

    async def _save_scan(
        self, result: Row, members: Collection[str], scan_id: UUID | None, name: str | None
    ) -> tuple[str, str]:
        table = wiki_saved_scans
        run_id = uuid4()
        now = utc_now()
        workspace = table.c.workspace_id == self.workspace_id
        definition = result["definition"]
        async with workspace_tx(self.app_db, self.workspace_id, self.user_id) as conn:
            if name is not None:
                # A name-only upsert must coalesce across concurrent runs in this workspace.
                lock = sa.func.hashtextextended(f"qua:wiki:scan:{self.workspace_id}:{name}", 0)
                await conn.execute(sa.select(sa.func.pg_advisory_xact_lock(lock)))
                matching = await conn.scalar(
                    sa.select(table.c.id).where(workspace, table.c.name == name)
                )
                if matching is not None and scan_id is not None and matching != scan_id:
                    raise ToolError("A saved scan already uses this name.")
                scan_id = scan_id or matching or uuid4()
            else:
                name = await conn.scalar(
                    sa.select(table.c.name)
                    .where(workspace, table.c.id == scan_id)
                    .with_for_update()
                )
                if name is None:
                    raise ToolError("Saved scan was not found.", code="wiki_scan_not_found")
            insert = pg.insert(table).values(
                workspace_id=self.workspace_id,
                id=scan_id,
                name=name,
                universe_key=definition["universe_key"],
                definition=definition,
                created_by=self.user_id,
                created_at=now,
                updated_at=now,
            )
            await conn.execute(
                insert.on_conflict_do_update(
                    index_elements=list(table.primary_key),
                    set_={
                        key: insert.excluded[key]
                        for key in ("name", "universe_key", "definition", "updated_at")
                    },
                )
            )
            await conn.execute(
                sa.insert(wiki_scan_runs).values(
                    workspace_id=self.workspace_id,
                    id=run_id,
                    scan_id=scan_id,
                    membership_as_of=date.fromisoformat(result["membership_as_of"]),
                    wiki_commit_seq=result["wiki_commit_seq"],
                    coverage_summary=result["coverage_summary"],
                    results={**result, "member_keys": list(members)},
                    created_by=self.user_id,
                    created_at=now,
                )
            )
        return str(scan_id), str(run_id)

    async def list_changes(
        self,
        *,
        symbol: str | None = None,
        scan_id: str | None = None,
        since_commit_seq: int | None = None,
        use_checkpoint: bool = True,
        advance_checkpoint: bool = False,
        limit: int = 50,
    ) -> Row:
        key = adapters.bist_key(symbol) if symbol is not None else None
        table = wiki_review_checkpoints
        scope = {
            "workspace_id": self.workspace_id,
            "user_id": self.user_id,
            "scope_kind": "scan" if scan_id is not None else "global" if key is None else "entity",
            "scope_key": scan_id or key or "global",
        }
        member_keys = None
        if scan_id is not None:
            scan_uuid = _scan_uuid(scan_id)
            scope["scope_key"] = f"{scan_uuid}:{key}" if key else str(scan_uuid)
            async with workspace_tx(self.app_db, self.workspace_id, self.user_id) as conn:
                run = await query.fetch_latest_scan_run(conn, self.workspace_id, scan_uuid)
                if run is None:
                    raise ToolError("Saved scan has no runs.", code="wiki_scan_not_found")
                member_keys = run["results"].get("member_keys")
                if member_keys is None:
                    saved = wiki_saved_scans.c
                    universe = await conn.scalar(
                        sa.select(saved.universe_key).where(
                            saved.workspace_id == self.workspace_id, saved.id == scan_uuid
                        )
                    )
                    member_keys = (
                        await scans.resolve_active_members(
                            conn, universe, date.fromisoformat(run["membership_as_of"])
                        )
                    ).keys()
                checkpoint_seq = (
                    await conn.scalar(sa.select(table.c.last_commit_seq).filter_by(**scope))
                    if since_commit_seq is None and use_checkpoint
                    else None
                )
            if since_commit_seq is None:
                since_commit_seq = max(checkpoint_seq or 0, run["wiki_commit_seq"])
        elif since_commit_seq is None and use_checkpoint:
            async with workspace_tx(self.app_db, self.workspace_id, self.user_id) as conn:
                since_commit_seq = await conn.scalar(
                    sa.select(table.c.last_commit_seq).filter_by(**scope)
                )
        async with self.worker_db.connect() as conn:
            result = await query.query_changes(
                conn,
                canonical_key=key,
                canonical_keys=member_keys,
                since_commit_seq=since_commit_seq or 0,
                limit=limit,
            )
        next_seq = result["next_since_commit_seq"]
        if advance_checkpoint and 0 < next_seq <= result["latest_commit_seq"]:
            async with workspace_tx(self.app_db, self.workspace_id, self.user_id) as conn:
                insert = pg.insert(table).values(
                    **scope, last_commit_seq=next_seq, reviewed_at=utc_now()
                )
                await conn.execute(
                    insert.on_conflict_do_update(
                        index_elements=list(table.primary_key),
                        set_={
                            "last_commit_seq": insert.excluded.last_commit_seq,
                            "reviewed_at": insert.excluded.reviewed_at,
                        },
                        where=table.c.last_commit_seq < insert.excluded.last_commit_seq,
                    )
                )
        return result

    async def _entity_id(self, symbol: str) -> UUID:
        async with self.worker_db.connect() as conn:
            key, entity = await query.resolve_entity_key(conn, symbol)
        if entity is None:
            raise ToolError(f"No wiki entity exists for {key}.", code="wiki_entity_not_found")
        return entity["id"]

    async def _notes(self, entity_id: UUID) -> list[Row]:
        async with workspace_tx(self.app_db, self.workspace_id, self.user_id) as conn:
            return await query.fetch_notes(conn, self.workspace_id, entity_id)

    async def read_notes(self, symbol: str) -> list[Row]:
        return await self._notes(await self._entity_id(symbol))

    async def write_note(
        self,
        symbol: str,
        body_markdown: str,
        *,
        section_key: str | None = None,
        source_refs: tuple[str, ...] = (),
    ) -> Row:
        if not body_markdown.strip():
            raise ToolError("Provide a nonempty wiki note.")
        if section_key is not None and section_key not in ("key_metrics", *query.BRIEF_SECTIONS):
            raise ToolError("Use an existing wiki brief section key.")
        entity_id = await self._entity_id(symbol)
        table = wiki_workspace_notes
        now = utc_now()
        async with workspace_tx(self.app_db, self.workspace_id, self.user_id) as conn:
            row = (
                (
                    await conn.execute(
                        sa.insert(table)
                        .values(
                            workspace_id=self.workspace_id,
                            id=uuid4(),
                            entity_id=entity_id,
                            section_key=section_key,
                            body_markdown=body_markdown,
                            source_refs=list(source_refs),
                            created_by=self.user_id,
                            created_at=now,
                            updated_at=now,
                        )
                        .returning(table)
                    )
                )
                .mappings()
                .one()
            )
        return query.json_row(row)

    async def record_tool_fetch(
        self, tool_name: str, args: Row, result_payload: Row, *, as_of: str | None = None
    ) -> None:
        try:
            sector = financial_group = None
            if tool_name == "data.market.bist":
                dataset = result_payload["dataset"]
                if dataset not in ("profile", "income_statement", "balance_sheet"):
                    return
                if dataset != "profile":
                    async with self.worker_db.connect() as conn:
                        _, entity = await query.resolve_entity_key(conn, result_payload["symbol"])
                    sector = entity["sector"] if entity else None
                    financial_group = entity.get("financial_group") if entity else None
            batch = self._tool_batch(tool_name, args, result_payload, sector, financial_group)
            if batch is None:
                return
            async with self.worker_db.begin() as conn:
                await self.sources.ingestion.ingest_batch(conn, batch, update_coverage=False)
            await self.sources.enqueue_dirty({entity.canonical_key for entity in batch.entities})
        except Exception as exc:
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
            case "data.market.bist" if payload["dataset"] in ("income_statement", "balance_sheet"):
                batch = adapters.normalize_bist_statements(
                    payload["symbol"],
                    financial_group=args.get("financial_group") or financial_group,
                    sector=sector,
                    cadence=args.get("cadence", "annual"),
                    income_rows=payload["rows"] if payload["dataset"] == "income_statement" else [],
                    balance_rows=payload["rows"] if payload["dataset"] == "balance_sheet" else [],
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


def _scan_uuid(scan_id: str) -> UUID:
    try:
        return UUID(str(scan_id))
    except ValueError:
        raise ToolError("Use a valid saved scan ID.") from None
