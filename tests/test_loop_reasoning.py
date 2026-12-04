# SPDX-License-Identifier: Apache-2.0

import time
import unittest
from types import SimpleNamespace

from trading_r1.providers.base import AssistantTurn, tag_native
from trading_r1.providers.profiles import ModelProfile
from trading_r1.runtime.loop import Run
from trading_r1.runtime.run_state import RunState, Termination
from trading_r1.state.runtime_config import RuntimeConfig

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
        grounding_review=False,
        stream_tokens=False,
        wrap_up_context=None,
    )
    session_state = SimpleNamespace(visible_schemas=lambda registry: [])
    return Run(agent, state, object(), session_state, lambda *args: None)


class LoopReasoningTests(unittest.IsolatedAsyncioTestCase):
    async def test_verify_keeps_native_reasoning_on_the_rewrite(self):
        state = _state()
        report = await _run(state, "Rewritten report.").verify("Draft")
        self.assertEqual(report, "Rewritten report.")
        self.assertEqual(state.messages[-1]["content"], "Rewritten report.")
        self.assertEqual(state.messages[-1]["_native"], _NATIVE)

    async def test_grounding_keeps_native_reasoning_on_the_rewrite(self):
        state = _state()
        report = await _run(state, "Grounded report.").review_grounding("Draft")
        self.assertEqual(report, "Grounded report.")
        self.assertEqual(state.messages[-1]["content"], "Grounded report.")
        self.assertEqual(state.messages[-1]["_native"], _NATIVE)

    async def test_wrap_up_keeps_native_reasoning_on_the_report(self):
        state = _state()

        async def context():
            return "The diligence review found a material issue."

        run = _run(state, "Budget report.")
        run.agent.wrap_up_context = context
        await run.wrap_up()
        self.assertEqual(state.termination, Termination.BUDGET_REPORT)
        self.assertEqual(state.messages[-1]["content"], "Budget report.")
        self.assertEqual(state.messages[-1]["_native"], _NATIVE)
        self.assertIn("The diligence review found a material issue.", state.messages[-2]["content"])
