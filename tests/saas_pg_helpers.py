# SPDX-License-Identifier: Apache-2.0

"""Shared PostgreSQL + RLS test harness for hosted SaaS integration tests."""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy.engine import make_url

from trading_r1.saas.config import HostedConfig
from trading_r1.saas.engine import EngineRunOutcome, EngineRunRequest, EventEmit
from trading_r1.saas.migrate import apply_role_grants, provision_workspace, run_migrations
from trading_r1.saas.worker import start_worker, stop_worker


def role_url(base_url: str, role: str, password: str) -> str:
    url = make_url(base_url).set(username=role, password=password)
    return url.render_as_string(hide_password=False)


def setup_test_postgres(cls: type[unittest.TestCase]) -> tuple[str, str, str]:
    """Start or attach to a test PostgreSQL server, migrate, and configure runtime roles."""
    admin_url = os.environ.get("QUA_TEST_DATABASE_URL", "").strip()
    if not admin_url:
        try:
            import pgserver
        except ImportError as exc:
            raise unittest.SkipTest("QUA_TEST_DATABASE_URL and pgserver unavailable") from exc
        tmpdir = tempfile.TemporaryDirectory(prefix="qua_pg_")
        cls.addClassCleanup(tmpdir.cleanup)
        server = pgserver.get_server(str(Path(tmpdir.name) / "data"))
        cls.addClassCleanup(server.cleanup)
        admin_url = str(server.get_uri())

    run_migrations(admin_url)
    apply_role_grants(
        admin_url,
        api_role="qua_api",
        api_password="api-test-password",
        worker_role="qua_worker",
        worker_password="worker-test-password",
    )
    return (
        admin_url,
        role_url(admin_url, "qua_api", "api-test-password"),
        role_url(admin_url, "qua_worker", "worker-test-password"),
    )


def provision_test_workspace(
    admin_url: str,
    prefix: str,
    name: str,
    *,
    budget_limit: int = 50_000,
) -> tuple[UUID, UUID, str]:
    subject = f"{prefix}-{name}-{uuid4().hex[:8]}"
    workspace, user = provision_workspace(
        admin_url,
        slug=subject,
        name=name,
        owner_issuer="dev",
        owner_subject=subject,
        owner_name=subject,
        owner_email=f"{subject}@example.com",
        budget_limit=budget_limit,
    )
    return workspace, user, subject


class StubResearchEngine:
    """Deterministic stub engine for end-to-end PostgreSQL/DBOS tests."""

    def __init__(self, *, step_delay_s: float = 0.04) -> None:
        self._step_delay_s = step_delay_s

    async def execute(
        self,
        req: EngineRunRequest,
        on_event: EventEmit,
    ) -> EngineRunOutcome:
        if req.question.startswith("[stub:fail]"):
            return EngineRunOutcome(status="failed", error_code="provider_unavailable")
        if req.question.startswith("[stub:slow]"):
            await asyncio.sleep(2)
        on_event("phase", {"label": "planning"})
        on_event(
            "plan",
            {
                "items": [
                    {"step": "Check BIST filings", "status": "in_progress"},
                    {"step": "Synthesize findings", "status": "pending"},
                ]
            },
        )
        await asyncio.sleep(self._step_delay_s)

        ev_id = f"e{req.next_evidence_num}"
        src_index = max((int(s["source_index"]) for s in req.prior_sources), default=0) + 1
        src_url = f"https://www.kap.org.tr/tr/Bildirim/{100000 + src_index}"
        src_title = f"KAP Filing #{src_index}"
        ev_dict = {
            "id": ev_id,
            "tool": "data_market_bist",
            "args": {"symbol": "XIST:THYAO"},
            "payload": {"symbol": "XIST:THYAO", "close": 312.5},
            "meta": {"source": "KAP via borsapy", "as_of": "2026-11-25", "subject": "XIST:THYAO"},
            "run": req.run_id,
        }
        if req.on_evidence is not None:
            req.on_evidence(ev_dict)
        on_event("tool_call", {"name": "data_market_bist", "call_id": f"c{src_index}", "round": 1})
        on_event(
            "record",
            {
                "id": ev_id,
                "tool": "data_market_bist",
                "subject": "XIST:THYAO",
                "as_of": "2026-11-25",
            },
        )
        on_event(
            "source",
            {
                "index": src_index,
                "url": src_url,
                "title": src_title,
                "headline": "Stub filing",
                "as_of": "2026-11-25",
            },
        )
        on_event(
            "tool_result",
            {
                "name": "data_market_bist",
                "call_id": f"c{src_index}",
                "ok": True,
                "elapsed_s": round(self._step_delay_s, 2),
                "round": 1,
            },
        )
        await asyncio.sleep(self._step_delay_s)

        answer = (
            f"# Research brief\n\n"
            f"Question: {req.question}\n\n"
            f"Summary findings grounded in [{src_index}].\n\n"
            f"## References\n\n"
            f"- [{src_index}] [{src_title}]({src_url})\n"
        )
        new_source = {
            "source_index": src_index,
            "url": src_url,
            "title": src_title,
            "as_of": "2026-11-25",
            "evidence_id": ev_id,
        }
        citations = [
            *[
                {
                    "index": int(s["source_index"]),
                    "url": str(s["url"]),
                    "title": str(s["title"]),
                    "evidence_id": s.get("evidence_id"),
                }
                for s in req.prior_sources
            ],
            {
                "index": src_index,
                "url": src_url,
                "title": src_title,
                "evidence_id": ev_id,
            },
        ]
        return EngineRunOutcome(
            status="completed",
            report_markdown=answer,
            citations=citations,
            data_summary=[
                {
                    "evidence_id": ev_id,
                    "call": "data_market_bist(symbol=XIST:THYAO)",
                    "source": "KAP via borsapy",
                    "as_of": "2026-11-25",
                    "ok": True,
                }
            ],
            continuation_messages=[
                {"role": "user", "content": req.question},
                {"role": "assistant", "content": answer},
            ],
            evidence_records=[ev_dict],
            new_sources=[new_source],
            token_usage={"stub-bist-1": {"in": 800, "out": 400, "calls": 1}},
            reported_tokens=1_200,
            model="stub-bist-1",
            elapsed_s=round(self._step_delay_s * 2, 2),
        )


async def start_worker_async(config: HostedConfig, **kwargs: Any) -> Any:
    return await asyncio.to_thread(start_worker, config, **kwargs)


async def stop_worker_async() -> None:
    await asyncio.to_thread(stop_worker)
