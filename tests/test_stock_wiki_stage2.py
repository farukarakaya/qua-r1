# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import unittest
from datetime import date, datetime, timedelta
from decimal import Decimal
from functools import partial
from unittest.mock import AsyncMock, call
from uuid import UUID, uuid4

import httpx
import sqlalchemy as sa
from dbos import DBOSClient

from tests.saas_pg_helpers import provision_test_workspace, setup_test_postgres
from trading_r1.assembly import builtin_skill_registry, catalog_tool_registry
from trading_r1.contract.spec import ToolError
from trading_r1.runtime.sources import source_scope
from trading_r1.runtime.taxonomy import classify_issues
from trading_r1.saas.app import create_hosted_app
from trading_r1.saas.config import DEFAULT_PILOT_TOOLS, HostedConfig
from trading_r1.saas.db import (
    create_hosted_async_engine,
    normalize_sqlalchemy_url,
    utc_now,
    workspace_tx,
)
from trading_r1.saas.models import wiki_saved_scans, wiki_scan_runs
from trading_r1.saas.wiki import adapters, models
from trading_r1.saas.wiki.ingestion import IngestBatch, IngestionService, IngestResult
from trading_r1.saas.wiki.jobs import REFRESH_WORKFLOW_NAME, enqueue_refresh_batch
from trading_r1.saas.wiki.scans import resolve_active_members
from trading_r1.saas.wiki.service import SourceRefresher, WikiService
from trading_r1.tools.data.market import MARKET_DATA_SPECS, wiki
from trading_r1.tools.data.wiki_port import ScanDefinition, WikiPort, wiki_scope
from trading_r1.tools.web.cache import FetchCache

SCAN_TOOL = "data.market.wiki_scan"
FAMILY = "financial_statements"
CURRENT = "2026Q3"
PRIOR = "2025Q3"


class WikiStage2UnitTests(unittest.IsolatedAsyncioTestCase):
    def test_normalize_bist_index_roster_preserves_and_closes_memberships(self) -> None:
        first, second = date(2026, 7, 1), date(2026, 10, 1)
        batch = adapters.normalize_bist_index_roster(
            " xu100.is ",
            [{"symbol": "thyao.is", "name": " Turkish Airlines "}, {"symbol": "xist:sise"}],
            as_of_date=second,
            existing_members={"XIST:THYAO": first, "XIST:AKBNK": first},
        )
        self.assertEqual(
            [(e.canonical_key, e.entity_kind, e.name) for e in batch.entities],
            [
                ("XIST:XU100", "index", "BIST 100"),
                ("XIST:SISE", "company", "SISE"),
                ("XIST:THYAO", "company", "Turkish Airlines"),
            ],
        )
        self.assertEqual(
            {
                (row.universe_key, row.member_key): (row.effective_from, row.effective_to)
                for row in batch.universe_memberships
            },
            {
                ("XIST:XU100", "XIST:AKBNK"): (first, second),
                ("XIST:XU100", "XIST:SISE"): (second, None),
                ("XIST:XU100", "XIST:THYAO"): (first, None),
            },
        )

    def test_normalize_bist_index_roster_rejects_empty_roster(self) -> None:
        with self.assertRaisesRegex(ToolError, "no index constituents for XIST:XU100"):
            adapters.normalize_bist_index_roster("XU100", [])

    def test_scan_tool_is_in_market_taxonomy_and_pilot_allowlist(self) -> None:
        self.assertIsNone(catalog_tool_registry(use_istfin=True).get(SCAN_TOOL))
        registry = catalog_tool_registry(use_istfin=True, use_wiki=True)
        self.assertEqual(classify_issues(registry, builtin_skill_registry()), [])
        spec = registry.get(SCAN_TOOL)
        self.assertIsNotNone(spec)
        self.assertEqual(spec.display_name, SCAN_TOOL)
        self.assertIn(spec, wiki.WIKI_SPECS)
        self.assertNotIn(spec, MARKET_DATA_SPECS)
        self.assertIn(SCAN_TOOL, DEFAULT_PILOT_TOOLS)

    async def test_scan_tool_requires_wiki_scope(self) -> None:
        handler = next(spec.handler for spec in wiki.WIKI_SPECS if spec.display_name == SCAN_TOOL)
        with self.assertRaisesRegex(ToolError, "requires a hosted workspace") as error:
            await handler(wiki.ScanRequest())
        self.assertEqual(error.exception.code, "wiki_unavailable")

    async def test_scan_tool_forwards_definition_and_pins_both_revisions(self) -> None:
        handler = next(spec.handler for spec in wiki.WIKI_SPECS if spec.display_name == SCAN_TOOL)
        scan_id = str(uuid4())
        as_of = date(2026, 11, 2)
        definition = ScanDefinition(membership_as_of=as_of, min_change=Decimal("5"), limit=3)
        url = "https://example.test/statements/THYAO"
        revisions = [
            {"id": str(uuid4()), "url": url, "title": title, "revision_key": revision}
            for title, revision in (("Current quarter", "current"), ("Prior quarter", "prior"))
        ]
        port = AsyncMock(spec=WikiPort)
        port.run_scan.return_value = {
            "definition": definition.model_dump(mode="json"),
            "membership_as_of": as_of.isoformat(),
            "wiki_commit_seq": 11,
            "comparable_count": 1,
            "coverage_summary": {
                "total_members": 1,
                "comparable": 1,
                "inapplicable": 0,
                "awaiting_filings": 0,
                "stale_refresh_queued": 0,
                "provider_error": 0,
            },
            "matches": [
                {
                    "canonical_key": "XIST:THYAO",
                    "period_end": "2026-09-30",
                    "reporting_basis": "XI_29",
                    "value": "0.25",
                    "unit": "ratio",
                    "prior_period_end": "2025-09-30",
                    "prior_value": "0.15",
                    "change": "10",
                    "change_unit": "pct_points",
                    "source_revision_ids": [revision["id"] for revision in revisions],
                }
            ],
            "exclusions": [],
            "source_revisions": revisions,
        }
        request = wiki.ScanRequest(
            **definition.model_dump(exclude_unset=True), save_as="bist100-margin", scan_id=scan_id
        )
        cache = FetchCache()
        with wiki_scope(port), source_scope(cache):
            result = await handler(request)

        port.run_scan.assert_awaited_once_with(
            definition, save_as="bist100-margin", scan_id=scan_id
        )
        forwarded = port.run_scan.await_args.args[0]
        self.assertEqual(
            forwarded.model_dump(exclude_unset=True), definition.model_dump(exclude_unset=True)
        )
        self.assertEqual(
            [(c.index, c.url, c.revision_tag, c.wiki_source_revision_id) for c in cache.citations],
            [(i, url, row["revision_key"], row["id"]) for i, row in enumerate(revisions, 1)],
        )
        self.assertEqual(
            [source["citation"] for source in result.payload["source_revisions"]], [1, 2]
        )
        self.assertEqual(
            result.payload["matches"][0]["source_revision_ids"], [row["id"] for row in revisions]
        )


class WikiStage2PostgresTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._admin_url, cls._api_url, cls._worker_url = setup_test_postgres(cls)

    def setUp(self) -> None:
        self.api = create_hosted_async_engine(self._api_url, pool_size=1, max_overflow=0)
        self.worker = create_hosted_async_engine(self._worker_url, pool_size=1, max_overflow=0)
        self.addAsyncCleanup(self.api.dispose)
        self.addAsyncCleanup(self.worker.dispose)
        self.ingestion = IngestionService()
        self.now = utc_now()
        self.as_of = date(2026, 10, 1)
        suffix = uuid4().hex[:8].upper()
        self.universe = f"XIST:I{suffix}"
        self.definition = ScanDefinition(universe_key=self.universe, membership_as_of=self.as_of)
        self.symbols = [f"XIST:W{suffix}{i:02}" for i in range(11)]
        self.roster_fetch = AsyncMock(side_effect=AssertionError("Unexpected roster refresh"))
        self.statement_fetch = AsyncMock(side_effect=AssertionError("Unexpected statement refresh"))
        self.addCleanup(self.roster_fetch.assert_not_awaited)
        self.fetchers = {"index_roster": self.roster_fetch, FAMILY: self.statement_fetch}

    def _provision(self, name: str) -> tuple[UUID, UUID, str]:
        return provision_test_workspace(self._admin_url, "wiki-stage2", name)

    def _service(
        self, workspace: UUID, user: UUID, *, enqueue_refresh: AsyncMock | None = None
    ) -> WikiService:
        return WikiService(
            self.worker,
            app_db=self.api,
            workspace_id=workspace,
            user_id=user,
            fetchers=self.fetchers,
            enqueue_refresh=enqueue_refresh,
        )

    def _roster(self, symbols: list[str]) -> IngestBatch:
        return adapters.normalize_bist_index_roster(
            self.universe,
            [{"symbol": symbol} for symbol in symbols],
            as_of_date=self.as_of,
            checked_at=self.now,
        )

    def _statement(
        self,
        symbol: str,
        margins: dict[str, int],
        *,
        basis: str = "XI_29",
        checked_at: datetime | None = None,
    ) -> IngestBatch:
        return adapters.normalize_bist_statements(
            symbol,
            financial_group=basis,
            sector=None,
            income_rows=[
                {"period": quarter, "revenue": 100, "operating_profit": profit}
                for quarter, profit in margins.items()
            ],
            checked_at=checked_at or self.now,
        )

    def _filing(self, symbol: str, title: str) -> IngestBatch:
        return adapters.normalize_istfin_disclosures(
            symbol,
            [
                {
                    "id": int(uuid4().hex[:14], 16),
                    "title": title,
                    "type": "FR",
                    "symbols": [symbol],
                    "published_at": (self.now - timedelta(days=14)).isoformat(),
                }
            ],
            checked_at=self.now,
        )

    async def _ingest(self, *batches: IngestBatch) -> list[IngestResult]:
        async with self.worker.begin() as conn:
            return [await self.ingestion.ingest_batch(conn, batch) for batch in batches]

    def _stale_statements(self, members: list[str]) -> list[IngestBatch]:
        expired = self.now - timedelta(days=8)
        return [
            self._statement(symbol, {PRIOR: 10, CURRENT: 16}, checked_at=expired)
            for symbol in members
        ]

    async def test_xu100_scans_use_membership_on_each_side_of_rebalance(self) -> None:
        universe = "XIST:XU100"
        # Use a historical interval before live rosters and remove these memberships on exit.
        d1, d2 = date(2000, 1, 1), date(2000, 4, 1)
        a, b, c, d = self.symbols[:4]
        membership = models.universe_memberships
        member_ids = sa.select(models.entities.c.id).where(
            models.entities.c.canonical_key.in_([a, b, c, d])
        )
        universe_id = (
            sa.select(models.entities.c.id)
            .where(models.entities.c.canonical_key == universe)
            .scalar_subquery()
        )
        fixture_rows = (membership.c.universe_entity_id == universe_id) & (
            membership.c.member_entity_id.in_(member_ids)
        )

        async def clear_memberships() -> None:
            async with self.worker.begin() as conn:
                await conn.execute(membership.delete().where(fixture_rows))

        self.addAsyncCleanup(clear_memberships)
        await self._ingest(
            adapters.normalize_bist_index_roster(
                universe, [{"symbol": s} for s in (a, b, c)], as_of_date=d1, checked_at=self.now
            ),
            *(self._statement(s, {PRIOR: 10, CURRENT: 20}) for s in (a, b, c, d)),
        )
        async with self.worker.begin() as conn:
            existing_members = await resolve_active_members(conn, universe, d1)
            self.assertEqual(existing_members, {a: d1, b: d1, c: d1})
            await self.ingestion.ingest_batch(
                conn,
                adapters.normalize_bist_index_roster(
                    universe,
                    [{"symbol": s} for s in (a, b, d)],
                    existing_members=existing_members,
                    as_of_date=d2,
                    checked_at=self.now,
                ),
            )
            entities = models.entities
            rows = await conn.execute(
                sa.select(
                    entities.c.canonical_key, membership.c.effective_from, membership.c.effective_to
                )
                .join_from(membership, entities, entities.c.id == membership.c.member_entity_id)
                .where(fixture_rows)
            )
            self.assertCountEqual(
                [tuple(row) for row in rows],
                [(a, d1, None), (b, d1, None), (c, d1, d2), (d, d2, None)],
            )

        service = self._service(*self._provision("rebalance")[:2])
        for as_of, expected in ((d1, [a, b, c]), (d2, [a, b, d])):
            with self.subTest(as_of=as_of):
                result = await service.run_scan(
                    ScanDefinition(universe_key=universe, membership_as_of=as_of)
                )
                self.assertEqual(result["membership_as_of"], as_of.isoformat())
                self.assertEqual(result["coverage_summary"]["total_members"], 3)
                self.assertEqual([row["canonical_key"] for row in result["matches"]], expected)
        self.statement_fetch.assert_not_awaited()

    async def test_scan_accounts_for_five_buckets_and_ranks_yoy_margin(self) -> None:
        modest, strong, bank, pending, failed, *stale = self.symbols
        modest_batch = self._statement(modest, {PRIOR: 25, CURRENT: 31})
        strong_batch = self._statement(strong, {PRIOR: 8, CURRENT: 23})
        _, modest_ingest, strong_ingest, *_ = await self._ingest(
            self._roster([modest, strong, bank, pending, failed, *stale]),
            modest_batch,
            strong_batch,
            self._statement(bank, {PRIOR: 18, CURRENT: 35}, basis="UFRS"),
            self._statement(pending, {CURRENT: 19}),
            self._statement(failed, {"2024Q3": 10, PRIOR: 80}),
            *self._stale_statements(stale),
        )
        error_message = "Statement provider is unavailable."
        async with self.worker.begin() as conn:
            await self.ingestion.record_coverage_failure(
                conn,
                provider="borsapy",
                data_family=FAMILY,
                subject_key=failed,
                error_code="wiki_provider_error",
                error_message=error_message,
                checked_at=self.now,
            )

        enqueue = AsyncMock()
        service = self._service(*self._provision("buckets")[:2], enqueue_refresh=enqueue)
        result = await service.run_scan(self.definition)
        summary = result["coverage_summary"]
        self.assertEqual(
            summary,
            {
                "total_members": 11,
                "comparable": 2,
                "inapplicable": 1,
                "awaiting_filings": 1,
                "stale_refresh_queued": 6,
                "provider_error": 1,
            },
        )
        self.assertEqual(
            summary["total_members"],
            sum(count for key, count in summary.items() if key != "total_members"),
        )
        self.assertEqual(result["comparable_count"], 2)
        matches = result["matches"]
        self.assertEqual(
            [(row["canonical_key"], Decimal(row["change"]), row["change_unit"]) for row in matches],
            [(strong, Decimal("15"), "pct_points"), (modest, Decimal("6"), "pct_points")],
        )
        self.assertEqual(
            [
                (row["reporting_basis"], row["period_end"], row["prior_period_end"])
                for row in matches
            ],
            [("XI_29", "2026-09-30", "2025-09-30")] * 2,
        )
        self.assertEqual(
            {
                row["canonical_key"]: (
                    row["bucket"],
                    row["reason"],
                    Decimal(row["last_known_value"])
                    if row["last_known_value"] is not None
                    else None,
                )
                for row in result["exclusions"]
            },
            {
                bank: (
                    "inapplicable",
                    "UFRS financial institution: industrial operating margin inapplicable",
                    None,
                ),
                pending: (
                    "awaiting_filings",
                    "Prior-year observation is missing on this basis.",
                    Decimal("0.19"),
                ),
                failed: ("provider_error", error_message, Decimal("0.80")),
                **{key: ("stale_refresh_queued", "expired", Decimal("0.16")) for key in stale},
            },
        )
        expected_revisions = []
        for match, batch, ingested in zip(
            matches, (strong_batch, modest_batch), (strong_ingest, modest_ingest), strict=True
        ):
            ids = [
                str(ingested.source_revision_ids[row.source_key])
                for row in reversed(batch.observations)
                if row.metric_key == "operating_margin"
            ]
            self.assertEqual(match["source_revision_ids"], ids)
            expected_revisions.extend(ids)
        self.assertCountEqual([row["id"] for row in result["source_revisions"]], expected_revisions)

        filtered = await service.run_scan(
            self.definition.model_copy(update={"min_change": Decimal("10")})
        )
        self.assertEqual(filtered["coverage_summary"], summary)
        self.assertEqual(filtered["comparable_count"], 2)
        self.assertEqual(filtered["matches"], [matches[0]])
        self.assertCountEqual(
            [row["id"] for row in filtered["source_revisions"]], matches[0]["source_revision_ids"]
        )
        self.statement_fetch.assert_not_awaited()

    async def test_three_stale_members_refresh_inline(self) -> None:
        members = self.symbols[:3]
        await self._ingest(self._roster(members), *self._stale_statements(members))
        self.statement_fetch.side_effect = lambda key: self._statement(
            key, {PRIOR: 10, CURRENT: 28}
        )
        enqueue = AsyncMock()
        service = self._service(*self._provision("inline")[:2], enqueue_refresh=enqueue)

        result = await service.run_scan(self.definition)

        enqueue.assert_not_awaited()
        self.assertCountEqual(self.statement_fetch.await_args_list, [call(key) for key in members])
        self.assertEqual(result["coverage_summary"]["stale_refresh_queued"], 0)
        self.assertEqual(result["comparable_count"], 3)
        self.assertEqual(result["exclusions"], [])
        self.assertEqual(
            [(row["canonical_key"], Decimal(row["change"])) for row in result["matches"]],
            [(key, Decimal("18")) for key in members],
        )

    async def test_seven_stale_members_enqueue_one_dbos_job_without_inline_fetches(self) -> None:
        members = self.symbols[:7]
        await self._ingest(self._roster(members), *self._stale_statements(members))
        client = DBOSClient(system_database_url=normalize_sqlalchemy_url(self._api_url))
        self.addCleanup(client.destroy)
        queue = f"wiki_refresh_{uuid4().hex}"
        enqueue = AsyncMock(wraps=partial(enqueue_refresh_batch, client, queue))
        service = self._service(*self._provision("background")[:2], enqueue_refresh=enqueue)

        result = await service.run_scan(self.definition)

        self.statement_fetch.assert_not_awaited()
        enqueue.assert_awaited_once()
        self.assertEqual(enqueue.await_args.kwargs["symbols"], members)
        self.assertEqual(enqueue.await_args.kwargs["data_family"], FAMILY)
        self.assertEqual(result["coverage_summary"]["stale_refresh_queued"], 7)
        self.assertEqual(result["comparable_count"], 0)
        self.assertEqual(result["matches"], [])
        [job] = await client.list_queued_workflows_async(queue_name=queue)
        self.assertEqual((job.name, job.status), (REFRESH_WORKFLOW_NAME, "ENQUEUED"))
        queued_members, queued_family = job.input["args"]
        self.assertEqual(queued_members, members)
        self.assertEqual(queued_family, FAMILY)

    async def test_saved_scan_changes_follow_commit_cutoff_and_universe(self) -> None:
        matched, member, outsider = self.symbols[:3]
        _, _, earlier = await self._ingest(
            self._roster([matched, member]),
            self._statement(member, {"2026Q2": 15}),
            self._statement(matched, {"2025Q2": 10, "2026Q2": 20}),
        )
        service = self._service(*self._provision("changes")[:2])
        saved = await service.run_scan(self.definition, save_as="bist100-margin")
        cutoff = saved["wiki_commit_seq"]
        self.assertEqual(cutoff, earlier.commit_seq)
        self.assertEqual([row["canonical_key"] for row in saved["matches"]], [matched])
        self.assertEqual([row["canonical_key"] for row in saved["exclusions"]], [member])

        late_filing = self._filing(member, "Late quarterly filing")
        late_event, late_observations, _, _ = await self._ingest(
            late_filing,
            self._statement(member, {CURRENT: 30}),
            self._filing(outsider, "Unrelated quarterly filing"),
            self._statement(outsider, {CURRENT: 55}),
        )
        changes = await service.list_changes(scan_id=saved["scan_id"])
        self.assertEqual(changes["since_commit_seq"], cutoff)
        self.assertFalse(changes["has_more"])
        [event] = changes["events"]
        self.assertEqual(event["primary_filing_key"], late_filing.events[0].primary_filing_key)
        self.assertEqual(event["commit_seq"], late_event.commit_seq)
        self.assertGreater(event["commit_seq"], cutoff)
        observations = changes["observations"]
        self.assertCountEqual(
            [(row["metric_key"], row["period_end"], row["commit_seq"]) for row in observations],
            [
                (metric, "2026-09-30", late_observations.commit_seq)
                for metric in ("revenue", "operating_profit", "operating_margin")
            ],
        )
        self.assertTrue(all(row["commit_seq"] > cutoff for row in observations))
        self.statement_fetch.assert_not_awaited()

    async def test_scan_http_routes_and_rls_isolate_workspace_rows(self) -> None:
        ws_a, user_a, subject_a = self._provision("alpha")
        ws_b, user_b, subject_b = self._provision("beta")
        member = self.symbols[0]
        await self._ingest(
            self._roster([member]), self._statement(member, {PRIOR: 12, CURRENT: 21})
        )
        saved = await self._service(ws_a, user_a).run_scan(
            self.definition, save_as="bist100-margin"
        )
        self.statement_fetch.assert_not_awaited()

        for table, key in ((wiki_saved_scans, "scan_id"), (wiki_scan_runs, "run_id")):
            query = sa.select(table.c.id).where(table.c.id == UUID(saved[key]))
            async with workspace_tx(self.api, ws_a, user_a) as conn:
                self.assertEqual(await conn.scalar(query), UUID(saved[key]))
            async with workspace_tx(self.api, ws_b, user_b) as conn:
                self.assertIsNone(await conn.scalar(query))

        config = HostedConfig(
            database_url=self._api_url,
            session_secret="test-hosted-secret-32bytes-minimum!!",
            cookie_secure=False,
            dev_auth_enabled=True,
            app_origin="http://testserver",
            engine_mode="stub",
        )
        app = create_hosted_app(config, engine=self.api)
        path_a = f"/api/v1/workspaces/{ws_a}/wiki/scans"
        path_b = f"/api/v1/workspaces/{ws_b}/wiki/scans"
        suffix = f"/{saved['scan_id']}/runs/{saved['run_id']}"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=config.app_origin,
            headers={"Origin": config.app_origin},
        ) as client:
            login = await client.post(
                "/api/v1/auth/dev-login", json={"subject": subject_a, "display_name": subject_a}
            )
            self.assertEqual(login.status_code, 200, login.text)
            listing = await client.get(path_a)
            self.assertEqual(listing.status_code, 200, listing.text)
            self.assertEqual(
                [(row["id"], row["name"]) for row in listing.json()["scans"]],
                [(saved["scan_id"], "bist100-margin")],
            )
            detail = await client.get(path_a + suffix)
            self.assertEqual(detail.status_code, 200, detail.text)
            run = detail.json()
            self.assertEqual(run["id"], saved["run_id"])
            self.assertEqual(run["wiki_commit_seq"], saved["wiki_commit_seq"])
            self.assertEqual(run["results"]["member_keys"], [member])
            self.assertEqual(run["results"]["matches"], saved["matches"])

            client.cookies.clear()
            login = await client.post(
                "/api/v1/auth/dev-login", json={"subject": subject_b, "display_name": subject_b}
            )
            self.assertEqual(login.status_code, 200, login.text)
            for path in (path_a, path_a + suffix, path_b + suffix):
                response = await client.get(path)
                self.assertEqual(response.status_code, 404, response.text)
            listing = await client.get(path_b)
            self.assertEqual(listing.status_code, 200, listing.text)
            self.assertEqual(listing.json(), {"scans": []})

    async def test_source_refresher_replays_identical_payload_without_duplicates(self) -> None:
        symbol = self.symbols[0]
        margins = {PRIOR: 12, CURRENT: 22}
        first = self._statement(symbol, margins, checked_at=self.now - timedelta(days=8))
        second = self._statement(symbol, margins)
        fetch = AsyncMock(side_effect=[first, second])
        refresher = SourceRefresher(self.worker, fetchers={FAMILY: fetch})
        revisions, observations, entities = (
            models.source_revisions,
            models.observations,
            models.entities,
        )
        source_query = sa.select(
            revisions.c.id, revisions.c.external_id, revisions.c.revision_key
        ).where(
            revisions.c.external_id.in_([source.external_id for source in first.source_revisions])
        )
        obs_query = (
            sa.select(
                observations.c.id, observations.c.source_revision_id, observations.c.superseded_by
            )
            .join(entities, entities.c.id == observations.c.entity_id)
            .where(entities.c.canonical_key == symbol)
        )
        loop = asyncio.get_running_loop()
        self.assertIsNone(await refresher.refresh_subject(symbol, FAMILY, loop.time() + 5))
        async with self.worker.connect() as conn:
            initial_sources = (await conn.execute(source_query)).all()
            initial_observations = (await conn.execute(obs_query)).all()
            initial_coverage = (await refresher.coverage(conn, symbol))[FAMILY]
        self.assertIsNone(await refresher.refresh_subject(symbol, FAMILY, loop.time() + 5))
        async with self.worker.connect() as conn:
            current_sources = (await conn.execute(source_query)).all()
            current_observations = (await conn.execute(obs_query)).all()
            current_coverage = (await refresher.coverage(conn, symbol))[FAMILY]

        self.assertEqual(fetch.await_args_list, [call(symbol), call(symbol)])
        self.assertCountEqual(current_sources, initial_sources)
        self.assertCountEqual(
            [(row.external_id, row.revision_key) for row in current_sources],
            [(source.external_id, source.revision_key) for source in first.source_revisions],
        )
        self.assertCountEqual(current_observations, initial_observations)
        self.assertEqual(len(current_observations), len(first.observations))
        self.assertCountEqual(
            [row.source_revision_id for row in current_observations],
            [row.id for row in current_sources],
        )
        self.assertTrue(all(row.superseded_by is None for row in current_observations))
        self.assertGreater(current_coverage["last_checked_at"], initial_coverage["last_checked_at"])
        self.assertEqual(current_coverage["last_commit_seq"], initial_coverage["last_commit_seq"])

    async def test_default_scan_aligns_single_target_period_and_allows_mixed_explicitly(
        self,
    ) -> None:
        june_a, june_b, march_laggard, bank = self.symbols[:4]
        await self._ingest(
            self._roster([june_a, june_b, march_laggard, bank]),
            self._statement(june_a, {"2025Q2": 10, "2026Q2": 15}),
            self._statement(june_b, {"2025Q2": 12, "2026Q2": 14}),
            self._statement(march_laggard, {"2025Q1": 5, "2026Q1": 25}),
            self._statement(bank, {"2025Q1": 10, "2026Q1": 20}, basis="UFRS"),
        )
        service = self._service(*self._provision("periods")[:2])
        aligned = await service.run_scan(self.definition)
        self.assertEqual(aligned["target_period_end"], "2026-06-30")
        self.assertEqual(
            aligned["coverage_summary"],
            {
                "total_members": 4,
                "comparable": 2,
                "inapplicable": 1,
                "awaiting_filings": 1,
                "stale_refresh_queued": 0,
                "provider_error": 0,
            },
        )
        self.assertEqual([row["canonical_key"] for row in aligned["matches"]], [june_a, june_b])
        exclusions = {row["canonical_key"]: row for row in aligned["exclusions"]}
        self.assertEqual(exclusions[march_laggard]["bucket"], "awaiting_filings")
        self.assertEqual(exclusions[march_laggard]["last_known_period_end"], "2026-03-31")
        self.assertEqual(exclusions[bank]["bucket"], "inapplicable")

        mixed = await service.run_scan(
            ScanDefinition(
                universe_key=self.universe,
                membership_as_of=self.as_of,
                allow_mixed_periods=True,
            )
        )
        self.assertIsNone(mixed["target_period_end"])
        self.assertEqual(mixed["coverage_summary"]["comparable"], 3)
        self.assertEqual(
            [row["canonical_key"] for row in mixed["matches"]], [march_laggard, june_a, june_b]
        )

    async def test_stale_statement_error_retries_after_backoff_during_scan(self) -> None:
        symbol = self.symbols[0]
        await self._ingest(self._roster([symbol]))
        async with self.worker.begin() as conn:
            await self.ingestion.record_coverage_failure(
                conn,
                provider="borsapy",
                data_family=FAMILY,
                subject_key=symbol,
                error_code="wiki_provider_error",
                error_message="Transient outage.",
                checked_at=self.now - timedelta(days=5),
            )
        self.statement_fetch.side_effect = lambda key: self._statement(
            key, {PRIOR: 10, CURRENT: 18}, checked_at=utc_now()
        )
        service = self._service(*self._provision("retry-error")[:2])
        result = await service.run_scan(self.definition)
        self.statement_fetch.assert_awaited_once_with(symbol)
        self.assertEqual(result["coverage_summary"]["comparable"], 1)
        self.assertEqual(result["coverage_summary"]["provider_error"], 0)
        self.assertEqual(result["matches"][0]["canonical_key"], symbol)
