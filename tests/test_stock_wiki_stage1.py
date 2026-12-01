# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json
import unittest
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from decimal import Decimal
from email.utils import format_datetime
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import httpx
import sqlalchemy as sa
from dbos import DBOSClient
from openai import APIStatusError, RateLimitError
from sqlalchemy.exc import IntegrityError, ProgrammingError

from tests.saas_pg_helpers import provision_test_workspace, setup_test_postgres
from trading_r1.assembly import builtin_skill_registry, catalog_tool_registry
from trading_r1.contract.spec import ToolError
from trading_r1.providers.base import AssistantTurn
from trading_r1.runtime.taxonomy import classify_issues
from trading_r1.saas.app import create_hosted_app
from trading_r1.saas.config import DEFAULT_PILOT_TOOLS, HostedConfig
from trading_r1.saas.db import (
    create_hosted_async_engine,
    normalize_sqlalchemy_url,
    utc_now,
    workspace_tx,
)
from trading_r1.saas.models import (
    session_sources,
    wiki_review_checkpoints,
    wiki_workspace_notes,
    workspace_quota_periods,
)
from trading_r1.saas.wiki import adapters, jobs, models
from trading_r1.saas.wiki.briefs import BriefWriter
from trading_r1.saas.wiki.budget import reserve_platform_tokens, settle_platform_tokens
from trading_r1.saas.wiki.freshness import _latest_close
from trading_r1.saas.wiki.ingestion import IngestBatch, IngestionService
from trading_r1.saas.wiki.service import WikiService
from trading_r1.tools.data import bist
from trading_r1.tools.data.market import bist_data, istfin, wiki
from trading_r1.tools.data.wiki_port import WikiPort, current_wiki_port, wiki_scope


class WikiStage1UnitTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.registry = catalog_tool_registry(use_istfin=True, use_wiki=True)

    def test_full_catalog_taxonomy_includes_pilot_wiki_tools(self) -> None:
        self.assertEqual(classify_issues(self.registry, builtin_skill_registry()), [])
        for name in ("data.market.wiki_brief", "data.market.wiki_changes", "data.market.wiki_note"):
            with self.subTest(tool=name):
                spec = self.registry.get(name.replace(".", "_"))
                self.assertIsNotNone(spec)
                self.assertEqual(spec.display_name, name)
                self.assertIn(name, DEFAULT_PILOT_TOOLS)

    async def test_note_rejects_blank_writes(self) -> None:
        handler = self.registry.get("data.market.wiki_note").handler
        port = AsyncMock(spec=WikiPort)
        with wiki_scope(port):
            for body in (None, "", " \t\n"):
                request = wiki.NoteRequest(symbol="THYAO", action="write", body_markdown=body)
                with self.subTest(body=body), self.assertRaisesRegex(ToolError, "body_markdown"):
                    await handler(request)
        port.write_note.assert_not_awaited()
        port.read_notes.assert_not_awaited()

    async def test_note_forwards_writes_and_reads(self) -> None:
        handler = self.registry.get("data.market.wiki_note").handler
        symbol = "XIST:THYAO"
        note = {"body_markdown": "Review the restatement.", "section_key": "latest_earnings"}
        source_id = str(uuid4())
        port = AsyncMock(spec=WikiPort)
        port.write_note.return_value = note
        port.read_notes.return_value = [note]
        with wiki_scope(port):
            written = await handler(
                wiki.NoteRequest(symbol=symbol, action="write", source_refs=[source_id], **note)
            )
            read = await handler(wiki.NoteRequest(symbol=symbol))
        port.write_note.assert_awaited_once_with(
            symbol, note["body_markdown"], section_key="latest_earnings", source_refs=(source_id,)
        )
        port.read_notes.assert_awaited_once_with(symbol)
        self.assertEqual(written.payload, {"notes": [note]})
        self.assertEqual(read.payload, {"notes": [note]})

    async def test_changes_forwards_paging_and_checkpoint_options(self) -> None:
        handler = self.registry.get("data.market.wiki_changes").handler
        port = AsyncMock(spec=WikiPort)
        port.list_changes.return_value = {
            "canonical_key": "XIST:THYAO",
            "since_commit_seq": 5,
            "latest_commit_seq": 10,
            "next_since_commit_seq": 8,
            "has_more": True,
            "events": [{"commit_seq": 8, "title": "Corrected filing"}],
            "observations": [],
        }
        with wiki_scope(port):
            result = await handler(
                wiki.ChangesRequest(
                    symbol="THYAO.IS", since_commit_seq=5, advance_checkpoint=True, limit=1
                )
            )
        port.list_changes.assert_awaited_once_with(
            symbol="THYAO.IS", since_commit_seq=5, advance_checkpoint=True, limit=1
        )
        self.assertEqual(result.payload, port.list_changes.return_value)

    async def test_istfin_news_writes_through_only_with_wiki_scope(self) -> None:
        port = AsyncMock(spec=WikiPort)
        request = istfin.NewsRequest(symbols=["THYAO.IS"], types=["FR"], limit=1)
        published_at = "2026-10-15T14:00:00+03:00"
        output = istfin.NewsOutput(
            items=[
                istfin.Disclosure(
                    id=912345,
                    title="Quarterly filing",
                    type="FR",
                    symbols=["THYAO"],
                    published_at=published_at,
                    is_update=False,
                    is_correction=False,
                )
            ],
            coverage=istfin.Coverage(narrowed=False),
        )
        with patch.object(istfin, "fetch_news", side_effect=lambda _: output.model_copy(deep=True)):
            with wiki_scope(port):
                hosted = await istfin._news(request)
            self.assertIsNone(current_wiki_port())
            standalone = await istfin._news(request)

        port.record_tool_fetch.assert_awaited_once_with(
            "data.market.istfin_news",
            request.model_dump(mode="json"),
            hosted.payload,
            as_of=published_at,
        )
        self.assertEqual(standalone.payload, hosted.payload)
        self.assertEqual(standalone.provenance, hosted.provenance)
        self.assertEqual(standalone.payload["items"][0]["symbols"], ["XIST:THYAO"])

    async def test_bist_statements_write_through_only_with_wiki_scope(self) -> None:
        port = AsyncMock(spec=WikiPort)
        request = bist_data.BistDataRequest(
            symbol="THYAO.IS", dataset="income_statement", cadence="quarterly"
        )
        rows = [{"Item": "Hasılat", "2026Q2": 100}]
        with patch.object(bist_data.bist, "run", return_value=(rows, "Provider")):
            with wiki_scope(port):
                hosted = await bist_data._handler(request)
            self.assertIsNone(current_wiki_port())
            standalone = await bist_data._handler(request)

        port.record_tool_fetch.assert_awaited_once_with(
            "data.market.bist", request.model_dump(mode="json"), hosted.payload
        )
        self.assertEqual(standalone.payload, hosted.payload)
        self.assertEqual(standalone.provenance, hosted.provenance)
        self.assertEqual(standalone.payload["rows"], rows)


class WikiStage1PostgresTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._admin_url, cls._api_url, cls._worker_url = setup_test_postgres(cls)

    def setUp(self) -> None:
        self.api = create_hosted_async_engine(self._api_url, pool_size=1, max_overflow=0)
        self.worker = create_hosted_async_engine(self._worker_url, pool_size=1, max_overflow=0)
        self.addAsyncCleanup(self.api.dispose)
        self.addAsyncCleanup(self.worker.dispose)
        self.symbol = f"W{uuid4().hex[:7].upper()}"
        self.key = f"XIST:{self.symbol}"
        self.now = utc_now()
        self.filing = {
            "id": int(uuid4().hex[:14], 16),
            "title": "Quarterly report",
            "type": "FR",
            "symbols": [self.symbol],
            "published_at": self.now.isoformat(),
        }

    @asynccontextmanager
    async def _client_ctx(self) -> AsyncIterator[httpx.AsyncClient]:
        cfg = HostedConfig(
            database_url=self._api_url,
            migrator_database_url=self._admin_url,
            worker_database_url=self._worker_url,
            session_secret="test-hosted-secret-32bytes-minimum!!",
            cookie_secure=False,
            dev_auth_enabled=True,
            app_origin="http://testserver",
            engine_mode="stub",
        )
        dbos_client = DBOSClient(system_database_url=normalize_sqlalchemy_url(cfg.database_url))
        try:
            app = create_hosted_app(cfg, engine=self.api, dbos_client=dbos_client)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=cfg.app_origin,
                headers={"Origin": cfg.app_origin},
            ) as client:
                yield client
        finally:
            dbos_client.destroy()

    async def _dev_login(self, client: httpx.AsyncClient, subject: str) -> str:
        response = await client.post(
            "/api/v1/auth/dev-login", json={"subject": subject, "display_name": subject}
        )
        self.assertEqual(response.status_code, 200, response.text)
        return str(response.json()["csrf_token"])

    def _provision(self, name: str) -> tuple[UUID, UUID, str]:
        return provision_test_workspace(self._admin_url, "wiki-stage1", name)

    def _statement(self, symbol: str, revenue: int = 100) -> IngestBatch:
        return adapters.normalize_bist_statements(
            symbol,
            financial_group="XI_29",
            sector=None,
            income_rows=[{"period": "2026Q3", "revenue": revenue, "operating_profit": 20}],
            checked_at=utc_now(),
        )

    def _fetchers(self) -> dict[str, AsyncMock]:
        day = _latest_close(self.now.astimezone(bist.istanbul())).date().isoformat()

        def disclosures(symbol: str) -> IngestBatch:
            checked = utc_now()
            return adapters.normalize_istfin_disclosures(
                symbol, [self.filing], checked_at=checked, covered_through=checked
            )

        return {
            "kap_disclosures": AsyncMock(side_effect=disclosures),
            "daily_prices": AsyncMock(
                side_effect=lambda symbol: adapters.normalize_bist_prices(
                    symbol, [{"date": day, "close": 100}], checked_at=utc_now()
                )
            ),
            "daily_ratios": AsyncMock(
                side_effect=lambda symbol: adapters.normalize_istfin_ratios(
                    symbol, [{"day": day, "values": {"pe": 10}}], checked_at=utc_now()
                )
            ),
            "financial_statements": AsyncMock(side_effect=self._statement),
        }

    async def test_qua_api_can_read_but_cannot_mutate_wiki_facts(self) -> None:
        async with self.api.begin() as conn:
            self.assertEqual(await conn.scalar(sa.select(sa.func.current_user())), "qua_api")
            for table in (
                models.entities,
                models.source_revisions,
                models.observations,
                models.brief_sections,
            ):
                with self.subTest(table=table.fullname, operation="select"):
                    await conn.execute(sa.select(table).limit(1))

            for table in (models.entities, models.observations):
                # PostgreSQL checks write privileges even when a statement touches no rows.
                statements = {
                    "insert": sa.insert(table).from_select(
                        list(table.c.keys()), sa.select(table).where(sa.false())
                    ),
                    "update": sa.update(table).where(sa.false()).values(id=table.c.id),
                    "delete": sa.delete(table).where(sa.false()),
                }
                for operation, statement in statements.items():
                    with self.subTest(table=table.fullname, operation=operation):
                        with self.assertRaises(ProgrammingError) as denied:
                            async with conn.begin_nested():
                                await conn.execute(statement)
                        self.assertEqual(denied.exception.orig.sqlstate, "42501")

    async def test_workspace_rls_isolates_notes_and_review_checkpoints(self) -> None:
        ws_a, user_a, _ = self._provision("alpha")
        ws_b, user_b, _ = self._provision("beta")
        async with self.worker.begin() as conn:
            ingest = await IngestionService().ingest_batch(conn, self._statement(self.symbol))
            entity_id = await conn.scalar(
                sa.select(models.entities.c.id).where(models.entities.c.canonical_key == self.key)
            )
        self.assertIsNotNone(ingest.commit_seq)
        self.assertIsNotNone(entity_id)

        notes, checkpoints = wiki_workspace_notes, wiki_review_checkpoints
        for workspace, user, body in ((ws_a, user_a, "Alpha note"), (ws_b, user_b, "Beta note")):
            async with workspace_tx(self.api, workspace, user) as conn:
                await conn.execute(
                    sa.insert(notes).values(
                        workspace_id=workspace,
                        id=uuid4(),
                        entity_id=entity_id,
                        body_markdown=body,
                        created_by=user,
                        created_at=self.now,
                        updated_at=self.now,
                    )
                )
                await conn.execute(
                    sa.insert(checkpoints).values(
                        workspace_id=workspace,
                        user_id=user,
                        scope_kind="entity",
                        scope_key=self.key,
                        last_commit_seq=ingest.commit_seq,
                        reviewed_at=self.now,
                    )
                )

        for table, scope in (
            (notes, notes.c.entity_id == entity_id),
            (checkpoints, checkpoints.c.scope_key == self.key),
        ):
            select = sa.select(table.c.workspace_id).where(scope)
            with self.subTest(table=table.fullname):
                async with workspace_tx(self.api, ws_a, user_a) as conn:
                    self.assertEqual((await conn.scalars(select)).all(), [ws_a])
                    cross_workspace = (scope, table.c.workspace_id == ws_b)
                    updated = await conn.execute(
                        sa.update(table).where(*cross_workspace).values(workspace_id=ws_a)
                    )
                    deleted = await conn.execute(sa.delete(table).where(*cross_workspace))
                    self.assertEqual((updated.rowcount, deleted.rowcount), (0, 0))
                    # Moving an owned row is also blocked by WITH CHECK.
                    with self.assertRaises(ProgrammingError) as denied:
                        async with conn.begin_nested():
                            await conn.execute(
                                sa.update(table).where(scope).values(workspace_id=ws_b)
                            )
                    self.assertEqual(denied.exception.orig.sqlstate, "42501")
                async with workspace_tx(self.api, ws_b, user_b) as conn:
                    self.assertEqual((await conn.scalars(select)).all(), [ws_b])
                async with self.api.connect() as conn:
                    self.assertEqual((await conn.scalars(select)).all(), [])

    async def test_wiki_http_routes_reject_authenticated_nonmembers(self) -> None:
        ws_a, _, _ = self._provision("alpha")
        ws_b, _, subject_b = self._provision("beta")
        async with self._client_ctx() as client:
            await self._dev_login(client, subject_b)
            workspaces = await client.get("/api/v1/workspaces")
            self.assertEqual(workspaces.status_code, 200, workspaces.text)
            self.assertEqual([row["id"] for row in workspaces.json()["workspaces"]], [str(ws_b)])
            for path in ("entities/XIST:THYAO/brief", "changes"):
                with self.subTest(path=path):
                    response = await client.get(f"/api/v1/workspaces/{ws_a}/wiki/{path}")
                    self.assertEqual(response.status_code, 404, response.text)

    async def test_unchanged_forced_recheck_advances_coverage_without_a_commit(self) -> None:
        workspace, user, _ = self._provision("recheck")
        fetchers = self._fetchers()
        service = WikiService(
            self.worker, app_db=self.api, workspace_id=workspace, user_id=user, fetchers=fetchers
        )
        first = await service.read_brief(self.symbol)
        entity_id = UUID(first["entity"]["id"])

        async def draft_with_citation(_entity, _section, inputs):
            refs = (
                [{"source_revision_id": inputs["source_revisions"][0]["id"]}]
                if inputs["source_revisions"]
                else []
            )
            return "Published brief", refs, 20, "stub-wiki"

        writer = BriefWriter(
            self.worker,
            platform_daily_token_budget=1_000_000,
            generator=draft_with_citation,
        )
        pending = [section for section, dirty in first["pending_refresh"].items() if dirty]
        self.assertIn("latest_earnings", pending)
        for section in pending:
            published = await writer.write_section(entity_id, section)
            self.assertEqual(published.status, "published")

        coverage, state = models.source_coverage, models.brief_section_state
        coverage_query = sa.select(coverage).where(coverage.c.subject_key == self.key)
        state_query = (
            sa.select(state).where(state.c.entity_id == entity_id).order_by(state.c.section_key)
        )
        max_commit = sa.select(sa.func.max(models.commits.c.commit_seq))
        async with self.worker.connect() as conn:
            before_seq = await conn.scalar(max_commit)
            before_state = (await conn.execute(state_query)).all()
            before = {row.data_family: row for row in (await conn.execute(coverage_query)).all()}
        self.assertIsNotNone(before_seq)
        self.assertEqual(set(before), set(fetchers))
        self.assertTrue(before_state)
        for row in before_state:
            self.assertIsNotNone(row.current_section_id)
            self.assertIsNone(row.pending_basis_hash)
            self.assertIsNone(row.pending_since)
        for fetch in fetchers.values():
            fetch.assert_awaited_once_with(self.key)
            fetch.reset_mock()

        refreshed = await service.read_brief(self.symbol, force_refresh=True)

        self.assertEqual(refreshed["refresh_errors"], {})
        async with self.worker.connect() as conn:
            self.assertEqual(await conn.scalar(max_commit), before_seq)
            self.assertEqual((await conn.execute(state_query)).all(), before_state)
            after = {row.data_family: row for row in (await conn.execute(coverage_query)).all()}
        self.assertEqual(set(after), set(before))
        for family, fetch in fetchers.items():
            with self.subTest(family=family):
                fetch.assert_awaited_once_with(self.key)
                self.assertGreater(after[family].last_checked_at, before[family].last_checked_at)
                self.assertEqual(after[family].last_commit_seq, before[family].last_commit_seq)
                self.assertEqual(after[family].last_changed_at, before[family].last_changed_at)
        for family in ("kap_disclosures", "financial_statements"):
            with self.subTest(covered_through=family):
                self.assertGreater(after[family].covered_through, before[family].covered_through)

    async def test_kap_fr_correction_refetches_fresh_financial_statements(self) -> None:
        workspace, user, _ = self._provision("correction")
        fetchers = self._fetchers()
        service = WikiService(
            self.worker, app_db=self.api, workspace_id=workspace, user_id=user, fetchers=fetchers
        )
        first = await service.read_brief(self.symbol)
        self.assertTrue(first["freshness"]["financial_statements"]["fresh"])
        statements = fetchers["financial_statements"]
        statements.assert_awaited_once_with(self.key)

        coverage_query = sa.select(models.source_coverage).filter_by(
            provider="borsapy", data_family="financial_statements", subject_key=self.key
        )
        correction = adapters.normalize_istfin_disclosures(
            self.symbol, [{**self.filing, "summary": "Restated revenue.", "is_correction": True}]
        )
        async with self.worker.begin() as conn:
            before = (await conn.execute(coverage_query)).one()
            self.assertIsNone(before.invalidated_at)
            result = await IngestionService().ingest_batch(conn, correction)
            self.assertTrue(result.changed)
            invalidated = (await conn.execute(coverage_query)).one()
        self.assertEqual(invalidated.last_checked_at, before.last_checked_at)
        self.assertGreaterEqual(invalidated.invalidated_at, before.last_checked_at)
        self.assertLess(utc_now() - before.last_checked_at, timedelta(days=7))

        statements.reset_mock()
        statements.side_effect = lambda symbol: self._statement(symbol, revenue=125)
        refreshed = await service.read_brief(self.symbol)
        statements.assert_awaited_once_with(self.key)
        self.assertTrue(refreshed["freshness"]["financial_statements"]["fresh"])
        async with self.worker.connect() as conn:
            after = (await conn.execute(coverage_query)).one()
        self.assertGreater(after.last_checked_at, invalidated.last_checked_at)
        self.assertIsNone(after.invalidated_at)

    async def test_brief_writer_uses_platform_quota_only(self) -> None:
        workspace, user, _ = self._provision("quota")
        entity = models.entities
        async with self.worker.begin() as conn:
            await IngestionService().ingest_batch(conn, self._statement(self.symbol))
            entity_id = await conn.scalar(
                sa.select(entity.c.id).where(entity.c.canonical_key == self.key)
            )

        quotas, usage = workspace_quota_periods, models.platform_llm_usage
        quota_query = sa.select(quotas.c.used, quotas.c.reserved).where(
            quotas.c.workspace_id == workspace
        )
        usage_query = sa.select(usage.c.used_tokens, usage.c.reserved_tokens).where(
            usage.c.usage_date == self.now.date()
        )
        async with workspace_tx(self.api, workspace, user) as conn:
            self.assertEqual((await conn.execute(quota_query)).one(), (0, 0))
        async with self.worker.connect() as conn:
            before = (await conn.execute(usage_query)).one_or_none()

        async def draft_with_citation(_entity, _section, inputs):
            refs = [{"source_revision_id": inputs["source_revisions"][0]["id"]}]
            return "Published earnings", refs, 37, "stub-wiki"

        generator = AsyncMock(side_effect=draft_with_citation)
        writer = BriefWriter(
            self.worker, platform_daily_token_budget=1_000_000, generator=generator
        )
        with patch("trading_r1.saas.wiki.briefs.utc_now", return_value=self.now):
            published = await writer.write_section(entity_id, "latest_earnings")
        self.assertEqual(published.status, "published")
        generator.assert_awaited_once()
        async with self.worker.connect() as conn:
            after = (await conn.execute(usage_query)).one()
        self.assertEqual(after.used_tokens, (before.used_tokens if before else 0) + 37)
        self.assertEqual(after.reserved_tokens, 0)
        async with workspace_tx(self.api, workspace, user) as conn:
            self.assertEqual((await conn.execute(quota_query)).one(), (0, 0))

    async def test_session_sources_pin_two_revisions_of_the_same_url(self) -> None:
        workspace, user, subject = self._provision("citations")
        async with self._client_ctx() as client:
            csrf = await self._dev_login(client, subject)
            response = await client.post(
                f"/api/v1/workspaces/{workspace}/sessions",
                json={
                    "title": "Filing revisions",
                    "question": "Compare the filings",
                    "request_key": "revisions",
                },
                headers={"X-CSRF-Token": csrf},
            )
            self.assertEqual(response.status_code, 201, response.text)
        session_id = UUID(response.json()["session"]["id"])
        run_id = UUID(response.json()["run"]["id"])

        original = adapters.normalize_istfin_disclosures(self.symbol, [self.filing])
        corrected = adapters.normalize_istfin_disclosures(
            self.symbol, [{**self.filing, "summary": "Restated revenue.", "is_correction": True}]
        )
        ingestion = IngestionService()
        expected = []
        table = session_sources
        async with workspace_tx(self.worker, workspace, user) as conn:
            for index, batch in enumerate((original, corrected), start=1):
                result = await ingestion.ingest_batch(conn, batch)
                (source,) = batch.source_revisions
                source_id = result.source_revision_ids[source.key]
                expected.append((index, source.url, source.revision_key, source_id))
                values = {
                    "workspace_id": workspace,
                    "session_id": session_id,
                    "first_run_id": run_id,
                    "source_index": index,
                    "url": source.url,
                    "title": source.title,
                    "revision_tag": source.revision_key,
                    "wiki_source_revision_id": source_id,
                    "created_at": self.now,
                }
                await conn.execute(sa.insert(table).values(**values))
            # A new source index isolates the URL and revision uniqueness rule.
            with self.assertRaises(IntegrityError) as duplicate:
                async with conn.begin_nested():
                    await conn.execute(sa.insert(table).values(**{**values, "source_index": 3}))
            self.assertEqual(
                duplicate.exception.orig.diag.constraint_name, "uq_session_sources_url_rev"
            )

        self.assertEqual(expected[0][1], expected[1][1])
        self.assertNotEqual(expected[0][2], expected[1][2])
        self.assertNotEqual(expected[0][3], expected[1][3])
        async with workspace_tx(self.api, workspace, user) as conn:
            persisted = await conn.execute(
                sa.select(
                    table.c.source_index,
                    table.c.url,
                    table.c.revision_tag,
                    table.c.wiki_source_revision_id,
                )
                .where(table.c.session_id == session_id)
                .order_by(table.c.source_index)
            )
            self.assertEqual(persisted.all(), expected)

    async def test_wiki_budget_allocates_available_tokens_without_a_profile_output_limit(self):
        day = self.now.date() + timedelta(days=60)
        budget = 60_000
        first = await reserve_platform_tokens(self.worker, day, 500, budget, context_window=20_000)
        self.assertEqual(first, 20_000)
        second = await reserve_platform_tokens(self.worker, day, 500, budget)
        self.assertEqual(second, 40_000)
        self.assertIsNone(await reserve_platform_tokens(self.worker, day, 500, budget))
        await settle_platform_tokens(self.worker, day, second, 1_000)
        self.assertEqual(await reserve_platform_tokens(self.worker, day, 500, budget), 39_000)

    async def test_brief_writer_uses_profile_output_limit(self) -> None:
        async with self.worker.begin() as conn:
            await IngestionService().ingest_batch(conn, self._statement(self.symbol))
            entity_id = await conn.scalar(
                sa.select(models.entities.c.id).where(models.entities.c.canonical_key == self.key)
            )
            source_id = await conn.scalar(
                sa.select(models.source_revisions.c.id)
                .join(
                    models.observations,
                    models.observations.c.source_revision_id == models.source_revisions.c.id,
                )
                .where(models.observations.c.entity_id == entity_id)
                .limit(1)
            )
        self.assertIsNotNone(source_id)

        calls: list[int] = []

        class _FakeProvider:
            async def generate(self, messages, *, max_tokens, **_kwargs):
                calls.append(max_tokens)
                payload = json.dumps(
                    {
                        "body_markdown": "Concise earnings brief",
                        "source_revision_ids": [str(source_id)],
                    }
                )
                return AssistantTurn(content=payload, finish_reason="stop")

        from trading_r1.providers import ModelProfile

        profile = ModelProfile(
            name="gpt", model="gpt-4o", output_limit=12_345, context_window=8_000
        )
        writer = BriefWriter(self.worker, platform_daily_token_budget=1_000_000)
        with (
            patch("trading_r1.saas.wiki.briefs.get_profile", return_value=profile),
            patch("trading_r1.saas.wiki.briefs.provider_for", return_value=_FakeProvider()),
            patch("trading_r1.saas.wiki.briefs.utc_now", return_value=self.now),
        ):
            result = await writer.write_section(entity_id, "latest_earnings")
        self.assertEqual(result.status, "published")
        self.assertEqual(calls, [profile.output_limit])
        async with self.worker.connect() as conn:
            usage = (
                await conn.execute(
                    sa.select(
                        models.platform_llm_usage.c.used_tokens,
                        models.platform_llm_usage.c.reserved_tokens,
                    ).where(models.platform_llm_usage.c.usage_date == self.now.date())
                )
            ).one()
            self.assertGreater(usage.used_tokens, 0)
            self.assertEqual(usage.reserved_tokens, 0)

    async def test_brief_writer_records_truncation_at_profile_output_limit(self) -> None:
        async with self.worker.begin() as conn:
            await IngestionService().ingest_batch(conn, self._statement(self.symbol))
            entity_id = await conn.scalar(
                sa.select(models.entities.c.id).where(models.entities.c.canonical_key == self.key)
            )

        calls = 0

        class _AlwaysTruncated:
            async def generate(self, messages, *, max_tokens, **_kwargs):
                nonlocal calls
                calls += 1
                return AssistantTurn(content='{"body_markdown": "Still cut', finish_reason="length")

        from trading_r1.providers import ModelProfile

        profile = ModelProfile(name="gpt", model="gpt-4o", output_limit=12_345)
        writer = BriefWriter(self.worker, platform_daily_token_budget=1_000_000)
        with (
            patch("trading_r1.saas.wiki.briefs.get_profile", return_value=profile),
            patch("trading_r1.saas.wiki.briefs.provider_for", return_value=_AlwaysTruncated()),
        ):
            result = await writer.write_section(entity_id, "latest_earnings")
        self.assertEqual(result.status, "failed")
        self.assertEqual(calls, 1)
        async with self.worker.connect() as conn:
            row = (
                await conn.execute(
                    sa.select(
                        models.brief_section_state.c.pending_basis_hash,
                        models.brief_section_state.c.last_error,
                    ).where(
                        models.brief_section_state.c.entity_id == entity_id,
                        models.brief_section_state.c.section_key == "latest_earnings",
                    )
                )
            ).one()
            self.assertIsNotNone(row.pending_basis_hash)
            self.assertIn("truncated", (row.last_error or "").lower())

    async def test_brief_writer_defers_when_platform_budget_is_exhausted(self) -> None:
        async with self.worker.begin() as conn:
            await IngestionService().ingest_batch(conn, self._statement(self.symbol))
            entity_id = await conn.scalar(
                sa.select(models.entities.c.id).where(models.entities.c.canonical_key == self.key)
            )

        provider = AsyncMock()

        from trading_r1.providers import ModelProfile

        profile = ModelProfile(name="gpt", model="gpt-4o", output_limit=12_345)
        tight_budget = 10_000
        writer = BriefWriter(self.worker, platform_daily_token_budget=tight_budget)
        usage_day = self.now.date()
        with (
            patch("trading_r1.saas.wiki.briefs.get_profile", return_value=profile),
            patch("trading_r1.saas.wiki.briefs.provider_for", return_value=provider),
            patch("trading_r1.saas.wiki.briefs.utc_now", return_value=self.now),
        ):
            async with self.worker.begin() as conn:
                await conn.execute(
                    sa.delete(models.platform_llm_usage).where(
                        models.platform_llm_usage.c.usage_date == usage_day
                    )
                )
            result = await writer.write_section(entity_id, "latest_earnings")
        self.assertEqual(result.status, "budget_exhausted")
        provider.generate.assert_not_awaited()
        async with self.worker.connect() as conn:
            usage = (
                await conn.execute(
                    sa.select(
                        models.platform_llm_usage.c.used_tokens,
                        models.platform_llm_usage.c.reserved_tokens,
                    ).where(models.platform_llm_usage.c.usage_date == usage_day)
                )
            ).one()
            self.assertEqual((usage.used_tokens, usage.reserved_tokens), (0, 0))
            row = (
                await conn.execute(
                    sa.select(models.brief_section_state).where(
                        models.brief_section_state.c.entity_id == entity_id,
                        models.brief_section_state.c.section_key == "latest_earnings",
                    )
                )
            ).one()
        reset = (self.now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        self.assertEqual(row.retry_at, reset)
        generate = AsyncMock(
            side_effect=lambda _entity, _section, inputs: (
                "Recovered earnings brief",
                [{"source_revision_id": inputs["source_revisions"][0]["id"]}],
                20,
                "stub-wiki",
            )
        )
        writer = BriefWriter(
            self.worker, platform_daily_token_budget=tight_budget, generator=generate
        )
        with patch(
            "trading_r1.saas.wiki.briefs.utc_now", return_value=reset - timedelta(seconds=1)
        ):
            self.assertEqual(
                (await writer.write_section(entity_id, "latest_earnings")).status, "deferred"
            )
        generate.assert_not_awaited()
        with patch("trading_r1.saas.wiki.briefs.utc_now", return_value=reset):
            self.assertEqual(
                (await writer.write_section(entity_id, "latest_earnings")).status, "published"
            )
        generate.assert_awaited_once()

    async def test_brief_rate_limit_defers_other_jobs_and_recovers_when_due(self) -> None:
        from trading_r1.providers import ModelProfile

        other_symbol = f"W{uuid4().hex[:7].upper()}"
        async with self.worker.begin() as conn:
            await IngestionService().ingest_batch(conn, self._statement(self.symbol))
            await IngestionService().ingest_batch(conn, self._statement(other_symbol))
            entity_id = await conn.scalar(
                sa.select(models.entities.c.id).where(models.entities.c.canonical_key == self.key)
            )
            other_entity_id = await conn.scalar(
                sa.select(models.entities.c.id).where(models.entities.c.ticker == other_symbol)
            )

        profile = ModelProfile(name=self.symbol, model="gpt-4o", context_window=128_000)
        # Use an isolated budget date so this test also verifies exact settlement.
        now = (self.now + timedelta(days=3650)).replace(microsecond=0)
        deadline = now + timedelta(hours=1)
        response = httpx.Response(
            429,
            headers={"Retry-After": format_datetime(deadline, usegmt=True)},
            request=httpx.Request("POST", "https://model.test"),
        )
        provider = AsyncMock()
        provider.generate.side_effect = RateLimitError(
            "Sensitive provider error", response=response, body={"code": "rate_limit_exceeded"}
        )
        writer = BriefWriter(
            self.worker, wiki_model_profile=profile.name, platform_daily_token_budget=1_000_000
        )
        with (
            patch("trading_r1.saas.wiki.briefs.get_profile", return_value=profile),
            patch("trading_r1.saas.wiki.briefs.provider_for", return_value=provider),
            patch("trading_r1.saas.wiki.briefs.utc_now", return_value=now),
        ):
            limited = await writer.write_section(entity_id, "latest_earnings")
            self.assertEqual(
                (limited.status, limited.error_code), ("deferred", "provider_rate_limited")
            )
            other_writer = BriefWriter(
                self.worker, wiki_model_profile=profile.name, platform_daily_token_budget=1_000_000
            )
            blocked = await other_writer.write_section(other_entity_id, "latest_earnings")
            self.assertEqual(
                (blocked.status, blocked.error_code), ("deferred", "provider_cooldown")
            )
        provider.generate.assert_awaited_once()

        async with self.worker.connect() as conn:
            usage = (
                await conn.execute(
                    sa.select(models.platform_llm_usage).where(
                        models.platform_llm_usage.c.usage_date == now.date()
                    )
                )
            ).one()
            self.assertEqual((usage.used_tokens, usage.reserved_tokens), (0, 0))
            retry_at = await conn.scalar(
                sa.select(models.brief_section_state.c.retry_at).where(
                    models.brief_section_state.c.entity_id == entity_id,
                    models.brief_section_state.c.section_key == "latest_earnings",
                )
            )
        self.assertEqual(retry_at, deadline)
        config = HostedConfig(database_url=self._worker_url, wiki_brief_model_profile=profile.name)
        client = AsyncMock()
        with patch(
            "trading_r1.saas.wiki.jobs.utc_now", return_value=retry_at - timedelta(seconds=1)
        ):
            self.assertEqual(await jobs._recover_pending_briefs(config, client), 0)
        client.enqueue_async.assert_not_awaited()
        with patch("trading_r1.saas.wiki.jobs.utc_now", return_value=retry_at):
            await jobs._recover_pending_briefs(config, client)
        self.assertIn(
            (str(entity_id), "latest_earnings", limited.pending_basis_hash),
            [call.args[1:] for call in client.enqueue_async.await_args_list],
        )

    async def test_brief_retries_same_evidence_after_provider_access_is_restored(self) -> None:
        from trading_r1.providers import ModelProfile

        async with self.worker.begin() as conn:
            await IngestionService().ingest_batch(conn, self._statement(self.symbol))
            entity_id = await conn.scalar(
                sa.select(models.entities.c.id).where(models.entities.c.canonical_key == self.key)
            )

        profile = ModelProfile(name=self.symbol, model="gpt-4o", context_window=128_000)
        writer = BriefWriter(
            self.worker, wiki_model_profile=profile.name, platform_daily_token_budget=1_000_000
        )
        now = self.now + timedelta(days=3600)
        provider = AsyncMock()
        with (
            patch("trading_r1.saas.wiki.briefs.get_profile", return_value=profile),
            patch("trading_r1.saas.wiki.briefs.provider_for", return_value=provider),
            patch("trading_r1.saas.wiki.briefs.utc_now", return_value=now) as clock,
        ):
            basis = None
            for status in (401, 403):
                response = httpx.Response(
                    status, request=httpx.Request("POST", "https://model.test")
                )
                provider.generate.side_effect = APIStatusError(
                    "Denied", response=response, body=None
                )
                result = await writer.write_section(entity_id, "latest_earnings", basis)
                self.assertEqual(
                    (result.status, result.error_code), ("deferred", "provider_access_denied")
                )
                basis = result.pending_basis_hash
                blocked = await writer.write_section(entity_id, "latest_earnings", basis)
                self.assertEqual(blocked.status, "deferred")
                clock.return_value += timedelta(minutes=5)
            self.assertEqual(provider.generate.await_count, 2)
            usage_table = models.platform_llm_usage
            async with self.worker.connect() as conn:
                usage = (
                    await conn.execute(
                        sa.select(usage_table).where(usage_table.c.usage_date == now.date())
                    )
                ).one()
            self.assertEqual((usage.used_tokens, usage.reserved_tokens), (0, 0))

            def generate(messages, **kwargs):
                inputs = json.loads(messages[-1]["content"])
                return AssistantTurn(
                    content=json.dumps(
                        {
                            "body_markdown": "Recovered earnings brief",
                            "source_revision_ids": [inputs["source_revisions"][0]["id"]],
                        }
                    )
                )

            provider.generate.side_effect = generate
            recovered = await writer.write_section(entity_id, "latest_earnings", basis)
            self.assertEqual(recovered.status, "published")
            self.assertEqual(provider.generate.await_count, 3)

    async def test_brief_writer_rejects_invalid_or_missing_citations_without_publishing(
        self,
    ) -> None:
        async with self.worker.begin() as conn:
            await IngestionService().ingest_batch(conn, self._statement(self.symbol, revenue=100))
            entity_id = await conn.scalar(
                sa.select(models.entities.c.id).where(models.entities.c.canonical_key == self.key)
            )

        async def valid_draft(_entity, _section, inputs):
            refs = [{"source_revision_id": inputs["source_revisions"][0]["id"]}]
            return "Initial published section", refs, 15, "stub-wiki"

        initial = await BriefWriter(
            self.worker, platform_daily_token_budget=1_000_000, generator=valid_draft
        ).write_section(entity_id, "latest_earnings")
        self.assertEqual(initial.status, "published")

        for revenue, bad_refs in (
            (115, [{"source_revision_id": str(uuid4())}]),
            (130, []),
        ):
            with self.subTest(revenue=revenue):
                async with self.worker.begin() as conn:
                    await IngestionService().ingest_batch(
                        conn, self._statement(self.symbol, revenue=revenue)
                    )
                generate = AsyncMock(return_value=("Bad draft", bad_refs, 10, "stub-wiki"))
                bad_writer = BriefWriter(
                    self.worker,
                    platform_daily_token_budget=1_000_000,
                    generator=generate,
                )
                failed = await bad_writer.write_section(entity_id, "latest_earnings")
                self.assertEqual(failed.status, "failed")
                self.assertEqual(failed.error_code, "invalid_citations")
                skipped = await bad_writer.write_section(entity_id, "latest_earnings")
                self.assertEqual(skipped.status, "noop")
                generate.assert_awaited_once()
                async with self.worker.connect() as conn:
                    sections = (
                        await conn.execute(
                            sa.select(
                                models.brief_sections.c.version,
                                models.brief_sections.c.status,
                                models.brief_sections.c.body_markdown,
                            )
                            .where(
                                models.brief_sections.c.entity_id == entity_id,
                                models.brief_sections.c.section_key == "latest_earnings",
                            )
                            .order_by(models.brief_sections.c.version)
                        )
                    ).all()
                    self.assertEqual(
                        [(s.version, s.status, s.body_markdown) for s in sections],
                        [(1, "current", "Initial published section")],
                    )
                    state = (
                        await conn.execute(
                            sa.select(
                                models.brief_section_state.c.pending_basis_hash,
                                models.brief_section_state.c.last_error,
                            ).where(
                                models.brief_section_state.c.entity_id == entity_id,
                                models.brief_section_state.c.section_key == "latest_earnings",
                            )
                        )
                    ).one()
                    self.assertIsNotNone(state.pending_basis_hash)
                    self.assertIn("source revision", (state.last_error or "").lower())

    async def test_observation_restatement_restores_earlier_value_while_ignoring_stale_replay(
        self,
    ) -> None:
        t1 = self.now - timedelta(hours=3)
        t2 = self.now - timedelta(hours=2)
        t3 = self.now - timedelta(hours=1)
        b1 = adapters.normalize_bist_statements(
            self.symbol,
            financial_group="XI_29",
            sector=None,
            income_rows=[{"period": "2026Q3", "revenue": 100, "operating_profit": 20}],
            checked_at=t1,
        )
        b2 = adapters.normalize_bist_statements(
            self.symbol,
            financial_group="XI_29",
            sector=None,
            income_rows=[{"period": "2026Q3", "revenue": 80, "operating_profit": 20}],
            checked_at=t2,
        )
        b3 = adapters.normalize_bist_statements(
            self.symbol,
            financial_group="XI_29",
            sector=None,
            income_rows=[{"period": "2026Q3", "revenue": 100, "operating_profit": 20}],
            checked_at=t3,
        )
        ingestion = IngestionService()
        async with self.worker.begin() as conn:
            r1 = await ingestion.ingest_batch(conn, b1)
            r2 = await ingestion.ingest_batch(conn, b2)
            # Replaying T1 after T2 as backfill or older delivery must keep 80 current.
            replay_old = await ingestion.ingest_batch(
                conn,
                IngestBatch(
                    actor_kind="backfill",
                    summary=b1.summary,
                    coverage=b1.coverage,
                    entities=b1.entities,
                    source_revisions=b1.source_revisions,
                    observations=b1.observations,
                    checked_at=t1,
                ),
            )
            r3 = await ingestion.ingest_batch(conn, b3)
            # Replaying T2 after T3 with older timestamp must keep restored 100 current.
            replay_stale = await ingestion.ingest_batch(conn, b2)

            self.assertTrue(r1.changed)
            self.assertTrue(r2.changed)
            self.assertFalse(replay_old.changed)
            self.assertTrue(r3.changed)
            self.assertFalse(replay_stale.changed)

            entity_id = await conn.scalar(
                sa.select(models.entities.c.id).where(models.entities.c.canonical_key == self.key)
            )
            obs_rows = (
                await conn.execute(
                    sa.select(
                        models.observations.c.id,
                        models.observations.c.value_numeric,
                        models.observations.c.superseded_by,
                    )
                    .where(
                        models.observations.c.entity_id == entity_id,
                        models.observations.c.metric_key == "revenue",
                    )
                    .order_by(models.observations.c.commit_seq.asc())
                )
            ).all()
        self.assertEqual([Decimal(row.value_numeric) for row in obs_rows], [100, 80, 100])
        self.assertEqual(obs_rows[0].superseded_by, obs_rows[1].id)
        self.assertEqual(obs_rows[1].superseded_by, obs_rows[2].id)
        self.assertIsNone(obs_rows[2].superseded_by)

    async def test_ca_wave_ordering_and_kap_cursor_resume_in_service(self) -> None:
        workspace, user, _ = self._provision("waves")
        day = _latest_close(self.now.astimezone(bist.istanbul())).date()
        # Seed fresh prices first; Wave 1 CA disclosure must invalidate and re-fetch in Wave 2.
        seeded_prices = adapters.normalize_bist_prices(
            self.symbol, [{"date": day.isoformat(), "close": 100}], checked_at=self.now
        )
        async with self.worker.begin() as conn:
            await IngestionService().ingest_batch(conn, seeded_prices)

        kap_calls = 0

        async def kap_fetcher(key: str) -> IngestBatch:
            nonlocal kap_calls
            kap_calls += 1
            if kap_calls == 1:
                batch = adapters.normalize_istfin_disclosures(
                    key,
                    [
                        {
                            "id": int(uuid4().hex[:14], 16),
                            "title": "Dividend distribution",
                            "type": "CA",
                            "symbols": [self.symbol],
                            "published_at": self.now.isoformat(),
                        }
                    ],
                    cursor_state={
                        "next_cursor": 300,
                        "start": day.isoformat(),
                        "end": day.isoformat(),
                    },
                    checked_at=utc_now(),
                )
                return IngestBatch(
                    actor_kind=batch.actor_kind,
                    summary=batch.summary,
                    coverage=type(batch.coverage)(
                        provider="istfin",
                        data_family="kap_disclosures",
                        subject_key=key,
                        cursor_state=batch.coverage.cursor_state,
                        error_code="wiki_partial",
                        error_message="The KAP page limit was reached.",
                    ),
                    entities=batch.entities,
                    source_revisions=batch.source_revisions,
                    events=batch.events,
                    checked_at=batch.checked_at,
                )
            return adapters.normalize_istfin_disclosures(
                key,
                [
                    {
                        "id": int(uuid4().hex[:14], 16),
                        "title": "Follow-up disclosure",
                        "type": "ODA",
                        "symbols": [self.symbol],
                        "published_at": self.now.isoformat(),
                    }
                ],
                cursor_state={},
                covered_from=self.now - timedelta(days=29),
                covered_through=utc_now(),
                checked_at=utc_now(),
            )

        price_fetcher = AsyncMock(
            return_value=adapters.normalize_bist_prices(
                self.symbol, [{"date": day.isoformat(), "close": 105}], checked_at=utc_now()
            )
        )
        fetchers = {
            "kap_disclosures": kap_fetcher,
            "daily_prices": price_fetcher,
            "daily_ratios": AsyncMock(
                return_value=adapters.normalize_istfin_ratios(
                    self.symbol, [{"day": day.isoformat(), "values": {"pe": 10}}]
                )
            ),
            "financial_statements": AsyncMock(side_effect=self._statement),
        }
        service = WikiService(
            self.worker, app_db=self.api, workspace_id=workspace, user_id=user, fetchers=fetchers
        )
        first = await service.read_brief(self.symbol)
        price_fetcher.assert_awaited_once_with(self.key)
        self.assertEqual(
            first["refresh_errors"].get("kap_disclosures"), "The KAP page limit was reached."
        )
        async with self.worker.connect() as conn:
            cov = (
                await conn.execute(
                    sa.select(
                        models.source_coverage.c.status,
                        models.source_coverage.c.cursor_state,
                    ).filter_by(
                        provider="istfin", data_family="kap_disclosures", subject_key=self.key
                    )
                )
            ).one()
            self.assertEqual(cov.status, "partial")
            self.assertEqual(cov.cursor_state["next_cursor"], 300)

        second = await service.read_brief(self.symbol)
        self.assertEqual(second["refresh_errors"], {})
        async with self.worker.connect() as conn:
            cov_after = (
                await conn.execute(
                    sa.select(
                        models.source_coverage.c.status,
                        models.source_coverage.c.cursor_state,
                    ).filter_by(
                        provider="istfin", data_family="kap_disclosures", subject_key=self.key
                    )
                )
            ).one()
            self.assertEqual(cov_after.status, "ok")
            self.assertEqual(cov_after.cursor_state, {})
