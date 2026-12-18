# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""The agent: a model profile, a tool registry, and the settings a run needs."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Callable
from typing import Any

from trading_r1.contract import events
from trading_r1.providers import ModelProfile, provider_for
from trading_r1.providers.base import tool_arguments
from trading_r1.providers.usage import Usage, metered
from trading_r1.runtime.checkpoint import DecisionCheckpoint
from trading_r1.runtime.elicitation import WaitForAnswers
from trading_r1.runtime.evidence import EvidenceStore
from trading_r1.runtime.loop import Run
from trading_r1.runtime.model_call import ModelCaller
from trading_r1.runtime.modes import MODES, ModeSpec
from trading_r1.runtime.prompts import build_system_prompt
from trading_r1.runtime.run_state import (
    EventCallback,
    RunContext,
    RunPolicy,
    RunState,
    Termination,
    last_text,
)
from trading_r1.runtime.skill_registry import SkillRegistry, SkillSessionState
from trading_r1.runtime.tool_registry import ToolRegistry, ToolSessionState
from trading_r1.state.runtime_config import RuntimeConfig, load_runtime_config

Bind = Callable[[ToolRegistry, RunContext], ToolRegistry]


def wrap_up_offset(limits: Any) -> float:
    """Seconds from the start of a run to its wrap-up."""
    return limits.run_timeout_s - min(limits.wrap_up_reserve_s, limits.run_timeout_s / 2)


def _listed(args: dict[str, Any], key: str) -> list[str]:
    value = args.get(key)
    return [n for n in value if isinstance(n, str)] if isinstance(value, list) else []


def loaded_earlier(
    history: list[dict[str, Any]] | None, skills: SkillRegistry | None = None
) -> list[str]:
    """Tools that earlier turns in ``history`` loaded or used."""
    names: list[str] = []
    for message in history or []:
        for call in message.get("tool_calls") or []:
            name, args = call["function"]["name"], tool_arguments(call["function"]["arguments"])
            if name == "load_tool":
                names += _listed(args, "tools")
            elif name == "load_skill" and skills is not None:
                for skill in _listed(args, "skills"):
                    if (found := skills.get(skill)) is not None:
                        names += found.requires_tools
            else:
                names.append(name)
    return names


class Agent:
    """A finance deep-research orchestrator over a model profile and tool registry."""

    def __init__(
        self,
        *,
        profile: ModelProfile,
        registry: ToolRegistry,
        config: RuntimeConfig | None = None,
        client: Any | None = None,
        bind: Bind | None = None,
        finalize: Callable[[str], tuple[str, dict[str, Any]]] | None = None,
        skill_registry: SkillRegistry | None = None,
        mode: ModeSpec | None = None,
        elicit_timeout_s: float = 0.0,
        wait_for_answers: WaitForAnswers | None = None,
        evidence: EvidenceStore | None = None,
        policy: RunPolicy = RunPolicy.HOSTED,
        checkpoint: DecisionCheckpoint | None = None,
    ) -> None:
        self.profile = profile
        self.registry = registry
        self.config = config or load_runtime_config()
        self.client = client
        self.provider = provider_for(profile, client)
        self.caller = ModelCaller(self.provider, profile, self.config)
        self._bind = bind
        self.skill_registry = skill_registry
        self._finalize = finalize
        self._mode = mode or MODES["auto"]
        self._elicit_timeout_s = elicit_timeout_s
        self._wait_for_answers = wait_for_answers
        self._policy = policy
        self._checkpoint = checkpoint
        self.evidence = evidence if evidence is not None else EvidenceStore()

    async def run(
        self,
        question: str,
        *,
        on_event: EventCallback | None = None,
        history: list[dict[str, Any]] | None = None,
        reference_data: str = "",
        verify_guidance: str = "",
        attachments: list[dict[str, Any]] | None = None,
        checkpoint: DecisionCheckpoint | None = None,
    ) -> dict[str, Any]:
        """Run the loop to completion and return the trajectory dict."""
        emit = on_event or (lambda _k, _d: None)
        session_state = ToolSessionState(evidence=self.evidence, run=uuid.uuid4().hex[:8])
        session_state.load(loaded_earlier(history, self.skill_registry), self.registry)
        limits = self.config.limits
        loop = asyncio.get_running_loop()
        # Keep the full report-writing window and reserve half as much time for review.
        reserve = (
            min(limits.wrap_up_reserve_s / 2, limits.run_timeout_s / 4)
            if self.config.verify.enabled
            else 0
        )
        start = loop.time()
        deadline = start + limits.run_timeout_s
        wrap_up_at = start + wrap_up_offset(limits) - reserve
        wait_for_answers = self._wait_for_answers

        async def ask_questions(questions: list[dict[str, Any]]) -> list[dict[str, Any]]:
            remaining = min(self._elicit_timeout_s, wrap_up_at - loop.time())
            if wait_for_answers is None or remaining <= 0:
                return []
            return await wait_for_answers(questions, remaining)

        context = RunContext(
            session_state,
            SkillSessionState(),
            emit,
            elicit_timeout_s=self._elicit_timeout_s,
            policy=self._policy,
            ask_questions=ask_questions if wait_for_answers is not None else None,
        )
        registry = self._bind(self.registry, context) if self._bind else self.registry
        system_prompt = build_system_prompt(
            registry,
            skill_registry=self.skill_registry,
            mode=self._mode,
            policy=self._policy,
        )
        att_list = list(attachments) if attachments else []
        prompt_text = f"{question}\n\n{reference_data}" if reference_data else question
        user_content: Any = (
            [{"type": "text", "text": prompt_text}, *att_list] if att_list else prompt_text
        )
        user_message = {
            "role": "user",
            "content": user_content,
        }
        state = RunState(
            messages=[{"role": "system", "content": system_prompt}, *(history or []), user_message],
            wrap_up_at=wrap_up_at,
            evidence_from=len(self.evidence),
            turn_from=1 + len(history or []),
            checkpoint=checkpoint if checkpoint is not None else self._checkpoint,
        )
        started = time.monotonic()

        with metered() as usage:
            run = Run(self, state, registry, session_state, emit)
            try:
                async with asyncio.timeout_at(deadline - reserve):
                    await run.drive()
            except TimeoutError:
                state.termination = Termination.TIMEOUT
            if self.config.verify.enabled:
                try:
                    async with asyncio.timeout_at(deadline):
                        await run.verify_answer(verify_guidance)
                except TimeoutError:
                    state.verification = "timeout"

        if (
            state.termination in (Termination.TIMEOUT, Termination.MAX_ROUNDS)
            and not state.error
            and not last_text(state.messages[state.turn_from :])
        ):
            budget = "time budget" if state.termination is Termination.TIMEOUT else "step budget"
            state.error = (
                f"Stopped before answering: the run hit its {budget}. Try narrowing the question "
                "or splitting it into smaller steps."
            )

        user_message["content"] = (
            [{"type": "text", "text": question}, *att_list] if att_list else question
        )
        return self._build_result(
            question, state, elapsed_s=round(time.monotonic() - started, 3), usage=usage, emit=emit
        )

    def _build_result(
        self,
        question: str,
        state: RunState,
        *,
        elapsed_s: float,
        usage: Usage,
        emit: EventCallback,
    ) -> dict[str, Any]:
        text = last_text(state.messages[state.turn_from :])
        citation_stats: dict[str, Any] = {}
        if self._finalize is not None and text:
            text, citation_stats = self._finalize(text)
        events.send(emit, events.Done(termination=state.termination.value))
        return {
            "question": question,
            "text": text,
            "termination": state.termination.value,
            "error": state.error,
            "rounds": state.rounds,
            "messages": state.messages,
            "tool_log": state.tool_log,
            "citation_stats": citation_stats,
            "verified": state.verified,
            "verification": state.verification,
            "original_draft": state.original_draft,
            "checkpoint": state.checkpoint,
            "elapsed_s": elapsed_s,
            "model": self.profile.model,
            "usage": usage,
            "evidence": self.evidence.to_list(since=state.evidence_from),
        }
