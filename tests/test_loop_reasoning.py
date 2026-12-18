# SPDX-License-Identifier: Apache-2.0

import asyncio
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from trading_r1.providers.base import AssistantTurn, ToolCall, tag_native
from trading_r1.providers.profiles import ModelProfile
from trading_r1.runtime.agent import Agent
from trading_r1.runtime.loop import Run
from trading_r1.runtime.run_state import RunState, Termination
from trading_r1.runtime.tool_registry import ToolRegistry
from trading_r1.state.runtime_config import LimitsConfig, RuntimeConfig, VerifyConfig
from trading_r1.tools.compute.arithmetic import SPEC as CALC_SPEC

_PROFILE = ModelProfile(name="deepseek", model="deepseek-v4.1-flash")
_NATIVE = tag_native(_PROFILE, [{"type": "reasoning", "text": "why"}])


class _Caller:
    def __init__(self, turn: AssistantTurn) -> None:
        self._turn = turn

    async def turn(self, *args, **kwargs) -> AssistantTurn:
        return self._turn


def _state() -> RunState:
    return RunState(
        messages=[
            {"role": "user", "content": "question"},
            {"role": "assistant", "content": "draft"},
        ],
        wrap_up_at=time.monotonic() + 60,
        evidence_from=0,
    )


def _run(state: RunState, content: str) -> Run:
    agent = SimpleNamespace(
        config=RuntimeConfig(),
        caller=_Caller(AssistantTurn(content=content, reasoning="why", native=_NATIVE)),
    )
    session_state = SimpleNamespace(visible_schemas=lambda registry: [])
    return Run(agent, state, object(), session_state, lambda *args: None)


class LoopReasoningTests(unittest.IsolatedAsyncioTestCase):
    async def test_budget_report_uses_reserved_review_and_preserves_the_draft(self):
        registry = ToolRegistry()
        registry.register(CALC_SPEC)
        cfg = RuntimeConfig(
            limits=LimitsConfig(run_timeout_s=100, wrap_up_reserve_s=20, max_tool_calls=1),
            verify=VerifyConfig(enabled=True),
        )
        agent = Agent(profile=_PROFILE, registry=registry, config=cfg)
        research = AssistantTurn(
            tool_calls=[ToolCall(id="math", name="calc", arguments='{"expression":"2+2"}')]
        )
        report = AssistantTurn(content="Four.")
        for reply, expected, verified in (
            (AssistantTurn(content="Four."), "unchanged", True),
            (AssistantTurn(content="VERIFIED_UNCHANGED"), "unchanged", True),
            (AssistantTurn(content="INSUFFICIENT_EVIDENCE"), "insufficient_evidence", False),
            (AssistantTurn(content="Partial", finish_reason="length"), "finish_length", False),
        ):
            with (
                self.subTest(expected=expected),
                patch.object(
                    agent.caller, "turn", new=AsyncMock(side_effect=[research, report, reply])
                ) as turn,
            ):
                start = asyncio.get_running_loop().time()
                result = await agent.run("Calculate twice two.")
                self.assertAlmostEqual(
                    turn.await_args_list[0].kwargs["deadline"] - start, 70, delta=1
                )
                self.assertEqual(result["termination"], "budget_report")
                self.assertEqual(result["verification"], expected)
                self.assertEqual(result["verified"], verified)
                self.assertEqual(result["text"], "Four.")
                self.assertIsNone(turn.await_args.args[1])

    async def test_completed_answer_distinguishes_corrections_and_missing_evidence(self):
        state = _state()
        state.termination = Termination.COMPLETED
        run = _run(state, "Corrected.")
        await run.verify_answer()
        self.assertEqual(state.verification, "no_evidence")
        self.assertFalse(state.verified)
        state.tool_log.append({"evidence": "e1"})
        await run.verify_answer()
        self.assertEqual(state.verification, "revised")
        self.assertEqual(state.original_draft, "draft")
        self.assertTrue(state.verified)
        self.assertEqual(state.messages[-1]["content"], "Corrected.")

    async def test_verify_keeps_native_reasoning_on_the_rewrite(self):
        state = _state()
        report = await _run(state, "Rewritten report.").verify("Draft")
        self.assertEqual(report, "Rewritten report.")
        self.assertEqual(state.messages[-1]["content"], "Rewritten report.")
        self.assertEqual(state.messages[-1]["_native"], _NATIVE)

    async def test_wrap_up_keeps_native_reasoning_on_the_report(self):
        state = _state()
        await _run(state, "Budget report.").wrap_up()
        self.assertEqual(state.termination, Termination.BUDGET_REPORT)
        self.assertEqual(state.messages[-1]["content"], "Budget report.")
        self.assertEqual(state.messages[-1]["_native"], _NATIVE)
