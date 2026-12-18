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

    async def test_verify_final_turn_retries_once_on_tool_call_and_passes_guidance(self):
        registry = ToolRegistry()
        registry.register(CALC_SPEC)
        cfg = RuntimeConfig(verify=VerifyConfig(enabled=True, max_rounds=1))
        calc_call = ToolCall(id="c1", name="calc", arguments='{"expression":"2+2"}')
        verify_call = ToolCall(id="c2", name="calc", arguments='{"expression":"2+2"}')
        blocked_call = ToolCall(id="c3", name="calc", arguments='{"expression":"2+2"}')
        stray_turn = AssistantTurn(tool_calls=[blocked_call], finish_reason="tool_calls")

        # Attempt 1: stray tool call on final no-tools verification turn recovers on retry.
        replies = iter(
            [
                AssistantTurn(tool_calls=[calc_call], finish_reason="tool_calls"),
                AssistantTurn(content="Four."),
                AssistantTurn(tool_calls=[verify_call], finish_reason="tool_calls"),
                stray_turn,
                AssistantTurn(content="VERIFIED_UNCHANGED"),
            ]
        )
        seen_calls: list[tuple[list[dict], object]] = []

        async def generate(messages, *, tools=None, max_tokens=0):
            seen_calls.append(([dict(m) for m in messages], tools))
            return next(replies)

        with patch(
            "trading_r1.runtime.agent.provider_for",
            return_value=SimpleNamespace(generate=generate),
        ):
            agent = Agent(profile=_PROFILE, registry=registry, config=cfg)
            result = await agent.run(
                "Calculate twice two.",
                verify_guidance="Verify only delta updates.",
            )
        self.assertTrue(result["verified"])
        self.assertEqual(result["verification"], "unchanged")
        self.assertEqual(len(seen_calls), 5)
        self.assertIn("Verify only delta updates.", seen_calls[2][0][-1]["content"])
        self.assertIsNone(seen_calls[3][1])
        self.assertIn("Tools are unavailable", seen_calls[3][0][-1]["content"])
        self.assertIsNone(seen_calls[4][1])
        self.assertIn("Do not call tools", seen_calls[4][0][-1]["content"])

        # Attempt 2: repeated tool calls on retry still fail cleanly as finish_tool_calls.
        generate_fail = AsyncMock(
            side_effect=[
                AssistantTurn(tool_calls=[calc_call], finish_reason="tool_calls"),
                AssistantTurn(content="Four."),
                AssistantTurn(tool_calls=[verify_call], finish_reason="tool_calls"),
                stray_turn,
                stray_turn,
            ]
        )
        with patch(
            "trading_r1.runtime.agent.provider_for",
            return_value=SimpleNamespace(generate=generate_fail),
        ):
            agent = Agent(profile=_PROFILE, registry=registry, config=cfg)
            failed = await agent.run("Calculate twice two.")
        self.assertFalse(failed["verified"])
        self.assertEqual(failed["verification"], "finish_tool_calls")
        self.assertEqual(generate_fail.await_count, 5)

    async def test_verify_escalates_max_tokens_on_length_truncation(self):
        registry = ToolRegistry()
        registry.register(CALC_SPEC)
        cfg = RuntimeConfig(verify=VerifyConfig(enabled=True, max_rounds=1))
        calc_call = ToolCall(id="c1", name="calc", arguments='{"expression":"2+2"}')
        replies = iter(
            [
                AssistantTurn(tool_calls=[calc_call], finish_reason="tool_calls"),
                AssistantTurn(content="Four."),
                AssistantTurn(content="Corrected partial", finish_reason="length"),
                AssistantTurn(content="Corrected full report."),
            ]
        )
        seen_max_tokens: list[int] = []

        async def generate(messages, *, tools=None, max_tokens=0):
            seen_max_tokens.append(max_tokens)
            return next(replies)

        with patch(
            "trading_r1.runtime.agent.provider_for",
            return_value=SimpleNamespace(generate=generate),
        ):
            agent = Agent(profile=_PROFILE, registry=registry, config=cfg)
            result = await agent.run("Calculate twice two.")
        self.assertTrue(result["verified"])
        self.assertEqual(result["verification"], "revised")
        self.assertEqual(result["text"], "Corrected full report.")
        self.assertEqual(seen_max_tokens[2:], [16384, 32768])
