# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

import asyncio
import json
import unittest
from types import SimpleNamespace

from pydantic import BaseModel

from trading_r1.assembly import build_run_registry
from trading_r1.contract.spec import Output, Result, ToolSpec
from trading_r1.contract.units import Count
from trading_r1.providers.base import AssistantTurn, ToolCall
from trading_r1.runtime.loop import Run
from trading_r1.runtime.run_state import RunState
from trading_r1.runtime.skill_registry import SkillSessionState
from trading_r1.runtime.tool_registry import ToolRegistry, ToolSessionState
from trading_r1.state.runtime_config import LimitsConfig, RuntimeConfig
from trading_r1.tools.compute.arithmetic import SPEC as CALC_SPEC


class Request(BaseModel):
    symbol: str


class Price(Output):
    value: Count


def price_spec(handler, *, tier="core"):
    return ToolSpec(
        name="data_market_fixture",
        display_name="data.market.fixture",
        description="Read the price for a synthetic market symbol.",
        tier=tier,
        request_schema=Request,
        handler=handler,
        output=Price,
        result_kind="data",
    )


def calls(*items):
    return AssistantTurn(
        finish_reason="tool_calls",
        tool_calls=[
            ToolCall(id=call_id, name=name, arguments=json.dumps(args))
            for call_id, name, args in items
        ],
    )


_CAPTURE_ID = "a" * 32


def watch_decision(evidence_id):
    return {
        "capture_id": _CAPTURE_ID,
        "decisions": [
            {
                "symbol": "XIST:THYAO",
                "track": "compounder",
                "verdict": "watch",
                "change": "Sales rose",
                "business_impact": "More revenue",
                "counterevidence": "Costs also rose",
                "next_milestone": "Next filing",
                "evidence": [{"evidence_id": evidence_id, "path": "value"}],
            }
        ],
    }


class ParallelToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_discovery_waits_for_an_earlier_data_call(self):
        async def price(_req):
            await asyncio.sleep(0)
            return Result(Price(value=73))

        session = ToolSessionState()
        session.evidence.add(
            tool="data_market_bist_screen",
            args={},
            payload={
                "capture_id": _CAPTURE_ID,
                "captured_at": "2024-06-12T10:00:00Z",
                "total_matched": 1,
                "rows": [{"symbol": "XIST:THYAO"}],
            },
            meta={},
        )
        state = RunState(messages=[], wrap_up_at=0, evidence_from=0)
        config = RuntimeConfig(limits=LimitsConfig(tool_concurrency=2))
        base = ToolRegistry()
        base.register(price_spec(price))
        registry = build_run_registry(base, None, session, SkillSessionState(), lambda *_: None)
        run = Run(
            SimpleNamespace(config=config),
            state,
            registry,
            session,
            lambda *_: None,
        )
        await run.tool_step(
            calls(
                ("price", "data_market_fixture", {"symbol": "XIST:THYAO"}),
                ("verdict", "core.record_discovery", watch_decision("e2")),
            )
        )

        self.assertEqual(session.evidence.get("e3").payload["verdicts"], {"XIST:THYAO": "watch"})

    async def test_same_turn_reference_keeps_evidence_in_call_order(self):
        async def price(req):
            if req.symbol == "A":
                await asyncio.sleep(0)
            return Result(Price(value=10 if req.symbol == "A" else 20))

        session = ToolSessionState()
        state = RunState(messages=[], wrap_up_at=0, evidence_from=0)
        config = RuntimeConfig(limits=LimitsConfig(tool_concurrency=2))
        registry = ToolRegistry()
        registry.register(price_spec(price))
        registry.register(CALC_SPEC)
        run = Run(
            SimpleNamespace(config=config),
            state,
            registry,
            session,
            lambda *_: None,
        )
        turn = calls(
            ("slow", "data_market_fixture", {"symbol": "A"}),
            ("fast", "data_market_fixture", {"symbol": "B"}),
        )
        turn.tool_calls.append(
            ToolCall(id="calc", name="calc", arguments=r'{"expression":"2 * prev\u003ae1.value"}')
        )
        await run.tool_step(turn)

        self.assertEqual(session.evidence.get("e1").args, {"symbol": "A"})
        self.assertEqual(session.evidence.get("e3").payload["result"], 20)

    async def test_parallel_batch_order_load_barrier_and_run_cap(self):
        session = ToolSessionState()
        config = RuntimeConfig(limits=LimitsConfig(tool_concurrency=2, max_tool_calls=5))
        state = RunState(
            messages=[], wrap_up_at=asyncio.get_running_loop().time() + 10, evidence_from=0
        )
        first_started = asyncio.Event()
        second_finished = asyncio.Event()
        active = peak = 0
        finished = []

        async def price(req):
            nonlocal active, peak
            self.assertIn("data_market_fixture", session.loaded_deferred)
            active += 1
            peak = max(active, peak)
            if req.symbol == "A":
                first_started.set()
                await second_finished.wait()
            if req.symbol == "B":
                await first_started.wait()
                await asyncio.sleep(0)
                second_finished.set()
            finished.append(req.symbol)
            active -= 1
            return Result(Price(value=21))

        base = ToolRegistry()
        base.register(price_spec(price, tier="deferred"))
        base.register(CALC_SPEC)
        registry = build_run_registry(base, None, session, SkillSessionState(), lambda *_: None)
        run = Run(
            SimpleNamespace(config=config),
            state,
            registry,
            session,
            lambda *_: None,
        )
        await run.tool_step(calls(("prior", "calc", {"expression": "1"})))
        turn = calls(
            ("load", "load_tool", {"tools": ["data_market_fixture"]}),
            *((s, "data_market_fixture", {"symbol": s}) for s in "ABCD"),
            ("excess", "load_tool", {"tools": ["calc"]}),
        )
        await asyncio.wait_for(run.tool_step(turn), timeout=3)
        self.assertEqual(peak, 2)
        self.assertCountEqual(finished, "ABC")
        self.assertLess(finished.index("B"), finished.index("A"))
        self.assertEqual(
            [m["tool_call_id"] for m in state.messages], ["prior", "load", *"ABCD", "excess"]
        )
        self.assertEqual([r["args"].get("symbol") for r in state.tool_log[2:5]], list("ABC"))
        self.assertTrue(all(r["ok"] for r in state.tool_log[:5]))
        self.assertEqual([r["error"] for r in state.tool_log[5:]], ["tool_limit_reached"] * 2)
        self.assertEqual(
            [m["content"] for m in state.messages[5:]],
            ["Error: per-run tool call limit reached."] * 2,
        )
