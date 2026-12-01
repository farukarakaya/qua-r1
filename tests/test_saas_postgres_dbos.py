# SPDX-License-Identifier: Apache-2.0

"""Real PostgreSQL + RLS + DBOS end-to-end integration tests for Qua SaaS."""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import types
import unittest
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import UUID

import httpx
import sqlalchemy as sa
import sqlalchemy.exc
from dbos import DBOSClient
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.saas_pg_helpers import setup_test_postgres
from trading_r1.saas import routes as saas_routes
from trading_r1.saas.app import create_hosted_app
from trading_r1.saas.config import HostedConfig
from trading_r1.saas.db import (
    create_hosted_async_engine,
    normalize_sqlalchemy_url,
    utc_now,
    workspace_tx,
)
from trading_r1.saas.engine import HostedResearchEngine, StubResearchEngine
from trading_r1.saas.migrate import provision_workspace
from trading_r1.saas.models import (
    evidence_records,
    reports,
    run_attachments,
    run_events,
    runs,
    session_attachments,
    session_sources,
    sessions,
    workspace_ideas,
    workspace_quota_periods,
)
from trading_r1.saas.wiki import adapters, scans
from trading_r1.saas.wiki.briefs import BriefWriter
from trading_r1.saas.wiki.ingestion import IngestionService
from trading_r1.saas.wiki.service import WikiService
from trading_r1.saas.worker import (
    WorkerRuntime,
    execute_run_async,
    start_worker_async,
    stop_worker,
    stop_worker_async,
    workflow_id_for,
)
from trading_r1.state import credentials
from trading_r1.tools.data import bist
from trading_r1.tools.web.search_engines import SearchResult, StubEngine
from trading_r1.tools.web.visit_fetch import FetchedPage


def _parse_sse(raw_text: str) -> list[dict[str, object]]:
    frames: list[dict[str, object]] = []
    for block in raw_text.split("\n\n"):
        lines = [line for line in block.splitlines() if line and not line.startswith(":")]
        if not lines:
            continue
        frame: dict[str, object] = {}
        data_lines: list[str] = []
        for line in lines:
            if line.startswith("id: "):
                frame["id"] = int(line.removeprefix("id: ").strip())
            elif line.startswith("event: "):
                frame["event"] = line.removeprefix("event: ").strip()
            elif line.startswith("data: "):
                data_lines.append(line.removeprefix("data: "))
        if data_lines:
            frame["data"] = json.loads("\n".join(data_lines))
        if frame:
            frames.append(frame)
    return frames


class SaasPostgresDbosTests(unittest.IsolatedAsyncioTestCase):
    _admin_url: str = ""
    _api_url: str = ""
    _worker_url: str = ""

    @classmethod
    def setUpClass(cls) -> None:
        cls._admin_url, cls._api_url, cls._worker_url = setup_test_postgres(cls)

    @classmethod
    def tearDownClass(cls) -> None:
        stop_worker()

    def _config(self, **overrides: object) -> HostedConfig:
        base: dict[str, object] = {
            "database_url": self._api_url,
            "migrator_database_url": self._admin_url,
            "worker_database_url": self._worker_url,
            "session_secret": "test-hosted-secret-32bytes-minimum!!",
            "cookie_secure": False,
            "dev_auth_enabled": True,
            "app_origin": "http://testserver",
            "engine_mode": "stub",
            "per_run_token_limit": 5_000,
            "conservative_cancel_cost": 400,
            "queue_concurrency": 4,
            "workspace_concurrency": 2,
            "cancel_poll_s": 0.06,
            "sse_poll_s": 0.05,
            "sse_heartbeat_s": 1.0,
            "sse_membership_check_s": 0.6,
            "sse_max_stream_s": 15.0,
        }
        base.update(overrides)
        return HostedConfig(**base)  # type: ignore[arg-type]

    @asynccontextmanager
    async def _client_ctx(
        self,
        cfg: HostedConfig,
        *,
        pool_size: int = 5,
        max_overflow: int = 5,
    ) -> AsyncIterator[httpx.AsyncClient]:
        engine = create_hosted_async_engine(
            cfg.database_url,
            pool_size=pool_size,
            max_overflow=max_overflow,
        )
        dbos_client = DBOSClient(
            system_database_url=normalize_sqlalchemy_url(cfg.database_url),
        )
        app = create_hosted_app(cfg, engine=engine, dbos_client=dbos_client)
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
                headers={"Origin": "http://testserver"},
            ) as client:
                yield client
        finally:
            dbos_client.destroy()
            await engine.dispose()

    @asynccontextmanager
    async def _worker_ctx(
        self,
        cfg: HostedConfig,
        *,
        engine_factory: object | None = None,
        queue_poll_interval_s: float = 0.05,
    ) -> AsyncIterator[None]:
        kwargs: dict[str, object] = {"queue_poll_interval_s": queue_poll_interval_s}
        if engine_factory is not None:
            kwargs["engine_factory"] = engine_factory
        await start_worker_async(cfg, **kwargs)  # type: ignore[arg-type]
        try:
            yield
        finally:
            await stop_worker_async()

    async def _dev_login(
        self,
        client: httpx.AsyncClient,
        *,
        subject: str,
        display_name: str,
    ) -> tuple[str, dict[str, str]]:
        resp = await client.post(
            "/api/v1/auth/dev-login",
            json={"subject": subject, "display_name": display_name},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        return str(body["csrf_token"]), dict(body["user"])

    def _provision(
        self, slug_prefix: str, subject: str, name: str, budget: int = 50_000
    ) -> tuple[UUID, UUID]:
        suffix = uuid.uuid4().hex[:8]
        return provision_workspace(
            self._admin_url,
            slug=f"{slug_prefix}-{suffix}",
            name=name,
            owner_issuer="dev",
            owner_subject=subject,
            owner_name=f"Owner {subject}",
            owner_email=f"{subject}@example.com",
            budget_limit=budget,
        )

    async def _poll_run(
        self,
        client: httpx.AsyncClient,
        wid: UUID,
        rid: str,
        *,
        target: set[str],
        timeout_s: float = 10.0,
    ) -> dict[str, object]:
        deadline = asyncio.get_running_loop().time() + timeout_s
        last: dict[str, object] = {}
        while asyncio.get_running_loop().time() < deadline:
            resp = await client.get(f"/api/v1/workspaces/{wid}/runs/{rid}")
            self.assertEqual(resp.status_code, 200, resp.text)
            last = resp.json()["run"]
            if last["status"] in target:
                return last
            await asyncio.sleep(0.05)
        self.fail(f"Run {rid} did not reach {target} within {timeout_s}s; last={last}")

    async def test_01_migrations_roles_and_rls_isolation(self) -> None:
        admin_engine: AsyncEngine = create_hosted_async_engine(self._admin_url)
        api_engine: AsyncEngine = create_hosted_async_engine(self._api_url)
        try:
            async with admin_engine.connect() as conn:
                roles = (
                    (
                        await conn.execute(
                            sa.text(
                                "SELECT rolname, rolsuper, rolbypassrls, "
                                "rolcreatedb, rolcreaterole "
                                "FROM pg_roles WHERE rolname IN ('qua_api', 'qua_worker')"
                            )
                        )
                    )
                    .mappings()
                    .all()
                )
                by_name = {r["rolname"]: r for r in roles}
                self.assertEqual(set(by_name), {"qua_api", "qua_worker"})
                for role_row in by_name.values():
                    self.assertFalse(role_row["rolsuper"])
                    self.assertFalse(role_row["rolbypassrls"])
                    self.assertFalse(role_row["rolcreatedb"])
                    self.assertFalse(role_row["rolcreaterole"])

            ws_a, _ = self._provision("alpha", "alice-01", "Alpha Research")
            ws_b, _ = self._provision("beta", "bob-01", "Beta Capital")

            cfg = self._config()
            async with self._client_ctx(cfg, pool_size=1, max_overflow=0) as client_a:
                csrf_a, _ = await self._dev_login(
                    client_a, subject="alice-01", display_name="Alice"
                )
                res_a = await client_a.post(
                    f"/api/v1/workspaces/{ws_a}/sessions",
                    json={
                        "title": "THYAO Thesis",
                        "question": "Analyze THYAO",
                        "request_key": "r01",
                    },
                    headers={"X-CSRF-Token": csrf_a},
                )
                self.assertEqual(res_a.status_code, 201, res_a.text)
                sid_a = res_a.json()["session"]["id"]
                rid_a = res_a.json()["run"]["id"]

                renamed = await client_a.patch(
                    f"/api/v1/workspaces/{ws_a}/sessions/{sid_a}",
                    json={"title": "THYAO Thesis v2"},
                    headers={"X-CSRF-Token": csrf_a},
                )
                self.assertEqual(renamed.status_code, 200, renamed.text)
                self.assertEqual(renamed.json()["session"]["title"], "THYAO Thesis v2")
                self.assertEqual(
                    (
                        await client_a.patch(
                            f"/api/v1/workspaces/{ws_a}/sessions/{sid_a}",
                            json={"title": "   "},
                            headers={"X-CSRF-Token": csrf_a},
                        )
                    ).status_code,
                    422,
                )
                self.assertEqual(
                    (
                        await client_a.patch(
                            f"/api/v1/workspaces/{ws_a}/sessions/{sid_a}",
                            json={"title": "No CSRF"},
                        )
                    ).status_code,
                    403,
                )

                # Fail-closed direct RLS check on qua_api without or with wrong workspace_id.
                async with api_engine.begin() as conn:
                    unset_cnt = await conn.scalar(sa.select(sa.func.count()).select_from(sessions))
                    self.assertEqual(unset_cnt, 0)
                async with workspace_tx(api_engine, ws_b) as conn:
                    wrong_cnt = await conn.scalar(sa.select(sa.func.count()).select_from(runs))
                    self.assertEqual(wrong_cnt, 0)
                    # qa_api has no INSERT privilege on worker-only reports table.
                    with self.assertRaises(sqlalchemy.exc.ProgrammingError):
                        await conn.execute(
                            sa.insert(reports).values(
                                workspace_id=ws_b,
                                run_id=UUID(rid_a),
                                body_markdown="bad",
                                citations=[],
                                data_summary=[],
                                model="m",
                                mode="auto",
                                elapsed_s=0.1,
                                created_at=utc_now(),
                            )
                        )

                # Separate HTTP cookie jar on single-connection pool: interleave Bob & Alice.
                async with self._client_ctx(cfg, pool_size=1, max_overflow=0) as shared_client:
                    csrf_alice, _ = await self._dev_login(
                        shared_client, subject="alice-01", display_name="Alice"
                    )
                    ws_resp = await shared_client.get("/api/v1/workspaces")
                    self.assertEqual([w["id"] for w in ws_resp.json()["workspaces"]], [str(ws_a)])

                    # Switch cookie jar to Bob cleanly and hit Alice's workspace & run IDs.
                    await shared_client.post(
                        "/api/v1/auth/logout", headers={"X-CSRF-Token": csrf_alice}
                    )
                    csrf_bob, _ = await self._dev_login(
                        shared_client, subject="bob-01", display_name="Bob"
                    )
                    self.assertEqual(
                        (
                            await shared_client.get(f"/api/v1/workspaces/{ws_a}/sessions")
                        ).status_code,
                        404,
                    )
                    self.assertEqual(
                        (
                            await shared_client.get(f"/api/v1/workspaces/{ws_a}/sessions/{sid_a}")
                        ).status_code,
                        404,
                    )
                    self.assertEqual(
                        (
                            await shared_client.patch(
                                f"/api/v1/workspaces/{ws_a}/sessions/{sid_a}",
                                json={"title": "Stolen title"},
                                headers={"X-CSRF-Token": csrf_bob},
                            )
                        ).status_code,
                        404,
                    )
                    self.assertEqual(
                        (
                            await shared_client.get(f"/api/v1/workspaces/{ws_a}/runs/{rid_a}")
                        ).status_code,
                        404,
                    )
                    self.assertEqual(
                        (
                            await shared_client.get(
                                f"/api/v1/workspaces/{ws_a}/runs/{rid_a}/sources"
                            )
                        ).status_code,
                        404,
                    )
                    bob_sess = await shared_client.get(f"/api/v1/workspaces/{ws_b}/sessions")
                    self.assertEqual(bob_sess.status_code, 200)
                    self.assertEqual(bob_sess.json()["sessions"], [])

                    # Log back in as Alice and ensure connection reuse never leaked ws_b.
                    await shared_client.post(
                        "/api/v1/auth/logout", headers={"X-CSRF-Token": csrf_bob}
                    )
                    await self._dev_login(shared_client, subject="alice-01", display_name="Alice")
                    alice_sess = await shared_client.get(f"/api/v1/workspaces/{ws_a}/sessions")
                    self.assertEqual(len(alice_sess.json()["sessions"]), 1)
                    self.assertEqual(alice_sess.json()["sessions"][0]["id"], sid_a)
        finally:
            await api_engine.dispose()
            await admin_engine.dispose()

    async def test_02_atomic_enqueue_and_rollback(self) -> None:
        ws, _ = self._provision("atom", "alice-02", "Atomic Ws")
        cfg = self._config()
        admin_engine = create_hosted_async_engine(self._admin_url)
        try:
            async with self._client_ctx(cfg) as client:
                csrf, _ = await self._dev_login(client, subject="alice-02", display_name="Alice")

                def _boom(*_args: object, **_kwargs: object) -> object:
                    raise RuntimeError("injected enqueue failure")

                with (
                    patch.object(saas_routes, "enqueue_run_in_transaction", side_effect=_boom),
                    self.assertRaises(RuntimeError),
                ):
                    await client.post(
                        f"/api/v1/workspaces/{ws}/sessions",
                        json={"question": "Q1", "request_key": "atom-1"},
                        headers={"X-CSRF-Token": csrf},
                    )

                sess_list = await client.get(f"/api/v1/workspaces/{ws}/sessions")
                self.assertEqual(sess_list.json()["sessions"], [])

                empty_res = await client.post(
                    f"/api/v1/workspaces/{ws}/sessions",
                    json={"title": "Prepared"},
                    headers={"X-CSRF-Token": csrf},
                )
                self.assertEqual(empty_res.status_code, 201)
                sid = empty_res.json()["session"]["id"]

                with (
                    patch.object(saas_routes, "enqueue_run_in_transaction", side_effect=_boom),
                    self.assertRaises(RuntimeError),
                ):
                    await client.post(
                        f"/api/v1/workspaces/{ws}/sessions/{sid}/runs",
                        json={"question": "Q2", "request_key": "atom-2"},
                        headers={"X-CSRF-Token": csrf},
                    )

                async with admin_engine.connect() as conn:
                    r_cnt = await conn.scalar(
                        sa.select(sa.func.count())
                        .select_from(runs)
                        .where(runs.c.workspace_id == ws)
                    )
                    res_val = await conn.scalar(
                        sa.select(
                            sa.func.coalesce(sa.func.sum(workspace_quota_periods.c.reserved), 0)
                        ).where(workspace_quota_periods.c.workspace_id == ws)
                    )
                    wf_cnt = await conn.scalar(
                        sa.text(
                            "SELECT count(*) FROM dbos.workflow_status "
                            "WHERE queue_partition_key = :wid"
                        ),
                        {"wid": str(ws)},
                    )
                self.assertEqual(r_cnt, 0)
                self.assertEqual(res_val, 0)
                self.assertEqual(wf_cnt, 0)
        finally:
            await admin_engine.dispose()

    async def test_03_idempotency_concurrency_and_quota_admission(self) -> None:
        ws, _ = self._provision("idem", "alice-03", "Idem Ws", budget=25_000)
        ws_tight, _ = self._provision("tight", "alice-03", "Tight Ws", budget=4_000)
        cfg = self._config(per_run_token_limit=5_000)

        async with self._client_ctx(cfg) as client:
            csrf, _ = await self._dev_login(client, subject="alice-03", display_name="Alice")

            # Low-budget workspace rejects combined session + run and rolls back session creation.
            low_res = await client.post(
                f"/api/v1/workspaces/{ws_tight}/sessions",
                json={"question": "Need budget", "request_key": "tight-1"},
                headers={"X-CSRF-Token": csrf},
            )
            self.assertEqual(low_res.status_code, 429, low_res.text)
            self.assertEqual(low_res.json()["detail"]["code"], "quota_exceeded")
            self.assertEqual(
                (await client.get(f"/api/v1/workspaces/{ws_tight}/sessions")).json()["sessions"],
                [],
            )

            sess_res = await client.post(
                f"/api/v1/workspaces/{ws}/sessions",
                json={"title": "Idem"},
                headers={"X-CSRF-Token": csrf},
            )
            self.assertEqual(sess_res.status_code, 201)
            sid = sess_res.json()["session"]["id"]

            r1 = await client.post(
                f"/api/v1/workspaces/{ws}/sessions/{sid}/runs",
                json={"question": "Analyze THYAO", "request_key": "k1"},
                headers={"X-CSRF-Token": csrf},
            )
            self.assertEqual(r1.status_code, 202, r1.text)
            self.assertFalse(r1.json()["deduplicated"])
            run_id = r1.json()["run"]["id"]

            r1_dup = await client.post(
                f"/api/v1/workspaces/{ws}/sessions/{sid}/runs",
                json={"question": "Analyze   THYAO", "request_key": "k1"},
                headers={"X-CSRF-Token": csrf},
            )
            self.assertEqual(r1_dup.status_code, 202, r1_dup.text)
            self.assertTrue(r1_dup.json()["deduplicated"])
            self.assertEqual(r1_dup.json()["run"]["id"], run_id)

            r_conflict = await client.post(
                f"/api/v1/workspaces/{ws}/sessions/{sid}/runs",
                json={"question": "Different ticker AKBNK", "request_key": "k1"},
                headers={"X-CSRF-Token": csrf},
            )
            self.assertEqual(r_conflict.status_code, 409)
            self.assertEqual(r_conflict.json()["detail"]["code"], "idempotency_conflict")

            r_busy = await client.post(
                f"/api/v1/workspaces/{ws}/sessions/{sid}/runs",
                json={"question": "Second concurrent turn", "request_key": "k2"},
                headers={"X-CSRF-Token": csrf},
            )
            self.assertEqual(r_busy.status_code, 409)
            self.assertEqual(r_busy.json()["detail"]["code"], "session_busy")

            path = f"/api/v1/workspaces/{ws}/sessions"
            initial = {"question": "Start a second session", "request_key": "initial"}
            first, replay = await asyncio.gather(
                client.post(path, json=initial, headers={"X-CSRF-Token": csrf}),
                client.post(path, json=initial, headers={"X-CSRF-Token": csrf}),
            )
            self.assertEqual(first.status_code, 201, first.text)
            self.assertEqual(replay.status_code, 201, replay.text)
            self.assertEqual(first.json()["session"]["id"], replay.json()["session"]["id"])
            self.assertEqual(first.json()["run"]["id"], replay.json()["run"]["id"])
            conflict = await client.post(
                path, json={**initial, "title": "Changed title"}, headers={"X-CSRF-Token": csrf}
            )
            self.assertEqual(conflict.status_code, 409, conflict.text)
            self.assertEqual(len((await client.get(path)).json()["sessions"]), 2)
            usage = (await client.get(f"/api/v1/workspaces/{ws}/usage")).json()
            self.assertEqual(usage["reserved"], 10_000)

    async def test_04_dbos_worker_sse_sources_reports_and_followup(self) -> None:
        ws_a, _ = self._provision("run-a", "alice-04", "Alpha Run")
        ws_b, _ = self._provision("run-b", "alice-04", "Beta Run")
        cfg = self._config(engine_mode="stub")
        admin_engine = create_hosted_async_engine(self._admin_url)

        try:
            async with (
                self._worker_ctx(cfg, queue_poll_interval_s=0.05),
                self._client_ctx(cfg) as client,
            ):
                csrf, _ = await self._dev_login(client, subject="alice-04", display_name="Alice")

                res_a, res_b = await asyncio.gather(
                    client.post(
                        f"/api/v1/workspaces/{ws_a}/sessions",
                        json={"question": "Review THYAO Q3", "request_key": "t1-a"},
                        headers={"X-CSRF-Token": csrf},
                    ),
                    client.post(
                        f"/api/v1/workspaces/{ws_b}/sessions",
                        json={"question": "Review KCHOL Q3", "request_key": "t1-b"},
                        headers={"X-CSRF-Token": csrf},
                    ),
                )
                self.assertEqual(res_a.status_code, 201, res_a.text)
                self.assertEqual(res_b.status_code, 201, res_b.text)
                sid_a = res_a.json()["session"]["id"]
                rid_a = res_a.json()["run"]["id"]
                rid_b = res_b.json()["run"]["id"]

                # Stream live SSE until terminal done frame for Workspace A.
                sse_res = await client.get(f"/api/v1/workspaces/{ws_a}/runs/{rid_a}/events")
                self.assertEqual(sse_res.status_code, 200)
                frames = _parse_sse(sse_res.text)
                kinds = [str(f["event"]) for f in frames]
                seqs = [int(f["id"]) for f in frames]
                self.assertEqual(seqs, sorted(seqs))
                self.assertEqual(len(seqs), len(set(seqs)))
                self.assertIn("phase", kinds)
                self.assertIn("plan", kinds)
                self.assertIn("tool_call", kinds)
                self.assertIn("tool_result", kinds)
                self.assertIn("record", kinds)
                self.assertIn("source", kinds)
                self.assertEqual(kinds[-1], "done")
                self.assertTrue(
                    set(kinds).isdisjoint(
                        {"reasoning", "token", "usage", "ask_user", "round_start"}
                    )
                )

                run_b = await self._poll_run(client, ws_b, rid_b, target={"completed"})
                self.assertEqual(run_b["status"], "completed")

                # Resume SSE with Last-Event-ID=2 returns strictly seq > 2.
                resume_res = await client.get(
                    f"/api/v1/workspaces/{ws_a}/runs/{rid_a}/events",
                    headers={"Last-Event-ID": "2"},
                )
                self.assertEqual(resume_res.status_code, 200)
                resumed_seqs = [int(f["id"]) for f in _parse_sse(resume_res.text)]
                self.assertTrue(resumed_seqs)
                self.assertTrue(all(s > 2 for s in resumed_seqs))

                # Pruned event cursor -> 410 cursor_expired.
                async with admin_engine.begin() as conn:
                    await conn.execute(
                        sa.delete(run_events).where(
                            run_events.c.workspace_id == ws_a,
                            run_events.c.run_id == UUID(rid_a),
                            run_events.c.seq <= 2,
                        )
                    )
                expired_res = await client.get(
                    f"/api/v1/workspaces/{ws_a}/runs/{rid_a}/events",
                    headers={"Last-Event-ID": "1"},
                )
                self.assertEqual(expired_res.status_code, 410)
                self.assertEqual(expired_res.json()["detail"]["code"], "cursor_expired")

                # Verify sources, evidence, JSON report, and Markdown download.
                src_res = await client.get(f"/api/v1/workspaces/{ws_a}/runs/{rid_a}/sources")
                self.assertEqual(src_res.status_code, 200)
                self.assertEqual(len(src_res.json()["sources"]), 1)
                self.assertEqual(src_res.json()["evidence"][0]["id"], "e1")

                rep_json = await client.get(f"/api/v1/workspaces/{ws_a}/runs/{rid_a}/report")
                self.assertEqual(rep_json.status_code, 200)
                report_obj = rep_json.json()["report"]
                self.assertIn("Research brief", report_obj["body_markdown"])
                self.assertEqual(len(report_obj["citations"]), 1)
                self.assertEqual(len(report_obj["data_summary"]), 1)
                self.assertEqual(report_obj["summary"]["ticker"], "XIST:THYAO")

                rep_md = await client.get(
                    f"/api/v1/workspaces/{ws_a}/runs/{rid_a}/report?format=markdown"
                )
                self.assertEqual(rep_md.status_code, 200)
                self.assertIn("text/markdown", rep_md.headers["content-type"])
                self.assertIn("attachment", rep_md.headers["content-disposition"])

                # Follow-up Turn 2 reuses session sources [1] -> adds [2] and evidence e2.
                t2_res = await client.post(
                    f"/api/v1/workspaces/{ws_a}/sessions/{sid_a}/runs",
                    json={"question": "Compare against PGSUS", "request_key": "t2-a"},
                    headers={"X-CSRF-Token": csrf},
                )
                self.assertEqual(t2_res.status_code, 202)
                rid_t2 = t2_res.json()["run"]["id"]
                await self._poll_run(client, ws_a, rid_t2, target={"completed"})

                sess_after = (
                    await client.get(f"/api/v1/workspaces/{ws_a}/sessions/{sid_a}")
                ).json()["session"]
                self.assertEqual(sess_after["context_version"], 2)

                src_t2 = (
                    await client.get(f"/api/v1/workspaces/{ws_a}/runs/{rid_t2}/sources")
                ).json()
                self.assertEqual([s["index"] for s in src_t2["sources"]], [1, 2])
                self.assertEqual(src_t2["evidence"][0]["id"], "e2")

                usage = (await client.get(f"/api/v1/workspaces/{ws_a}/usage")).json()
                self.assertEqual(usage["reserved"], 0)
                self.assertEqual(usage["used"], 2_400)
        finally:
            await admin_engine.dispose()

    async def test_05_cooperative_cancellation_running_and_queued(self) -> None:
        ws, _ = self._provision("can", "alice-05", "Cancel Ws")
        cfg = self._config(engine_mode="stub", conservative_cancel_cost=450)

        async with (
            self._worker_ctx(cfg, queue_poll_interval_s=0.05),
            self._client_ctx(cfg) as client,
        ):
            csrf, _ = await self._dev_login(client, subject="alice-05", display_name="Alice")
            res = await client.post(
                f"/api/v1/workspaces/{ws}/sessions",
                json={"question": "[stub:slow] Wait carefully", "request_key": "c1"},
                headers={"X-CSRF-Token": csrf},
            )
            self.assertEqual(res.status_code, 201)
            sid = res.json()["session"]["id"]
            rid = res.json()["run"]["id"]

            await self._poll_run(client, ws, rid, target={"running"})
            cancel_res = await client.post(
                f"/api/v1/workspaces/{ws}/runs/{rid}/cancel",
                headers={"X-CSRF-Token": csrf},
            )
            self.assertEqual(cancel_res.status_code, 200)
            done_run = await self._poll_run(client, ws, rid, target={"cancelled"})
            self.assertEqual(done_run["error_code"], "cancelled")

            sess = (await client.get(f"/api/v1/workspaces/{ws}/sessions/{sid}")).json()["session"]
            self.assertEqual(sess["context_version"], 0)
            usage = (await client.get(f"/api/v1/workspaces/{ws}/usage")).json()
            self.assertEqual(usage["reserved"], 0)
            self.assertEqual(usage["used"], 450)

        # Queued cancellation without worker settles 0 tokens and stays cancelled once active.
        async with self._client_ctx(cfg) as client:
            csrf, _ = await self._dev_login(client, subject="alice-05", display_name="Alice")
            q_res = await client.post(
                f"/api/v1/workspaces/{ws}/sessions",
                json={"question": "Queued then cancelled", "request_key": "c2"},
                headers={"X-CSRF-Token": csrf},
            )
            self.assertEqual(q_res.status_code, 201)
            rid2 = q_res.json()["run"]["id"]

            c2_res = await client.post(
                f"/api/v1/workspaces/{ws}/runs/{rid2}/cancel",
                headers={"X-CSRF-Token": csrf},
            )
            self.assertEqual(c2_res.status_code, 200)
            self.assertEqual(c2_res.json()["run"]["status"], "cancelled")

            usage = (await client.get(f"/api/v1/workspaces/{ws}/usage")).json()
            self.assertEqual(usage["reserved"], 0)
            self.assertEqual(usage["used"], 450)

            async with self._worker_ctx(cfg, queue_poll_interval_s=0.05):
                await asyncio.sleep(0.25)
                check = await client.get(f"/api/v1/workspaces/{ws}/runs/{rid2}")
                self.assertEqual(check.json()["run"]["status"], "cancelled")

    async def test_06_worker_crash_recovery_and_retry(self) -> None:
        ws, _ = self._provision("rec", "alice-06", "Recovery Ws")
        cfg = self._config(engine_mode="stub", conservative_cancel_cost=300)
        admin_engine = create_hosted_async_engine(self._admin_url)

        try:
            async with self._client_ctx(cfg) as client:
                csrf, _ = await self._dev_login(client, subject="alice-06", display_name="Alice")
                res = await client.post(
                    f"/api/v1/workspaces/{ws}/sessions",
                    json={"question": "Crash before finish", "request_key": "rec-1"},
                    headers={"X-CSRF-Token": csrf},
                )
                self.assertEqual(res.status_code, 201)
                sid = UUID(res.json()["session"]["id"])
                rid = UUID(res.json()["run"]["id"])

                # Simulate a crashed worker after partial evidence e1 and claimed running.
                now = utc_now()
                async with admin_engine.begin() as conn:
                    await conn.execute(
                        sa.update(runs)
                        .where(runs.c.workspace_id == ws, runs.c.id == rid)
                        .values(
                            status="running",
                            started_at=now,
                            clarification={"request_id": uuid.uuid4().hex},
                        )
                    )
                    await conn.execute(
                        sa.insert(evidence_records).values(
                            workspace_id=ws,
                            session_id=sid,
                            evidence_id="e1",
                            run_id=rid,
                            tool="data_market_bist",
                            args={"symbol": "XIST:THYAO"},
                            payload={"partial": True},
                            output="partial",
                            inputs=[],
                            provenance={"source": "partial"},
                            recorded_at=now,
                        )
                    )
                    await conn.execute(
                        sa.update(sessions)
                        .where(sessions.c.workspace_id == ws, sessions.c.id == sid)
                        .values(next_evidence_num=2)
                    )

                calls = {"count": 0}

                def _counting_factory(_c: HostedConfig) -> StubResearchEngine:
                    calls["count"] += 1
                    return StubResearchEngine()

                recovered = await execute_run_async(
                    WorkerRuntime(cfg, _counting_factory), str(ws), str(rid)
                )
                self.assertEqual(recovered, "interrupted")
                self.assertEqual(calls["count"], 0)

                run_after = (await client.get(f"/api/v1/workspaces/{ws}/runs/{rid}")).json()["run"]
                self.assertEqual(run_after["status"], "interrupted")
                self.assertEqual(run_after["error_code"], "worker_interrupted")
                async with admin_engine.connect() as conn:
                    self.assertIsNone(
                        await conn.scalar(sa.select(runs.c.clarification).where(runs.c.id == rid))
                    )
                self.assertEqual(
                    (await client.get(f"/api/v1/workspaces/{ws}/usage")).json()["reserved"], 0
                )

                async with self._worker_ctx(cfg, queue_poll_interval_s=0.05):
                    retry_res = await client.post(
                        f"/api/v1/workspaces/{ws}/runs/{rid}/retry",
                        json={"request_key": "retry-1"},
                        headers={"X-CSRF-Token": csrf},
                    )
                    self.assertEqual(retry_res.status_code, 202, retry_res.text)
                    retry_rid = retry_res.json()["run"]["id"]
                    await self._poll_run(client, ws, retry_rid, target={"completed"})

                    # Retry must allocate monotonic e2 without colliding on partial e1.
                    retry_src = (
                        await client.get(f"/api/v1/workspaces/{ws}/runs/{retry_rid}/sources")
                    ).json()
                    self.assertEqual([e["id"] for e in retry_src["evidence"]], ["e2"])

                    stale_retry = await client.post(
                        f"/api/v1/workspaces/{ws}/runs/{rid}/retry",
                        json={"request_key": "retry-stale"},
                        headers={"X-CSRF-Token": csrf},
                    )
                    self.assertEqual(stale_retry.status_code, 409)
                    self.assertEqual(stale_retry.json()["detail"]["code"], "context_advanced")
        finally:
            await admin_engine.dispose()

    async def test_07_invites_soft_revocation_last_owner_reinvite_and_audit(self) -> None:
        ws, owner_uid = self._provision("team", "alice-07", "Team Ws")
        cfg = self._config(engine_mode="stub", sse_membership_check_s=0.6)

        async with (
            self._worker_ctx(cfg, queue_poll_interval_s=0.05),
            self._client_ctx(cfg) as alice_client,
            self._client_ctx(cfg) as ben_client,
        ):
            alice_csrf, _ = await self._dev_login(
                alice_client, subject="alice-07", display_name="Alice"
            )
            ben_csrf, ben_user = await self._dev_login(
                ben_client, subject="ben-07", display_name="Ben"
            )
            ben_uid = ben_user["id"]

            inv_res = await alice_client.post(
                f"/api/v1/workspaces/{ws}/invites",
                json={"role": "member", "email_hint": "ben@example.com", "expires_hours": 24},
                headers={"X-CSRF-Token": alice_csrf},
            )
            self.assertEqual(inv_res.status_code, 201, inv_res.text)
            token = inv_res.json()["token"]

            acc_res = await ben_client.post(
                "/api/v1/invites/accept",
                json={"token": token},
                headers={"X-CSRF-Token": ben_csrf},
            )
            self.assertEqual(acc_res.status_code, 200, acc_res.text)
            self.assertEqual(acc_res.json()["role"], "member")

            ben_ws = await ben_client.get("/api/v1/workspaces")
            self.assertEqual([w["id"] for w in ben_ws.json()["workspaces"]], [str(ws)])
            # Member cannot read usage/audit or create invites.
            self.assertEqual(
                (await ben_client.get(f"/api/v1/workspaces/{ws}/usage")).status_code, 403
            )
            self.assertEqual(
                (await ben_client.get(f"/api/v1/workspaces/{ws}/audit")).status_code, 403
            )
            self.assertEqual(
                (
                    await ben_client.post(
                        f"/api/v1/workspaces/{ws}/invites",
                        json={"role": "member"},
                        headers={"X-CSRF-Token": ben_csrf},
                    )
                ).status_code,
                403,
            )

            # Ben submits a run so historical attribution exists before revocation.
            run_res = await ben_client.post(
                f"/api/v1/workspaces/{ws}/sessions",
                json={"question": "Ben turn", "request_key": "ben-1"},
                headers={"X-CSRF-Token": ben_csrf},
            )
            self.assertEqual(run_res.status_code, 201)
            sid = run_res.json()["session"]["id"]
            rid = run_res.json()["run"]["id"]
            await self._poll_run(ben_client, ws, rid, target={"completed"})

            # Owner cannot revoke the sole remaining owner.
            last_owner_res = await alice_client.post(
                f"/api/v1/workspaces/{ws}/members/{owner_uid}/revoke",
                headers={"X-CSRF-Token": alice_csrf},
            )
            self.assertEqual(last_owner_res.status_code, 409)
            self.assertEqual(last_owner_res.json()["detail"]["code"], "last_owner")

            owner_accepts_member_invite = await alice_client.post(
                f"/api/v1/workspaces/{ws}/invites",
                json={"role": "member"},
                headers={"X-CSRF-Token": alice_csrf},
            )
            owner_role = await alice_client.post(
                "/api/v1/invites/accept",
                json={"token": owner_accepts_member_invite.json()["token"]},
                headers={"X-CSRF-Token": alice_csrf},
            )
            self.assertEqual(owner_role.status_code, 200, owner_role.text)
            self.assertEqual(owner_role.json()["role"], "owner")

            # Soft revocation blocks workspace API & hides workspace, preserves history.
            rev_res = await alice_client.post(
                f"/api/v1/workspaces/{ws}/members/{ben_uid}/revoke",
                headers={"X-CSRF-Token": alice_csrf},
            )
            self.assertEqual(rev_res.status_code, 200)
            self.assertEqual(
                (await ben_client.get(f"/api/v1/workspaces/{ws}/sessions")).status_code, 404
            )
            self.assertEqual(
                (await ben_client.get(f"/api/v1/workspaces/{ws}/runs/{rid}/events")).status_code,
                404,
            )
            self.assertEqual((await ben_client.get("/api/v1/workspaces")).json()["workspaces"], [])

            members_list = (await alice_client.get(f"/api/v1/workspaces/{ws}/members")).json()[
                "members"
            ]
            ben_member = next(m for m in members_list if m["user_id"] == ben_uid)
            self.assertFalse(ben_member["active"])
            self.assertIsNotNone(ben_member["revoked_at"])

            hist_sess = (await alice_client.get(f"/api/v1/workspaces/{ws}/sessions/{sid}")).json()
            self.assertEqual(hist_sess["runs"][0]["requested_by"], ben_uid)

            # Re-invite restores access smoothly.
            inv2 = await alice_client.post(
                f"/api/v1/workspaces/{ws}/invites",
                json={"role": "member"},
                headers={"X-CSRF-Token": alice_csrf},
            )
            acc2 = await ben_client.post(
                "/api/v1/invites/accept",
                json={"token": inv2.json()["token"]},
                headers={"X-CSRF-Token": ben_csrf},
            )
            self.assertEqual(acc2.status_code, 200)
            self.assertEqual(
                (await ben_client.get(f"/api/v1/workspaces/{ws}/sessions")).status_code, 200
            )

            # Any active member may rename a session, including another member's.
            owner_sess = (
                await alice_client.post(
                    f"/api/v1/workspaces/{ws}/sessions",
                    json={"title": "Owner session"},
                    headers={"X-CSRF-Token": alice_csrf},
                )
            ).json()["session"]
            member_rename = await ben_client.patch(
                f"/api/v1/workspaces/{ws}/sessions/{owner_sess['id']}",
                json={"title": "Renamed by member"},
                headers={"X-CSRF-Token": ben_csrf},
            )
            self.assertEqual(member_rename.status_code, 200, member_rename.text)
            self.assertEqual(member_rename.json()["session"]["title"], "Renamed by member")

            audit_actions = [
                ev["action"]
                for ev in (await alice_client.get(f"/api/v1/workspaces/{ws}/audit")).json()[
                    "events"
                ]
            ]
            self.assertEqual(
                audit_actions[:5],
                [
                    "session_renamed",
                    "invite_accepted",
                    "invite_created",
                    "member_revoked",
                    "invite_accepted",
                ],
            )

    async def test_08_real_hosted_research_engine_end_to_end(self) -> None:
        source_url = "https://www.kap.org.tr/tr/Bildirim/912345?fixture=" + "x" * 530
        ws, _ = self._provision("engine", "alice-08", "Hosted Engine Ws")
        observed_envs: list[dict[str, str]] = []
        observed_tool_names: list[list[str]] = []
        observed_prompts: list[str] = []

        class _FakeCompletions:
            def __init__(self) -> None:
                self._backbone_turn = 0

            async def create(self, **kwargs: object) -> types.SimpleNamespace:
                observed_envs.append(credentials.overlay())
                if kwargs.get("response_format") is not None:
                    msg = types.SimpleNamespace(
                        content=json.dumps(
                            {
                                "accessible": True,
                                "summary": (
                                    "THYAO revenue rose 24% YoY on strong international capacity."
                                ),
                                "evidence": "THYAO Q3 revenue +24% YoY.",
                            }
                        ),
                        tool_calls=None,
                    )
                    return types.SimpleNamespace(
                        choices=[types.SimpleNamespace(message=msg, finish_reason="stop")],
                        usage=types.SimpleNamespace(prompt_tokens=80, completion_tokens=20),
                    )

                messages = kwargs["messages"]
                assert isinstance(messages, list)
                observed_prompts.append(str(messages[0]["content"]))
                tools = kwargs.get("tools") or []
                observed_tool_names.append(
                    [t["function"]["name"] for t in tools if isinstance(t, dict)]
                )
                self._backbone_turn += 1
                if self._backbone_turn == 1:
                    tc = types.SimpleNamespace(
                        id="call_search_1",
                        function=types.SimpleNamespace(
                            name="search",
                            arguments=json.dumps({"queries": ["THYAO Q3 results"]}),
                        ),
                    )
                    msg = types.SimpleNamespace(content="", tool_calls=[tc])
                    return types.SimpleNamespace(
                        choices=[types.SimpleNamespace(message=msg, finish_reason="tool_calls")],
                        usage=types.SimpleNamespace(prompt_tokens=120, completion_tokens=30),
                    )
                if self._backbone_turn == 2:
                    tc = types.SimpleNamespace(
                        id="call_visit_1",
                        function=types.SimpleNamespace(
                            name="visit",
                            arguments=json.dumps({"urls": [source_url]}),
                        ),
                    )
                    msg = types.SimpleNamespace(content="", tool_calls=[tc])
                    return types.SimpleNamespace(
                        choices=[types.SimpleNamespace(message=msg, finish_reason="tool_calls")],
                        usage=types.SimpleNamespace(prompt_tokens=200, completion_tokens=40),
                    )
                msg = types.SimpleNamespace(
                    content="THYAO revenue rose 24% YoY in Q3 [1].",
                    tool_calls=None,
                )
                return types.SimpleNamespace(
                    choices=[types.SimpleNamespace(message=msg, finish_reason="stop")],
                    usage=types.SimpleNamespace(prompt_tokens=250, completion_tokens=60),
                )

        fake_client = types.SimpleNamespace(
            chat=types.SimpleNamespace(completions=_FakeCompletions())
        )
        fake_search = StubEngine(
            default=[
                SearchResult(
                    title="KAP THYAO Disclosure",
                    url=source_url,
                    snippet="THYAO Q3 financial statement.",
                )
            ]
        )

        async def _fake_fetch(url: str) -> FetchedPage:
            return FetchedPage(
                url=url,
                text=(
                    "Turk Hava Yollari (THYAO) Q3 consolidated revenue increased 24 percent "
                    "year-on-year across passenger and cargo segments. International capacity "
                    "expanded steadily while unit margins remained resilient through peak season."
                ),
                ok=True,
            )

        cfg = self._config(
            engine_mode="research",
            model_profile="tauric",
            per_run_token_limit=30_000,
            enable_istfin=True,
            allowed_tools=("web.search", "web.visit", "core.calc", "data.market.istfin_news"),
            provider_credentials={"TAURIC_API_KEY": "tenant-tauric-secret"},
        )

        def _engine_factory(_cfg: HostedConfig) -> HostedResearchEngine:
            return HostedResearchEngine(
                client=fake_client,
                search_engine=fake_search,
                fetcher=_fake_fetch,
            )

        with patch.dict(os.environ, {"OPENAI_API_KEY": "ambient-leak-should-not-appear"}):
            async with (
                self._worker_ctx(cfg, engine_factory=_engine_factory, queue_poll_interval_s=0.05),
                self._client_ctx(cfg) as client,
            ):
                csrf, _ = await self._dev_login(client, subject="alice-08", display_name="Alice")
                res = await client.post(
                    f"/api/v1/workspaces/{ws}/sessions",
                    json={"question": "Summarize THYAO Q3", "request_key": "eng-1"},
                    headers={"X-CSRF-Token": csrf},
                )
                self.assertEqual(res.status_code, 201, res.text)
                rid = res.json()["run"]["id"]
                await self._poll_run(client, ws, rid, target={"completed"})
                replay = await client.get(f"/api/v1/workspaces/{ws}/runs/{rid}/events")
                terminal = [e for e in _parse_sse(replay.text) if e["event"] == "done"]
                self.assertEqual(len(terminal), 1)
                self.assertEqual(terminal[0]["data"]["status"], "completed")

                self.assertTrue(observed_envs)
                for env_seen in observed_envs:
                    self.assertEqual(env_seen, {"TAURIC_API_KEY": "tenant-tauric-secret"})

                self.assertIn("search", observed_tool_names[0])
                self.assertIn("visit", observed_tool_names[0])
                self.assertIn("ask_user", observed_tool_names[0])
                self.assertNotIn("remember", observed_tool_names[0])
                self.assertNotIn("read_doc", observed_tool_names[0])
                self.assertNotIn("data_macro_turkey", observed_tool_names[0])
                self.assertIn("data.market.istfin_news", observed_prompts[0])
                self.assertNotIn("data.macro.turkey", observed_prompts[0])

                rep = (await client.get(f"/api/v1/workspaces/{ws}/runs/{rid}/report")).json()[
                    "report"
                ]
                self.assertIn("THYAO revenue rose 24% YoY", rep["body_markdown"])
                self.assertIn(source_url, rep["body_markdown"])
                self.assertEqual(len(rep["citations"]), 1)

                src = (await client.get(f"/api/v1/workspaces/{ws}/runs/{rid}/sources")).json()
                self.assertEqual(
                    src["sources"][0]["url"],
                    source_url,
                )

                # Sum of metered calls: (120+30) + (200+40) + (80+20) + (250+60) = 800.
                usage = (await client.get(f"/api/v1/workspaces/{ws}/usage")).json()
                self.assertEqual(usage["reserved"], 0)
                self.assertEqual(usage["used"], 800)

    async def test_workspace_ideas_are_shared_and_snapshotted_on_run_admission(self) -> None:
        ws, _ = self._provision("ideas", "ideas-owner", "Ideas workspace")
        other_ws, _ = self._provision("other", "ideas-owner", "Other Ideas workspace")
        base = f"/api/v1/workspaces/{ws}"
        other_base = f"/api/v1/workspaces/{other_ws}"
        idea = {
            "name": "Quarterly review",
            "description": "Review the quarterly results of a company.",
            "instructions": "Compare growth with cash conversion.",
        }
        updated = {**idea, "name": "Earnings review", "instructions": "Check margin drivers."}
        cfg = self._config(
            engine_mode="research",
            model_profile="tauric",
            per_run_token_limit=30_000,
            provider_credentials={"TAURIC_API_KEY": "ideas-fixture-key"},
        )
        user_messages = []

        async def complete(*, messages, **_kwargs):
            user_messages.append([m["content"] for m in messages if m["role"] == "user"])
            msg = types.SimpleNamespace(content="Analysis complete.", tool_calls=None)
            return types.SimpleNamespace(
                choices=[types.SimpleNamespace(message=msg, finish_reason="stop")],
                usage=types.SimpleNamespace(prompt_tokens=80, completion_tokens=20),
            )

        fake = types.SimpleNamespace(
            chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=complete))
        )
        runtime = WorkerRuntime(cfg, lambda _: HostedResearchEngine(client=fake))
        async with self._client_ctx(cfg) as owner, self._client_ctx(cfg) as member:
            owner_csrf, _ = await self._dev_login(
                owner, subject="ideas-owner", display_name="Owner"
            )
            member_csrf, _ = await self._dev_login(
                member, subject="ideas-member", display_name="Analyst"
            )
            owner_headers = {"X-CSRF-Token": owner_csrf}
            member_headers = {"X-CSRF-Token": member_csrf}
            invite = await owner.post(
                f"{base}/invites", json={"role": "member"}, headers=owner_headers
            )
            accepted = await member.post(
                "/api/v1/invites/accept",
                json={"token": invite.json()["token"]},
                headers=member_headers,
            )
            self.assertEqual(accepted.status_code, 200, accepted.text)

            no_csrf = await owner.post(f"{base}/ideas", json=idea)
            self.assertEqual(no_csrf.status_code, 403)
            created = await owner.post(f"{base}/ideas", json=idea, headers=owner_headers)
            self.assertEqual(created.status_code, 201, created.text)
            idea_id = created.json()["id"]
            idea_url = f"{base}/ideas/{idea_id}"
            summary = {"id": idea_id, "name": idea["name"], "description": idea["description"]}
            self.assertEqual((await member.get(f"{base}/ideas")).json(), {"ideas": [summary]})
            self.assertEqual((await member.get(idea_url)).json(), {"id": idea_id, **idea})
            for method, url in [("POST", f"{base}/ideas"), ("PUT", idea_url), ("DELETE", idea_url)]:
                denied = await member.request(method, url, json=idea, headers=member_headers)
                self.assertEqual(denied.status_code, 403)

            duplicate = await owner.post(
                f"{base}/ideas", json={**idea, "name": " quarterly REVIEW "}, headers=owner_headers
            )
            self.assertEqual(duplicate.status_code, 409, duplicate.text)
            self.assertEqual(duplicate.json()["detail"]["code"], "idea_name_taken")
            self.assertEqual((await owner.get(f"{other_base}/ideas/{idea_id}")).status_code, 404)
            api_db = create_hosted_async_engine(self._api_url)
            try:
                async with workspace_tx(api_db, other_ws) as conn:
                    self.assertIsNone(await conn.scalar(sa.select(workspace_ideas.c.id)))
            finally:
                await api_db.dispose()

            first_input = {
                "question": "Review THYAO",
                "idea_id": idea_id,
                "request_key": "first-idea",
            }
            foreign = await owner.post(
                f"{other_base}/sessions", json=first_input, headers=owner_headers
            )
            self.assertEqual(foreign.status_code, 422, foreign.text)
            self.assertEqual(foreign.json()["detail"]["code"], "idea_unavailable")
            self.assertEqual((await owner.get(f"{other_base}/sessions")).json()["sessions"], [])

            first = await member.post(f"{base}/sessions", json=first_input, headers=member_headers)
            self.assertEqual(first.status_code, 201, first.text)
            first_run = first.json()["run"]
            self.assertEqual(first_run["idea"], {"id": idea_id, "name": idea["name"]})
            self.assertEqual(first_run["question"], first_input["question"])
            first_id = first_run["id"]
            update = await owner.put(idea_url, json=updated, headers=owner_headers)
            self.assertEqual(update.status_code, 200, update.text)
            repeated = await member.post(
                f"{base}/sessions", json=first_input, headers=member_headers
            )
            self.assertEqual(repeated.json()["run"]["id"], first_id)
            changed = await member.post(
                f"{base}/sessions", json={**first_input, "idea_id": None}, headers=member_headers
            )
            self.assertEqual(changed.status_code, 409, changed.text)
            self.assertEqual(await execute_run_async(runtime, str(ws), first_id), "completed")
            self.assertIn(idea["instructions"], user_messages[0][-1])
            self.assertNotIn(updated["instructions"], user_messages[0][-1])

            follow_url = f"{base}/sessions/{first_run['session_id']}/runs"
            follow_input = {
                "question": "What changed this quarter?",
                "idea_id": idea_id,
                "request_key": "follow-idea",
            }
            follow = await member.post(follow_url, json=follow_input, headers=member_headers)
            self.assertEqual(follow.status_code, 202, follow.text)
            follow_run = follow.json()["run"]
            self.assertEqual(follow_run["idea"], {"id": idea_id, "name": updated["name"]})
            follow_run_url = f"{base}/runs/{follow_run['id']}"
            self.assertEqual((await owner.delete(idea_url, headers=owner_headers)).status_code, 200)
            replay = await member.post(follow_url, json=follow_input, headers=member_headers)
            self.assertEqual(replay.json()["run"]["id"], follow_run["id"])
            cancelled = await member.post(f"{follow_run_url}/cancel", headers=member_headers)
            self.assertEqual(cancelled.json()["run"]["status"], "cancelled")
            stale = await member.post(
                follow_url,
                json={**follow_input, "request_key": "stale-idea"},
                headers=member_headers,
            )
            self.assertEqual(stale.status_code, 422, stale.text)
            self.assertEqual(stale.json()["detail"]["code"], "idea_unavailable")

            retry = await member.post(
                f"{follow_run_url}/retry",
                json={"request_key": "retry-idea"},
                headers=member_headers,
            )
            self.assertEqual(retry.status_code, 202, retry.text)
            retry_run = retry.json()["run"]
            self.assertEqual(retry_run["idea"], follow_run["idea"])
            self.assertEqual(
                await execute_run_async(runtime, str(ws), retry_run["id"]), "completed"
            )
            self.assertEqual(user_messages[1][0], first_input["question"])
            self.assertIn(updated["instructions"], user_messages[1][-1])

            plain = await member.post(
                follow_url,
                json={"question": "Summarize", "request_key": "plain-follow"},
                headers=member_headers,
            )
            plain_run = plain.json()["run"]
            self.assertIsNone(plain_run["idea"])
            self.assertEqual(
                await execute_run_async(runtime, str(ws), plain_run["id"]), "completed"
            )
            self.assertEqual(
                user_messages[2], [first_input["question"], follow_input["question"], "Summarize"]
            )

            audit = (await owner.get(f"{base}/audit")).json()["events"]
            changes = [row for row in audit if row["target_type"] == "idea"]
            self.assertEqual(
                [row["action"] for row in changes], ["idea_deleted", "idea_updated", "idea_created"]
            )
            self.assertTrue(all(set(row["metadata"]) == {"name"} for row in changes))

    async def test_clarification_lifecycle(self) -> None:
        ws, _ = self._provision("clarification", "clarification-owner", "Clarifications")
        other_ws, _ = self._provision("other", "clarification-analyst", "Other workspace")
        questions = [
            {
                "header": "Currency",
                "question": "Which reporting currency?",
                "options": [
                    {"label": "USD"},
                    {"label": "TRY"},
                ],
            },
            {
                "header": "Horizon",
                "question": "Which review horizon?",
                "options": [
                    {"label": "One year"},
                    {"label": "Three years"},
                ],
            },
        ]
        tool_results = []

        async def complete(*, messages, **_kwargs):
            if messages[-1]["role"] == "user":
                msg = types.SimpleNamespace(
                    content="",
                    tool_calls=[
                        types.SimpleNamespace(
                            id="clarification_call",
                            function=types.SimpleNamespace(
                                name="ask_user",
                                arguments=json.dumps({"questions": questions}),
                            ),
                        )
                    ],
                )
                reason = "tool_calls"
            else:
                tool_results.append(messages[-1]["content"])
                msg = types.SimpleNamespace(content="Research is complete.", tool_calls=None)
                reason = "stop"
            return types.SimpleNamespace(
                choices=[types.SimpleNamespace(message=msg, finish_reason=reason)],
                usage=types.SimpleNamespace(prompt_tokens=80, completion_tokens=20),
            )

        fake = types.SimpleNamespace(
            chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=complete))
        )
        cfg = self._config(
            engine_mode="research", model_profile="tauric", per_run_token_limit=30_000
        )

        async def pending(client, path):
            async with asyncio.timeout(5):
                while True:
                    run = (await client.get(path)).json()["run"]
                    if run["pending_clarification"]:
                        return run["pending_clarification"]
                    if run["status"] not in ("queued", "running"):
                        self.fail(f"Run exited before asking a question: {run['error_code']}")
                    await asyncio.sleep(0.05)

        async with (
            self._worker_ctx(cfg, engine_factory=lambda _: HostedResearchEngine(client=fake)),
            self._client_ctx(cfg) as analyst,
            self._client_ctx(cfg) as owner,
        ):
            analyst_token, _ = await self._dev_login(
                analyst, subject="clarification-analyst", display_name="Analyst"
            )
            owner_token, _ = await self._dev_login(
                owner, subject="clarification-owner", display_name="Owner"
            )
            analyst_headers = {"X-CSRF-Token": analyst_token}
            owner_headers = {"X-CSRF-Token": owner_token}
            base = f"/api/v1/workspaces/{ws}"
            invite = await owner.post(f"{base}/invites", headers=owner_headers, json={})
            self.assertEqual(invite.status_code, 201, invite.text)
            accepted = await analyst.post(
                "/api/v1/invites/accept",
                headers=analyst_headers,
                json={"token": invite.json()["token"]},
            )
            self.assertEqual(accepted.status_code, 200, accepted.text)
            created = await analyst.post(
                f"{base}/sessions",
                headers=analyst_headers,
                json={"question": "Review the portfolio", "request_key": "with-answer"},
            )
            self.assertEqual(created.status_code, 201, created.text)
            sid = created.json()["session"]["id"]
            run_id = created.json()["run"]["id"]
            run_path = f"{base}/runs/{run_id}"
            request = await pending(analyst, run_path)
            session_path = f"{base}/sessions/{sid}"
            replayed = (await analyst.get(session_path)).json()["runs"][0]
            self.assertEqual(replayed["pending_clarification"], request)
            owner_view = (await owner.get(run_path)).json()["run"]
            self.assertTrue(owner_view["waiting_for_answer"])
            self.assertIsNone(owner_view["pending_clarification"])

            payload = {
                "request_id": request["request_id"],
                "answers": [
                    {"id": "0", "answer": "EUR in real terms"},
                    {"id": "1", "answer": "One year"},
                ],
            }
            answer_path = f"{run_path}/answer"
            forbidden = await owner.post(answer_path, json=payload, headers=owner_headers)
            self.assertEqual(forbidden.status_code, 403, forbidden.text)
            cross_workspace = await analyst.post(
                f"/api/v1/workspaces/{other_ws}/runs/{run_id}/answer",
                json=payload,
                headers=analyst_headers,
            )
            self.assertEqual(cross_workspace.status_code, 404, cross_workspace.text)
            self.assertEqual((await analyst.post(answer_path, json=payload)).status_code, 403)
            invalid = await analyst.post(
                answer_path,
                headers=analyst_headers,
                json={**payload, "answers": [payload["answers"][0]] * 2},
            )
            self.assertEqual(invalid.status_code, 422, invalid.text)

            replies = await asyncio.gather(
                *(
                    analyst.post(answer_path, json=payload, headers=analyst_headers)
                    for _ in range(2)
                )
            )
            self.assertEqual(sorted(reply.status_code for reply in replies), [200, 409])
            finished = await self._poll_run(analyst, ws, run_id, target={"completed"})
            self.assertIsNone(finished["pending_clarification"])
            self.assertIn("EUR in real terms", tool_results[0])
            replay = await analyst.get(f"{run_path}/events")
            signals = [
                frame["data"]
                for frame in _parse_sse(replay.text)
                if frame["event"] == "clarification_changed"
            ]
            self.assertEqual(signals, [{}, {}])
            self.assertNotIn(questions[0]["question"], replay.text)
            self.assertNotIn("EUR in real terms", replay.text)

            async def followup(key):
                response = await analyst.post(
                    f"{session_path}/runs",
                    headers=analyst_headers,
                    json={"question": "Check the mandate", "request_key": key},
                )
                self.assertEqual(response.status_code, 202, response.text)
                return response.json()["run"]["id"]

            with patch("trading_r1.saas.engine.ASK_USER_TIMEOUT_S", 0.4):
                timeout_id = await followup("timeout")
                await self._poll_run(analyst, ws, timeout_id, target={"completed"})
            self.assertIn("No answer was provided", tool_results[1])
            self.assertNotIn("USD", tool_results[1])

            cancel_id = await followup("cancel")
            cancel_path = f"{base}/runs/{cancel_id}"
            cancel_request = await pending(analyst, cancel_path)
            recent = (await analyst.get(f"{session_path}?recent=true&limit=1")).json()["runs"]
            self.assertEqual(recent[0]["pending_clarification"], cancel_request)
            cancelled = await analyst.post(f"{cancel_path}/cancel", headers=analyst_headers)
            self.assertEqual(cancelled.status_code, 200, cancelled.text)
            cancelled_run = cancelled.json()["run"]
            self.assertIsNone(cancelled_run["pending_clarification"])
            self.assertFalse(cancelled_run["waiting_for_answer"])
            await self._poll_run(analyst, ws, cancel_id, target={"cancelled"})
            replay = await analyst.get(f"{cancel_path}/events")
            self.assertIn(
                {"id": cancelled_run["cursor"], "event": "clarification_changed", "data": {}},
                _parse_sse(replay.text),
            )
            late = await analyst.post(
                f"{cancel_path}/answer",
                headers=analyst_headers,
                json={**payload, "request_id": cancel_request["request_id"]},
            )
            self.assertEqual(late.status_code, 409, late.text)
            self.assertEqual(len(tool_results), 2)

    async def test_09_auth_csrf_origin_and_health(self) -> None:
        ws, _ = self._provision("sec", "alice-09", "Sec Ws")
        cfg = self._config()
        async with self._client_ctx(cfg) as client:
            live = await client.get("/livez")
            self.assertEqual(live.status_code, 200)
            self.assertEqual(live.headers.get("x-content-type-options"), "nosniff")
            self.assertEqual(live.headers.get("x-frame-options"), "DENY")

            health = await client.get("/healthz")
            self.assertEqual(health.status_code, 200)

            auth_cfg = await client.get("/api/v1/auth/config")
            self.assertEqual(auth_cfg.status_code, 200)
            self.assertEqual(
                auth_cfg.json(),
                {"firebase": None, "dev_auth_enabled": True},
            )

            self.assertEqual((await client.get("/api/v1/workspaces")).status_code, 401)

            csrf, _ = await self._dev_login(client, subject="alice-09", display_name="Alice")
            # Missing CSRF header -> 403
            self.assertEqual(
                (
                    await client.post(
                        f"/api/v1/workspaces/{ws}/sessions",
                        json={"title": "No CSRF"},
                    )
                ).status_code,
                403,
            )
            # Wrong CSRF header -> 403
            self.assertEqual(
                (
                    await client.post(
                        f"/api/v1/workspaces/{ws}/sessions",
                        json={"title": "Wrong CSRF"},
                        headers={"X-CSRF-Token": "wrong-token"},
                    )
                ).status_code,
                403,
            )
            # Mismatched Origin -> 403
            self.assertEqual(
                (
                    await client.post(
                        f"/api/v1/workspaces/{ws}/sessions",
                        json={"title": "Bad Origin"},
                        headers={"X-CSRF-Token": csrf, "Origin": "https://evil.example"},
                    )
                ).status_code,
                403,
            )

        with tempfile.TemporaryDirectory() as dist_tmp:
            dist_dir = Path(dist_tmp)
            (dist_dir / "index.html").write_text("<!doctype html><html><div id=root></div></html>")
            spa_cfg = self._config(static_dir=dist_dir)
            async with self._client_ctx(spa_cfg) as spa_client:
                home = await spa_client.get("/")
                self.assertEqual(home.status_code, 200)
                self.assertIn("id=root", home.text)
                self.assertIn("content-security-policy", home.headers)
                deep = await spa_client.get(f"/w/{ws}/sessions/{uuid.uuid4()}")
                self.assertEqual(deep.status_code, 200)
                self.assertIn("id=root", deep.text)
                missing_api = await spa_client.get("/api/v1/nonexistent")
                self.assertEqual(missing_api.status_code, 404)

        real_dist = Path(__file__).resolve().parents[1] / "web" / "dist"
        if (real_dist / "index.html").is_file():
            real_cfg = self._config(static_dir=real_dist)
            async with self._client_ctx(real_cfg) as real_client:
                root_res = await real_client.get("/")
                self.assertEqual(root_res.status_code, 200)
                self.assertIn('<div id="root"></div>', root_res.text)
                self.assertIn("content-security-policy", root_res.headers)
                asset_paths = re.findall(r'(?:src|href)="(/assets/[^"]+)"', root_res.text)
                self.assertTrue(any(p.endswith(".js") for p in asset_paths), asset_paths)
                self.assertTrue(any(p.endswith(".css") for p in asset_paths), asset_paths)
                for asset_path in asset_paths:
                    asset_res = await real_client.get(asset_path)
                    self.assertEqual(asset_res.status_code, 200, asset_path)
                    expected = "javascript" if asset_path.endswith(".js") else "text/css"
                    self.assertIn(expected, asset_res.headers.get("content-type", ""))

    async def test_10_cli_migrate_provision_and_dev_e2e(self) -> None:
        cli_runner = "from trading_r1.cli import main; main()"
        base_env = {k: v for k, v in os.environ.items() if not k.startswith("QUA_SAAS_")}

        with tempfile.TemporaryDirectory(prefix="qua_dotenv_") as dotenv_tmp:
            dotenv_dir = Path(dotenv_tmp)
            (dotenv_dir / ".env").write_text(
                f"QUA_SAAS_DATABASE_URL={self._admin_url}\nQUA_SAAS_ENGINE_MODE=stub\n",
                encoding="utf-8",
            )

            mig_proc = subprocess.run(
                [sys.executable, "-c", cli_runner, "saas", "migrate"],
                env=base_env,
                cwd=dotenv_dir,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(mig_proc.returncode, 0, mig_proc.stderr + mig_proc.stdout)

            suffix = uuid.uuid4().hex[:8]
            subject = f"cli-owner-{suffix}"
            prov_proc = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    cli_runner,
                    "saas",
                    "provision",
                    "--slug",
                    f"cli-desk-{suffix}",
                    "--name",
                    "CLI Desk",
                    "--subject",
                    subject,
                    "--owner-name",
                    "CLI Owner",
                ],
                env=base_env,
                cwd=dotenv_dir,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(prov_proc.returncode, 0, prov_proc.stderr + prov_proc.stdout)
            m = re.search(r"workspace_id=([0-9a-f-]+)", prov_proc.stdout)
            self.assertIsNotNone(m, prov_proc.stdout)
            assert m is not None
            wid = m.group(1)

            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.bind(("127.0.0.1", 0))
                port = int(sock.getsockname()[1])

            dev_proc = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    cli_runner,
                    "saas",
                    "dev",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                ],
                env=base_env,
                cwd=dotenv_dir,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            try:
                origin = f"http://127.0.0.1:{port}"
                async with httpx.AsyncClient(base_url=origin, timeout=10.0) as http:
                    deadline = asyncio.get_running_loop().time() + 20.0
                    ready = False
                    while asyncio.get_running_loop().time() < deadline:
                        if dev_proc.poll() is not None:
                            out = dev_proc.stdout.read() if dev_proc.stdout else ""
                            self.fail(f"saas dev exited early ({dev_proc.returncode}): {out}")
                        try:
                            probe = await http.get("/livez")
                            if probe.status_code == 200:
                                ready = True
                                break
                        except httpx.HTTPError:
                            pass
                        await asyncio.sleep(0.15)
                    self.assertTrue(ready, "saas dev /livez did not become ready in time")

                    if (
                        Path(__file__).resolve().parents[1] / "web" / "dist" / "index.html"
                    ).is_file():
                        root = await http.get("/")
                        self.assertEqual(root.status_code, 200)
                        self.assertIn('<div id="root"></div>', root.text)

                    cfg_res = await http.get("/api/v1/auth/config")
                    self.assertEqual(cfg_res.status_code, 200)
                    self.assertTrue(cfg_res.json()["dev_auth_enabled"])

                    csrf, _ = await self._dev_login(http, subject=subject, display_name="CLI Owner")
                    sess_res = await http.post(
                        f"/api/v1/workspaces/{wid}/sessions",
                        json={"question": "Verify CLI E2E flow", "request_key": f"cli-{suffix}"},
                        headers={"X-CSRF-Token": csrf, "Origin": origin},
                    )
                    self.assertEqual(sess_res.status_code, 201, sess_res.text)
                    rid = sess_res.json()["run"]["id"]
                    await self._poll_run(http, UUID(wid), rid, target={"completed"}, timeout_s=15.0)

                    rep = await http.get(
                        f"/api/v1/workspaces/{wid}/runs/{rid}/report?format=markdown"
                    )
                    self.assertEqual(rep.status_code, 200, rep.text)
                    self.assertIn("Research brief", rep.text)
            finally:
                dev_proc.terminate()
                try:
                    dev_proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    dev_proc.kill()
                    dev_proc.wait(timeout=5)
                if dev_proc.stdout is not None:
                    dev_proc.stdout.close()

    async def test_11_terminal_dbos_workflows_release_abandoned_runs(self) -> None:
        ws, _ = self._provision("reconcile", "alice-11", "Reconciliation")
        cfg = self._config()
        async with self._client_ctx(cfg) as client:
            csrf, _ = await self._dev_login(client, subject="alice-11", display_name="Alice")
            headers = {"X-CSRF-Token": csrf}
            path = f"/api/v1/workspaces/{ws}/sessions"
            cancelled = await client.post(
                path,
                json={"question": "Abandoned queued run", "request_key": "q1"},
                headers=headers,
            )
            self.assertEqual(cancelled.status_code, 201, cancelled.text)
            cancelled_id = cancelled.json()["run"]["id"]
            dbos = DBOSClient(system_database_url=normalize_sqlalchemy_url(self._worker_url))
            try:
                await dbos.cancel_workflow_async(workflow_id_for(ws, cancelled_id))
            finally:
                dbos.destroy()

            failed = await client.post(
                path,
                json={"question": "Fail to store progress", "request_key": "q2"},
                headers=headers,
            )
            self.assertEqual(failed.status_code, 201, failed.text)
            failed_id = failed.json()["run"]["id"]
            with patch(
                "trading_r1.saas.worker._flush_live_batch", side_effect=RuntimeError("fixture")
            ):
                async with self._worker_ctx(cfg, queue_poll_interval_s=0.05):
                    await self._poll_run(client, ws, cancelled_id, target={"cancelled"})
                    await self._poll_run(client, ws, failed_id, target={"interrupted"})
                    usage = (await client.get(f"/api/v1/workspaces/{ws}/usage")).json()
                    self.assertEqual(usage["reserved"], 0)

    async def test_12_unlimited_per_run_token_limit_default(self) -> None:
        self.assertIsNone(HostedConfig(database_url=self._api_url).per_run_token_limit)
        ws_empty, _ = self._provision("empty", "alice-12", "Empty Ws", budget=0)
        ws_ok, _ = self._provision("unlim", "alice-12", "Unlimited Ws", budget=10_000)
        cfg = self._config(per_run_token_limit=None)

        async with self._client_ctx(cfg) as client:
            csrf, _ = await self._dev_login(client, subject="alice-12", display_name="Alice")
            rejected = await client.post(
                f"/api/v1/workspaces/{ws_empty}/sessions",
                json={"question": "Should reject empty workspace", "request_key": "u0"},
                headers={"X-CSRF-Token": csrf},
            )
            self.assertEqual(rejected.status_code, 429, rejected.text)
            self.assertEqual(rejected.json()["detail"]["code"], "quota_exceeded")

            admitted = await client.post(
                f"/api/v1/workspaces/{ws_ok}/sessions",
                json={"question": "Run without per-run limit", "request_key": "u1"},
                headers={"X-CSRF-Token": csrf},
            )
            self.assertEqual(admitted.status_code, 201, admitted.text)
            rid = admitted.json()["run"]["id"]
            pre_usage = (await client.get(f"/api/v1/workspaces/{ws_ok}/usage")).json()
            self.assertEqual(pre_usage["reserved"], 0)

            async with self._worker_ctx(cfg, queue_poll_interval_s=0.05):
                done = await self._poll_run(client, ws_ok, rid, target={"completed"})
                self.assertEqual(done["status"], "completed")
                post_usage = (await client.get(f"/api/v1/workspaces/{ws_ok}/usage")).json()
                self.assertEqual(post_usage["reserved"], 0)
                self.assertEqual(post_usage["used"], 1_200)

    async def test_13_session_hard_delete_permissions_cascade_and_usage_preservation(self) -> None:
        ws, _ = self._provision("del", "alice-13", "Delete Ws", budget=50_000)
        cfg = self._config(engine_mode="stub", conservative_cancel_cost=400)
        admin_engine = create_hosted_async_engine(self._admin_url)

        try:
            async with (
                self._worker_ctx(cfg, queue_poll_interval_s=0.05),
                self._client_ctx(cfg) as alice_client,
                self._client_ctx(cfg) as ben_client,
            ):
                alice_csrf, _ = await self._dev_login(
                    alice_client, subject="alice-13", display_name="Alice"
                )
                ben_csrf, _ = await self._dev_login(
                    ben_client, subject="ben-13", display_name="Ben"
                )
                inv = await alice_client.post(
                    f"/api/v1/workspaces/{ws}/invites",
                    json={"role": "member", "expires_hours": 24},
                    headers={"X-CSRF-Token": alice_csrf},
                )
                acc = await ben_client.post(
                    "/api/v1/invites/accept",
                    json={"token": inv.json()["token"]},
                    headers={"X-CSRF-Token": ben_csrf},
                )
                self.assertEqual(acc.status_code, 200, acc.text)

                # Alice creates an idle session; non-creator member Ben cannot delete it.
                alice_s = await alice_client.post(
                    f"/api/v1/workspaces/{ws}/sessions",
                    json={"question": "Alice completed turn", "request_key": "d-alice-1"},
                    headers={"X-CSRF-Token": alice_csrf},
                )
                self.assertEqual(alice_s.status_code, 201, alice_s.text)
                alice_sid = alice_s.json()["session"]["id"]
                await self._poll_run(
                    alice_client, ws, alice_s.json()["run"]["id"], target={"completed"}
                )

                denied = await ben_client.delete(
                    f"/api/v1/workspaces/{ws}/sessions/{alice_sid}",
                    headers={"X-CSRF-Token": ben_csrf},
                )
                self.assertEqual(denied.status_code, 403)

                # Ben creates a session with a failed run, retry, and attachment.
                png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
                att_res = await ben_client.post(
                    f"/api/v1/workspaces/{ws}/attachments?filename=chart.png",
                    content=png,
                    headers={"X-CSRF-Token": ben_csrf, "Content-Type": "image/png"},
                )
                self.assertEqual(att_res.status_code, 201, att_res.text)
                att_id = att_res.json()["attachment"]["id"]

                ben_s = await ben_client.post(
                    f"/api/v1/workspaces/{ws}/sessions",
                    json={
                        "question": "[stub:fail] Fail first",
                        "request_key": "d-ben-fail",
                        "attachment_ids": [att_id],
                    },
                    headers={"X-CSRF-Token": ben_csrf},
                )
                self.assertEqual(ben_s.status_code, 201, ben_s.text)
                ben_sid = ben_s.json()["session"]["id"]
                fail_rid = ben_s.json()["run"]["id"]
                await self._poll_run(ben_client, ws, fail_rid, target={"failed"})

                retry_res = await ben_client.post(
                    f"/api/v1/workspaces/{ws}/runs/{fail_rid}/retry",
                    json={"request_key": "d-ben-retry"},
                    headers={"X-CSRF-Token": ben_csrf},
                )
                self.assertEqual(retry_res.status_code, 202, retry_res.text)
                self.assertEqual(
                    [a["id"] for a in retry_res.json()["run"]["attachments"]], [att_id]
                )
                retry_rid = retry_res.json()["run"]["id"]
                await self._poll_run(ben_client, ws, retry_rid, target={"failed"})
                ok_res = await ben_client.post(
                    f"/api/v1/workspaces/{ws}/sessions/{ben_sid}/runs",
                    json={"question": "Ben completing turn", "request_key": "d-ben-ok"},
                    headers={"X-CSRF-Token": ben_csrf},
                )
                self.assertEqual(ok_res.status_code, 202, ok_res.text)
                ok_rid = ok_res.json()["run"]["id"]
                await self._poll_run(ben_client, ws, ok_rid, target={"completed"})

                # Deleting a session with a queued or running run fails with 409 session_busy.
                busy_s = await ben_client.post(
                    f"/api/v1/workspaces/{ws}/sessions",
                    json={"question": "[stub:slow] Busy turn", "request_key": "d-ben-slow"},
                    headers={"X-CSRF-Token": ben_csrf},
                )
                busy_sid = busy_s.json()["session"]["id"]
                busy_rid = busy_s.json()["run"]["id"]
                await self._poll_run(ben_client, ws, busy_rid, target={"running"})
                busy_del = await ben_client.delete(
                    f"/api/v1/workspaces/{ws}/sessions/{busy_sid}",
                    headers={"X-CSRF-Token": ben_csrf},
                )
                self.assertEqual(busy_del.status_code, 409)
                self.assertEqual(busy_del.json()["detail"]["code"], "session_busy")
                await ben_client.post(
                    f"/api/v1/workspaces/{ws}/runs/{busy_rid}/cancel",
                    headers={"X-CSRF-Token": ben_csrf},
                )
                await self._poll_run(ben_client, ws, busy_rid, target={"cancelled"})

                used_before = (await alice_client.get(f"/api/v1/workspaces/{ws}/usage")).json()[
                    "used"
                ]
                self.assertGreater(used_before, 0)

                # Creator Ben deletes idle session ben_sid; cascades cleanly under qua_api.
                del_res = await ben_client.delete(
                    f"/api/v1/workspaces/{ws}/sessions/{ben_sid}",
                    headers={"X-CSRF-Token": ben_csrf},
                )
                self.assertEqual(del_res.status_code, 200, del_res.text)
                self.assertEqual(del_res.json(), {"deleted": True, "session_id": ben_sid})
                self.assertEqual(
                    (
                        await alice_client.get(f"/api/v1/workspaces/{ws}/sessions/{ben_sid}")
                    ).status_code,
                    404,
                )

                # Owner Alice can delete another member's idle session (busy_sid).
                owner_del = await alice_client.delete(
                    f"/api/v1/workspaces/{ws}/sessions/{busy_sid}",
                    headers={"X-CSRF-Token": alice_csrf},
                )
                self.assertEqual(owner_del.status_code, 200, owner_del.text)

                used_after = (await alice_client.get(f"/api/v1/workspaces/{ws}/usage")).json()[
                    "used"
                ]
                self.assertEqual(used_after, used_before)

                audit = (await alice_client.get(f"/api/v1/workspaces/{ws}/audit")).json()["events"]
                deleted_events = [e for e in audit if e["action"] == "session_deleted"]
                self.assertEqual({e["target_id"] for e in deleted_events}, {ben_sid, busy_sid})

            async with admin_engine.connect() as conn:
                for table, col in (
                    (sessions, sessions.c.id),
                    (runs, runs.c.session_id),
                    (session_sources, session_sources.c.session_id),
                    (evidence_records, evidence_records.c.session_id),
                    (session_attachments, session_attachments.c.session_id),
                ):
                    cnt = await conn.scalar(
                        sa.select(sa.func.count())
                        .select_from(table)
                        .where(table.c.workspace_id == ws, col == UUID(ben_sid))
                    )
                    self.assertEqual(cnt, 0)
                ben_run_ids = [UUID(fail_rid), UUID(retry_rid), UUID(ok_rid)]
                for run_table in (reports, run_events, run_attachments):
                    cnt = await conn.scalar(
                        sa.select(sa.func.count())
                        .select_from(run_table)
                        .where(
                            run_table.c.workspace_id == ws,
                            run_table.c.run_id.in_(ben_run_ids),
                        )
                    )
                    self.assertEqual(cnt, 0)
        finally:
            await admin_engine.dispose()

    async def test_14_chat_attachments_upload_multimodal_followup_and_isolation(self) -> None:
        ws_a, _ = self._provision("att-a", "alice-14", "Att A", budget=100_000)
        ws_b, _ = self._provision("att-b", "bob-14", "Att B", budget=100_000)
        observed_messages: list[list[dict[str, object]]] = []

        class _FakeCompletions:
            async def create(self, **kwargs: object) -> types.SimpleNamespace:
                messages = kwargs["messages"]
                assert isinstance(messages, list)
                observed_messages.append(messages)
                turn_no = len(observed_messages)
                msg = types.SimpleNamespace(
                    content=f"Turn {turn_no} verified attachments.",
                    tool_calls=None,
                )
                return types.SimpleNamespace(
                    choices=[types.SimpleNamespace(message=msg, finish_reason="stop")],
                    usage=types.SimpleNamespace(prompt_tokens=150, completion_tokens=30),
                )

        fake_client = types.SimpleNamespace(
            chat=types.SimpleNamespace(completions=_FakeCompletions())
        )
        cfg = self._config(
            engine_mode="research",
            model_profile="tauric",
            per_run_token_limit=None,
            allowed_tools=("web.search", "core.calc"),
            provider_credentials={"TAURIC_API_KEY": "tenant-tauric-secret"},
        )

        def _engine_factory(_cfg: HostedConfig) -> HostedResearchEngine:
            return HostedResearchEngine(client=fake_client)

        admin_engine = create_hosted_async_engine(self._admin_url)
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"P" * 32
        pdf_bytes = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n"
        csv_bytes = b"ticker,margin\nTHYAO,18.4\n"

        try:
            async with (
                self._worker_ctx(cfg, engine_factory=_engine_factory, queue_poll_interval_s=0.05),
                self._client_ctx(cfg) as alice_client,
                self._client_ctx(cfg) as bob_client,
            ):
                alice_csrf, _ = await self._dev_login(
                    alice_client, subject="alice-14", display_name="Alice"
                )
                bob_csrf, _ = await self._dev_login(
                    bob_client, subject="bob-14", display_name="Bob"
                )

                bad_type = await alice_client.post(
                    f"/api/v1/workspaces/{ws_a}/attachments?filename=bad.svg",
                    content=b"<svg/>",
                    headers={"X-CSRF-Token": alice_csrf, "Content-Type": "image/svg+xml"},
                )
                self.assertEqual(bad_type.status_code, 415)

                spoof = await alice_client.post(
                    f"/api/v1/workspaces/{ws_a}/attachments?filename=fake.png",
                    content=pdf_bytes,
                    headers={"X-CSRF-Token": alice_csrf, "Content-Type": "image/png"},
                )
                self.assertEqual(spoof.status_code, 400)

                temp_res = await alice_client.post(
                    f"/api/v1/workspaces/{ws_a}/attachments?filename=temp.png",
                    content=png_bytes,
                    headers={"X-CSRF-Token": alice_csrf, "Content-Type": "image/png"},
                )
                self.assertEqual(temp_res.status_code, 201)
                temp_id = temp_res.json()["attachment"]["id"]
                self.assertEqual(
                    (
                        await alice_client.delete(
                            f"/api/v1/workspaces/{ws_a}/attachments/{temp_id}",
                            headers={"X-CSRF-Token": alice_csrf},
                        )
                    ).status_code,
                    200,
                )
                self.assertEqual(
                    (
                        await alice_client.get(f"/api/v1/workspaces/{ws_a}/attachments/{temp_id}")
                    ).status_code,
                    404,
                )

                up_img = await alice_client.post(
                    f"/api/v1/workspaces/{ws_a}/attachments?filename=chart.png",
                    content=png_bytes,
                    headers={"X-CSRF-Token": alice_csrf, "Content-Type": "image/png"},
                )
                up_pdf = await alice_client.post(
                    f"/api/v1/workspaces/{ws_a}/attachments?filename=filing.pdf",
                    content=pdf_bytes,
                    headers={"X-CSRF-Token": alice_csrf, "Content-Type": "application/pdf"},
                )
                up_csv = await alice_client.post(
                    f"/api/v1/workspaces/{ws_a}/attachments?filename=metrics.csv",
                    content=csv_bytes,
                    headers={"X-CSRF-Token": alice_csrf, "Content-Type": "text/csv"},
                )
                img_id = up_img.json()["attachment"]["id"]
                pdf_id = up_pdf.json()["attachment"]["id"]
                csv_id = up_csv.json()["attachment"]["id"]

                # Tenant isolation across workspaces
                self.assertEqual(
                    (
                        await bob_client.get(f"/api/v1/workspaces/{ws_a}/attachments/{img_id}")
                    ).status_code,
                    404,
                )
                cross_bind = await bob_client.post(
                    f"/api/v1/workspaces/{ws_b}/sessions",
                    json={
                        "question": "Steal ws_a attachment",
                        "request_key": "steal-1",
                        "attachment_ids": [img_id],
                    },
                    headers={"X-CSRF-Token": bob_csrf},
                )
                self.assertEqual(cross_bind.status_code, 422)

                # Turn 1 with all 3 attachments
                t1 = await alice_client.post(
                    f"/api/v1/workspaces/{ws_a}/sessions",
                    json={
                        "question": "Inspect attached filing and chart",
                        "request_key": "att-t1",
                        "attachment_ids": [img_id, pdf_id, csv_id],
                    },
                    headers={"X-CSRF-Token": alice_csrf},
                )
                self.assertEqual(t1.status_code, 201, t1.text)
                sid = t1.json()["session"]["id"]
                rid_t1 = t1.json()["run"]["id"]
                self.assertEqual(
                    [a["id"] for a in t1.json()["run"]["attachments"]], [img_id, pdf_id, csv_id]
                )
                await self._poll_run(alice_client, ws_a, rid_t1, target={"completed"})

                # Bound attachment cannot be deleted independently, and downloads with sandbox CSP
                in_use = await alice_client.delete(
                    f"/api/v1/workspaces/{ws_a}/attachments/{img_id}",
                    headers={"X-CSRF-Token": alice_csrf},
                )
                self.assertEqual(in_use.status_code, 409)
                dl = await alice_client.get(f"/api/v1/workspaces/{ws_a}/attachments/{img_id}")
                self.assertEqual(dl.status_code, 200)
                self.assertEqual(dl.content, png_bytes)
                self.assertEqual(dl.headers.get("content-security-policy"), "sandbox")
                self.assertTrue(dl.headers.get("content-disposition", "").startswith("inline;"))

                # Verify Turn 1 model input received multimodal blocks
                user_t1 = observed_messages[0][1]
                content_t1 = user_t1["content"]
                assert isinstance(content_t1, list)
                self.assertEqual(content_t1[1]["type"], "image_url")
                self.assertEqual(content_t1[2]["type"], "file")
                self.assertIn("THYAO,18.4", str(content_t1[3]["text"]))

                # Verify continuation_messages stores lightweight attachment_ref (no raw base64)
                async with admin_engine.connect() as conn:
                    cont = await conn.scalar(
                        sa.select(runs.c.continuation_messages).where(
                            runs.c.workspace_id == ws_a, runs.c.id == UUID(rid_t1)
                        )
                    )
                self.assertNotIn("data_b64", json.dumps(cont))
                self.assertEqual(cont[0]["content"][1]["type"], "attachment_ref")

                # Turn 2 follow-up re-hydrates Turn 1 attachments in history
                t2 = await alice_client.post(
                    f"/api/v1/workspaces/{ws_a}/sessions/{sid}/runs",
                    json={"question": "Compare to prior quarter", "request_key": "att-t2"},
                    headers={"X-CSRF-Token": alice_csrf},
                )
                self.assertEqual(t2.status_code, 202, t2.text)
                await self._poll_run(
                    alice_client, ws_a, t2.json()["run"]["id"], target={"completed"}
                )
                t2_history_user = observed_messages[1][1]
                t2_blocks = t2_history_user["content"]
                assert isinstance(t2_blocks, list)
                self.assertEqual(t2_blocks[1]["type"], "image_url")
                self.assertEqual(t2_blocks[2]["type"], "file")

                # Deleting the session cascades all attachments
                del_s = await alice_client.delete(
                    f"/api/v1/workspaces/{ws_a}/sessions/{sid}",
                    headers={"X-CSRF-Token": alice_csrf},
                )
                self.assertEqual(del_s.status_code, 200)
                async with admin_engine.connect() as conn:
                    att_cnt = await conn.scalar(
                        sa.select(sa.func.count())
                        .select_from(session_attachments)
                        .where(session_attachments.c.workspace_id == ws_a)
                    )
                    ra_cnt = await conn.scalar(
                        sa.select(sa.func.count())
                        .select_from(run_attachments)
                        .where(run_attachments.c.workspace_id == ws_a)
                    )
                    self.assertEqual(att_cnt, 0)
                    self.assertEqual(ra_cnt, 0)
        finally:
            await admin_engine.dispose()

    async def test_15_stock_wiki_reuses_facts_and_discards_a_stale_draft(self) -> None:
        cfg = self._config()
        ws, uid = self._provision("wiki", "wiki-analyst", "Wiki Analyst")
        worker = create_hosted_async_engine(cfg.effective_worker_url(), pool_size=1, max_overflow=0)
        api = create_hosted_async_engine(cfg.database_url)
        self.addAsyncCleanup(worker.dispose)
        self.addAsyncCleanup(api.dispose)
        from trading_r1.saas.wiki.freshness import _latest_close

        symbol = f"W{uuid.uuid4().hex[:7].upper()}"
        now = utc_now()
        day = _latest_close(now.astimezone(bist.istanbul())).date().isoformat()

        def statement(revenue: int):
            return adapters.normalize_bist_statements(
                symbol,
                financial_group="XI_29",
                sector=None,
                income_rows=[{"period": "2026Q3", "revenue": revenue, "operating_profit": 20}],
                checked_at=utc_now(),
            )

        fetchers = {
            "kap_disclosures": AsyncMock(
                return_value=adapters.normalize_istfin_disclosures(
                    symbol,
                    [
                        {
                            "id": int(uuid.uuid4().hex[:14], 16),
                            "title": "Quarterly report",
                            "type": "FR",
                            "symbols": [symbol],
                            "published_at": now.isoformat(),
                        }
                    ],
                )
            ),
            "daily_prices": AsyncMock(
                return_value=adapters.normalize_bist_prices(symbol, [{"date": day, "close": 100}])
            ),
            "daily_ratios": AsyncMock(
                return_value=adapters.normalize_istfin_ratios(
                    symbol, [{"day": day, "values": {"pe": 10}}]
                )
            ),
            "financial_statements": AsyncMock(side_effect=lambda _symbol: statement(100)),
        }
        enqueued = AsyncMock()
        wiki = WikiService(
            worker,
            app_db=api,
            workspace_id=ws,
            user_id=uid,
            fetchers=fetchers,
            enqueue_brief=enqueued,
        )
        first = await wiki.read_brief(symbol)
        self.assertTrue(first["pending_refresh"]["latest_earnings"])
        self.assertEqual(first["entity"]["canonical_key"], f"XIST:{symbol}")
        self.assertEqual(
            first["key_metrics"], (await wiki.read_brief(f"{symbol}.IS"))["key_metrics"]
        )
        for fetch in fetchers.values():
            fetch.assert_awaited_once()
        self.assertTrue(any(call.args[1] == "latest_earnings" for call in enqueued.await_args_list))

        checkpoint = await wiki.list_changes(symbol=symbol, advance_checkpoint=True, limit=1)
        following = await wiki.list_changes(symbol=symbol)
        self.assertTrue(checkpoint["has_more"])
        self.assertEqual(following["since_commit_seq"], checkpoint["next_since_commit_seq"])
        self.assertTrue(following["observations"])

        async def restate(_entity, _section, inputs):
            async with worker.begin() as conn:
                await IngestionService().ingest_batch(conn, statement(125))
            return "Old earnings draft", inputs["observations"][:1], 20, "stub-wiki"

        entity_id = UUID(first["entity"]["id"])
        writer = BriefWriter(worker, platform_daily_token_budget=100_000, generator=restate)
        stale = await writer.write_section(entity_id, "latest_earnings")
        self.assertEqual(stale.status, "stale_discarded")
        self.assertTrue(stale.requeue)

        async def draft(_entity, _section, inputs):
            self.assertTrue(any(row["value_numeric"] == "125" for row in inputs["observations"]))
            return "Restated earnings draft", inputs["observations"][:1], 20, "stub-wiki"

        writer = BriefWriter(worker, platform_daily_token_budget=100_000, generator=draft)
        current = await writer.write_section(entity_id, "latest_earnings", stale.pending_basis_hash)
        self.assertEqual(current.status, "published")
        await wiki.write_note(symbol, "Workspace research note", section_key="latest_earnings")

        async with self._client_ctx(cfg) as client:
            await self._dev_login(client, subject="wiki-analyst", display_name="Wiki Analyst")
            path = f"/api/v1/workspaces/{ws}/wiki"
            response = await client.get(f"{path}/entities/XIST:{symbol}/brief")
            self.assertEqual(response.status_code, 200, response.text)
            view = response.json()
            self.assertFalse(view["pending_refresh"]["latest_earnings"])
            self.assertEqual(
                view["sections"]["latest_earnings"]["body_markdown"], "Restated earnings draft"
            )
            self.assertEqual(view["notes"][0]["body_markdown"], "Workspace research note")
            response = await client.get(f"{path}/changes", params={"symbol": symbol, "limit": 1})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(
                response.json()["next_since_commit_seq"], checkpoint["next_since_commit_seq"]
            )

    async def test_16_stock_wiki_freezes_scan_membership_and_change_cutoff(self) -> None:
        cfg = self._config()
        ws, uid = self._provision("wiki-scan", "wiki-scanner", "Wiki Scanner")
        other_ws, _ = self._provision("wiki-other", "wiki-scanner", "Other Workspace")
        worker = create_hosted_async_engine(cfg.effective_worker_url())
        api = create_hosted_async_engine(cfg.database_url)
        self.addAsyncCleanup(worker.dispose)
        self.addAsyncCleanup(api.dispose)
        now = utc_now()
        today = now.astimezone(bist.istanbul()).date()
        original = today - timedelta(days=1)
        universe = "XIST:XU100"
        first, second = "XIST:WIKIONE", "XIST:WIKITWO"
        roster = adapters.normalize_bist_index_roster(
            universe, [{"symbol": first}], as_of_date=original, checked_at=now
        )

        def statement(symbol, revenue):
            return adapters.normalize_bist_statements(
                symbol,
                financial_group="XI_29",
                sector=None,
                income_rows=[
                    {"period": "2025Q3", "revenue": 100, "operating_profit": 10},
                    {"period": "2026Q3", "revenue": revenue, "operating_profit": 20},
                ],
                checked_at=utc_now(),
            )

        ingestion = IngestionService()
        async with worker.begin() as conn:
            await ingestion.ingest_batch(conn, roster)
            await ingestion.ingest_batch(conn, statement(first, 100))
        service = WikiService(worker, app_db=api, workspace_id=ws, user_id=uid)
        saved = await service.run_scan(save_as="Margin screen")
        self.assertEqual(saved["coverage_summary"]["comparable"], 1)
        self.assertEqual(saved["matches"][0]["canonical_key"], first)
        self.assertEqual(float(saved["matches"][0]["change"]), 10)

        async with worker.begin() as conn:
            existing = await scans.resolve_active_members(conn, universe, today)
            rebalance = adapters.normalize_bist_index_roster(
                universe, [{"symbol": second}], as_of_date=today, existing_members=existing
            )
            await ingestion.ingest_batch(conn, rebalance)
            self.assertEqual(await scans.resolve_active_members(conn, universe, original), existing)
            self.assertEqual(
                await scans.resolve_active_members(conn, universe, today), {second: today}
            )
            late = await ingestion.ingest_batch(conn, statement(first, 125))
            await ingestion.ingest_batch(conn, statement(second, 200))
        changes = await service.list_changes(scan_id=saved["scan_id"], limit=1)
        self.assertEqual(changes["since_commit_seq"], saved["wiki_commit_seq"])
        self.assertEqual({row["commit_seq"] for row in changes["observations"]}, {late.commit_seq})
        self.assertGreater(len(changes["observations"]), 1)
        self.assertFalse(changes["has_more"])
        replay = await service.run_scan(scan_id=saved["scan_id"])
        self.assertEqual(replay["matches"][0]["canonical_key"], second)
        self.assertEqual(replay["scan_id"], saved["scan_id"])
        self.assertNotEqual(replay["run_id"], saved["run_id"])

        async with self._client_ctx(cfg) as client:
            await self._dev_login(client, subject="wiki-scanner", display_name="Wiki Scanner")
            path = f"/api/v1/workspaces/{ws}/wiki/scans"
            listing = await client.get(path)
            self.assertEqual(listing.status_code, 200, listing.text)
            self.assertEqual([scan["id"] for scan in listing.json()["scans"]], [saved["scan_id"]])
            suffix = f"/{saved['scan_id']}/runs/{saved['run_id']}"
            run = await client.get(path + suffix)
            self.assertEqual(run.status_code, 200, run.text)
            self.assertEqual(run.json()["results"]["member_keys"], [first])
            self.assertEqual(run.json()["wiki_commit_seq"], saved["wiki_commit_seq"])
            other = await client.get(f"/api/v1/workspaces/{other_ws}/wiki/scans" + suffix)
            self.assertEqual(other.status_code, 404)
