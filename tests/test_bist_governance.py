# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import datetime as dt
import json
import unittest
from collections import deque
from dataclasses import replace
from unittest.mock import AsyncMock, Mock, patch

from trading_r1.contract.spec import Provenance, Result, ToolError, ToolSpec
from trading_r1.providers import usage
from trading_r1.providers.base import AssistantTurn, ToolCall
from trading_r1.providers.profiles import get_profile
from trading_r1.research import run_research
from trading_r1.runtime.dispatch import dispatch
from trading_r1.runtime.run_state import RunContext
from trading_r1.runtime.skill_registry import SkillSessionState
from trading_r1.runtime.sources import source_scope
from trading_r1.runtime.tool_registry import ToolRegistry, ToolSessionState
from trading_r1.state.runtime_config import RuntimeConfig
from trading_r1.tools.core import bist_governance as governance
from trading_r1.tools.data.market.istfin import ISTFIN_SPECS
from trading_r1.tools.web.cache import FetchCache


def _call(name: str, **args) -> AssistantTurn:
    return AssistantTurn(
        finish_reason="tool_calls", tool_calls=[ToolCall("call_" + name, name, json.dumps(args))]
    )


def _turns(*turns):
    queued = deque(turns)

    class Caller:
        async def turn(self, messages, tools, **kwargs):
            usage.record("backbone", 11, 7)
            return queued.popleft()

    return Caller()


def _registry(*, available: asyncio.Event | None = None, proceed: asyncio.Event | None = None):
    registry = ToolRegistry()
    news, disclosure = ISTFIN_SPECS[:2]
    filing = {
        "id": 1654253,
        "title": "Customs administrative decision",
        "type": "ODA",
        "symbols": ["XIST:CCOLA"],
        "publishedAt": "2026-08-21T21:04:53+03:00",
        "isUpdate": False,
        "isCorrection": False,
    }

    async def list_filings(req):
        if available is not None:
            available.set()
            await proceed.wait()
        # This fixture mirrors the public KAP disclosure titled Gümrük İşlemlerine İlişkin
        # İdari Karar ve Hukuki Süreç Hakkında.
        if not req.start <= dt.date(2026, 8, 21) <= req.end:
            raise AssertionError("The lookup did not cover the older filing")
        return Result(
            news.output(
                items=[filing],
                coverage={
                    "narrowed": False,
                    "queried_from": req.start.isoformat(),
                    "queried_to": req.end.isoformat(),
                },
            )
        )

    async def read_filing(req):
        if req.disclosure_id != filing["id"]:
            raise AssertionError("Opened an unlisted filing")
        from trading_r1.runtime.sources import cite_source

        citation = cite_source(
            "https://www.kap.org.tr/tr/Bildirim/1654253", filing["title"], filing["title"]
        )
        return Result(
            disclosure.output(
                disclosure={
                    **filing,
                    "citation": citation,
                    "attachments": [],
                    "content": [
                        {"type": "text", "value": "TRY 2.12B customs fine, subject to appeal."}
                    ],
                }
            ),
            Provenance(source="KAP"),
        )

    for spec, handler in ((news, list_filings), (disclosure, read_filing)):
        registry.register(
            ToolSpec(
                name=spec.name,
                display_name=spec.display_name,
                description=spec.description,
                result_kind=spec.result_kind,
                tier=spec.tier,
                request_schema=spec.request_schema,
                output=spec.output,
                handler=handler,
            )
        )
    return registry


def _reviewer(registry, caller):
    run = RunContext(ToolSessionState(), SkillSessionState(), lambda *_: None)
    reviewer = governance.GovernanceReviewer(registry, run, caller)
    registry.register(reviewer.spec())
    return reviewer


class GovernanceReviewerTests(unittest.IsolatedAsyncioTestCase):
    async def test_normal_research_finalizes_before_returning_and_leaves_local_tools_alone(self):
        profile = get_profile("vllm", env={}).model_copy(update={"context_window": 32_768})
        for hosted in (False, True):
            with self.subTest(hosted=hosted):
                completed = asyncio.Event()

                async def turn(
                    _caller, messages, tools, *, hosted=hosted, completed=completed, **kwargs
                ):
                    review_tool = any(
                        tool["function"]["name"] == governance.TOOL_NAME for tool in tools or []
                    )
                    self.assertEqual(review_tool, hosted)
                    if hosted and not completed.is_set():
                        completed.set()
                        return _call(governance.TOOL_NAME, action="start", symbols=["CCOLA"])
                    return AssistantTurn(content="Report.", finish_reason="stop")

                with patch("trading_r1.runtime.model_call.ModelCaller.turn", turn):
                    result = await run_research(
                        "Rank the BIST companies.",
                        profile=profile,
                        reader_profile=profile,
                        client=object(),
                        config=RuntimeConfig(),
                        allowed_tools=(),
                        use_bist_governance=hosted,
                    )
                self.assertEqual(result["termination"], "answer")
                if hosted:
                    self.assertIn("governance review", result["text"].lower())
                    self.assertIn("CCOLA", result["text"])
                else:
                    self.assertEqual(result["text"].strip(), "Report.")

    async def test_one_task_covers_shortlist_and_links_only_read_filings(self):
        started, release = asyncio.Event(), asyncio.Event()
        registry = _registry(available=started, proceed=release)
        caller = _turns(
            _call(governance._NEWS, symbols=json.dumps(["XIST:CCOLA", "XIST:BIMAS"])),
            _call(governance._DISCLOSURE, disclosure_id="1654253"),
            AssistantTurn(
                content=json.dumps(
                    [
                        {
                            "symbol": "XIST:CCOLA",
                            "category": "legal_regulatory",
                            "status": "concern_found",
                            "finding": "TRY 2.12B customs fine under appeal.",
                            "evidence_ids": ["e3"],
                        },
                        {
                            "symbol": "XIST:BIMAS",
                            "category": "legal_regulatory",
                            "status": "checked_no_concern",
                            "finding": "No concerns.",
                            "evidence_ids": ["e3"],
                        },
                        {
                            "symbol": "XIST:CCOLA",
                            "category": "audit_opinion",
                            "status": "checked_no_concern",
                            "finding": "Assumed clean from listing.",
                            "evidence_ids": ["e2"],
                        },
                        {"symbol": "XIST:BIMAS", "category": "invalid"},
                    ]
                )[:-1]
            ),
        )
        reviewer = _reviewer(registry, caller)
        state = reviewer.run.session_state
        bibliography = FetchCache()

        async def invoke(**args):
            return await dispatch(
                governance.TOOL_NAME, args, registry=registry, session_state=state
            )

        with source_scope(bibliography), usage.metered() as metered:
            try:
                first = await invoke(
                    action="start", symbols=["CCOLA.IS", "BIMAS", "XIST:CCOLA"], as_of="2026-12-02"
                )
                self.assertTrue(first.ok, first.text)
                await asyncio.wait_for(started.wait(), 1)
                task = reviewer.task
                self.assertFalse(task.done())
                duplicate = await reviewer.handle(
                    governance.ReviewRequest(
                        action="start",
                        symbols=["BIMAS", "CCOLA"],
                        as_of="2026-12-02",
                    )
                )
                self.assertEqual(duplicate.output.status, "started")
                self.assertIs(reviewer.task, task)
                with self.assertRaises(ToolError):
                    await reviewer.handle(
                        governance.ReviewRequest(action="start", symbols=["TUPRS"])
                    )
                release.set()
                result = await invoke(action="collect")
            finally:
                await reviewer.close()

        self.assertTrue(result.ok, result.text)
        self.assertEqual(result.payload["symbols"], ["XIST:CCOLA", "XIST:BIMAS"])
        self.assertEqual(result.payload["status"], "partial")
        self.assertIn(
            "The reviewer returned an incomplete list of findings.", result.payload["coverage_gaps"]
        )
        self.assertIn("Some review findings had invalid fields.", result.payload["coverage_gaps"])
        checks = {(c["symbol"], c["category"]): c for c in result.payload["checks"]}
        self.assertEqual(len(checks), 8)
        decision = checks["XIST:CCOLA", "legal_regulatory"]
        self.assertEqual(decision["status"], "concern_found")
        self.assertEqual(decision["citations"], [1])
        self.assertEqual(decision["evidence_dates"], ["2026-08-21"])
        self.assertEqual(
            checks["XIST:BIMAS", "legal_regulatory"]["status"], "insufficient_evidence"
        )
        self.assertEqual(checks["XIST:CCOLA", "audit_opinion"]["status"], "insufficient_evidence")
        self.assertEqual(state.evidence.get(result.evidence_id).inputs, ("e3",))
        self.assertEqual(bibliography.citations[0].record, "e3")
        self.assertEqual(metered["backbone"], {"calls": 3, "prompt": 33, "completion": 21})

    async def test_source_limit_reserves_a_final_turn_for_findings(self):
        calls = [ToolCall(f"call_{n}", governance._NEWS, "{}") for n in range(5)]
        batches = AssistantTurn(finish_reason="tool_calls", tool_calls=calls)
        turn = AsyncMock(side_effect=[batches, batches, batches, AssistantTurn(content="[]")])
        reviewer = _reviewer(_registry(), Mock(turn=turn))
        with patch.object(
            reviewer, "_fetch", new_callable=AsyncMock, return_value="No filings"
        ) as fetch:
            await reviewer.handle(governance.ReviewRequest(action="start", symbols=["CCOLA"]))
            result = await reviewer.handle(governance.ReviewRequest(action="collect"))

        self.assertEqual(fetch.await_count, 12)
        self.assertEqual(turn.await_count, 4)
        self.assertIsNone(turn.await_args.args[1])
        self.assertIn("Return the JSON array now", turn.await_args.args[0][-1]["content"])
        self.assertIn(
            "The governance review reached its source-call limit.", result.output.coverage_gaps
        )

    async def test_wrap_up_collects_a_finished_review_once(self):
        reviewer = _reviewer(_registry(), _turns(AssistantTurn(content="[]")))
        await reviewer.handle(governance.ReviewRequest(action="start", symbols=["CCOLA"]))
        await reviewer.task

        context = await reviewer.wrap_up_context()
        self.assertIn("Use the completed governance review", context)
        self.assertIn("insufficient_evidence", context)
        self.assertEqual(await reviewer.wrap_up_context(), "")
        self.assertEqual(reviewer.report_note(), "")

    async def test_filing_cursor_uses_the_provider_window(self):
        registry = ToolRegistry()
        news = ISTFIN_SPECS[0]
        first = dt.date(2025, 12, 2)
        narrowed = dt.date(2026, 11, 3)

        async def filings(req):
            self.assertEqual(req.start, narrowed if req.cursor else first)
            return Result(
                news.output(
                    items=[],
                    next_cursor=None if req.cursor else 123,
                    coverage={
                        "narrowed": req.cursor is None,
                        "queried_from": narrowed.isoformat(),
                        "queried_to": req.end.isoformat(),
                    },
                )
            )

        registry.register(replace(news, handler=filings))
        registry.register(ISTFIN_SPECS[1])
        reviewer = _reviewer(
            registry,
            _turns(
                _call(news.name),
                _call(news.display_name, cursor="123"),
                AssistantTurn(content="[]"),
            ),
        )
        await reviewer.handle(
            governance.ReviewRequest(action="start", symbols=["CCOLA"], as_of="2026-12-02")
        )
        result = await reviewer.handle(governance.ReviewRequest(action="collect"))
        self.assertEqual(
            result.output.coverage_gaps,
            ["IstFin narrowed coverage to 2026-11-03 through 2026-12-02."],
        )

    async def test_timeout_and_close_stop_in_flight_work(self):
        for timeout in (False, True):
            with self.subTest(timeout=timeout):
                started, release = asyncio.Event(), asyncio.Event()
                reviewer = _reviewer(
                    _registry(available=started, proceed=release),
                    _turns(_call(governance._NEWS)),
                )
                with patch.object(governance, "_TIMEOUT_S", 0.03 if timeout else 120):
                    await reviewer.handle(
                        governance.ReviewRequest(
                            action="start",
                            symbols=["CCOLA"],
                            as_of="2026-12-02",
                        )
                    )
                    try:
                        await asyncio.wait_for(started.wait(), 1)
                        if timeout:
                            result = await reviewer.handle(
                                governance.ReviewRequest(action="collect")
                            )
                            self.assertEqual(result.output.status, "partial")
                            self.assertIn(
                                "The governance review reached its time limit.",
                                result.output.coverage_gaps,
                            )
                        else:
                            await reviewer.close()
                            self.assertTrue(reviewer.task.cancelled())
                            self.assertEqual(len(reviewer.run.session_state.evidence), 0)
                    finally:
                        await reviewer.close()
