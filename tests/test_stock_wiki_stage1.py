# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import unittest
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import httpx
import sqlalchemy as sa
from dbos import DBOSClient
from sqlalchemy.exc import IntegrityError, ProgrammingError

from tests.saas_pg_helpers import provision_test_workspace, setup_test_postgres
from trading_r1.assembly import builtin_skill_registry, catalog_tool_registry
from trading_r1.runtime.taxonomy import classify_issues
from trading_r1.saas.app import create_hosted_app
from trading_r1.saas.config import DEFAULT_PILOT_TOOLS, HostedConfig
from trading_r1.saas.db import (
    create_hosted_async_engine,
    normalize_sqlalchemy_url,
    utc_now,
    workspace_tx,
)
from trading_r1.saas.models import session_sources
from trading_r1.saas.wiki import adapters, models
from trading_r1.saas.wiki.ingestion import IngestBatch, IngestionService
from trading_r1.tools.data.market import bist_data, istfin
from trading_r1.tools.data.wiki_port import WikiPort, current_wiki_port, wiki_scope


class WikiStage1UnitTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.registry = catalog_tool_registry(use_istfin=True, use_wiki=True)

    def test_full_catalog_taxonomy_includes_pilot_wiki_tools(self) -> None:
        self.assertEqual(classify_issues(self.registry, builtin_skill_registry()), [])
        name = "data.market.bist_dossier"
        spec = self.registry.get(name.replace(".", "_"))
        self.assertIsNotNone(spec)
        self.assertEqual(spec.display_name, name)
        self.assertIn(name, DEFAULT_PILOT_TOOLS)

    async def test_istfin_news_writes_through_only_with_wiki_scope(self) -> None:
        port = AsyncMock(spec=WikiPort)
        port.read_cached_fetch.return_value = None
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
        port.read_cached_fetch.return_value = None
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

    async def test_qua_api_can_read_but_cannot_mutate_wiki_facts(self) -> None:
        async with self.api.begin() as conn:
            self.assertEqual(await conn.scalar(sa.select(sa.func.current_user())), "qua_api")
            for table in (
                models.entities,
                models.source_revisions,
                models.observations,
                models.dataset_cache,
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
