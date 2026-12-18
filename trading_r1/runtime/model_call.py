# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Every model call under one recovery policy (backoff, regenerate, compact, escalate)."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from trading_r1.providers import ModelProfile, provider_for, usage
from trading_r1.providers.base import AssistantTurn, Completion, Provider
from trading_r1.runtime import recovery
from trading_r1.runtime.context_budget import estimate_tokens, over_budget, window_of
from trading_r1.runtime.redact import failure_text
from trading_r1.runtime.retry import backoff_delay, retry_after_s
from trading_r1.runtime.run_state import harness_note
from trading_r1.state.runtime_config import RuntimeConfig

_LOG = logging.getLogger(__name__)
_RAW_TOOL_CALL = re.compile(r"<tool_calls?(?::[\w-]+)?\s*>", re.IGNORECASE)

CONTEXT_FULL = (
    "The model's context window is full, so the run stopped before answering. "
    "Start a new session or narrow the question."
)


class ContextFull(Exception):
    """Signal that the prompt exceeded the model context window."""


class WrapUpDue(Exception):
    """Signal that wrap-up time has arrived and the model should write the report."""


class Purpose(StrEnum):
    """What a turn is for, which determines recovery and timeout behavior."""

    RESEARCH = "research"
    FINAL = "final"
    OPTIONAL = "optional"


@dataclass(frozen=True)
class Step:
    """Action to take after a failed model attempt."""

    action: str  # "retry", "compact", or "stop"
    delay_s: float = 0.0


class Budget:
    """One call's retries spent against configured runtime limits."""

    def __init__(self, config: RuntimeConfig, provider: Provider) -> None:
        self.cfg = config
        self.provider = provider
        self.transient = self.regenerated = self.escalations = 0

    def after_error(self, err: BaseException) -> Step:
        cfg = self.cfg
        match recovery.classify_model_error(err, self.provider):
            case recovery.BACKOFF if self.transient < cfg.limits.max_transient_retries:
                delay = backoff_delay(
                    self.transient,
                    base_delay_s=cfg.backoff.base_delay_s,
                    max_delay_s=cfg.backoff.max_delay_s,
                    jitter=cfg.backoff.jitter,
                )
                self.transient += 1
                return Step("retry", max(delay, retry_after_s(err) or 0.0))
            case recovery.REGENERATE if self.regenerated < cfg.limits.max_regenerate_retries:
                self.regenerated += 1
                return Step("retry")
            case recovery.COMPACT:
                return Step("compact")
        return Step("stop")

    def after_blank(self) -> bool:
        if self.regenerated >= self.cfg.limits.max_regenerate_retries:
            return False
        self.regenerated += 1
        return True

    def escalate(self, max_tokens: int, ceiling: int) -> int | None:
        nxt = recovery.escalate_max_tokens(
            max_tokens, ceiling, self.cfg.generation.max_tokens_escalation_factor
        )
        if nxt is None or self.escalations >= self.cfg.limits.max_truncation_escalations:
            return None
        self.escalations += 1
        return nxt


@dataclass(frozen=True)
class Trimmed:
    """A compaction made to fit the prompt by cutting old tool results to pointers."""

    tokens_before: int
    tokens_after: int


class ModelCaller:
    """Calls a backbone under the shared recovery policy."""

    def __init__(self, provider: Provider, profile: ModelProfile, config: RuntimeConfig) -> None:
        self.provider = provider
        self.profile = profile
        self.cfg = config
        self.last_failure = ""

    @property
    def window(self) -> int:
        return window_of(self.profile, self.cfg.recovery)

    def max_tokens(self, budget: int | None = None) -> int:
        return output_budget(self.profile, self.cfg, budget)

    async def _attempt(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict] | None,
        max_tokens: int,
        cap: float | None,
    ) -> AssistantTurn:
        with usage.reserve_request(messages, tools, max_tokens) as allowed:
            return await asyncio.wait_for(
                self.provider.generate(messages, tools=tools or None, max_tokens=allowed),
                cap,
            )

    async def turn(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict] | None,
        *,
        purpose: Purpose = Purpose.RESEARCH,
        deadline: float | None = None,
        keep_recent: int | None = None,
        on_trim: Callable[[Trimmed], None] | None = None,
        escalate_length: bool | None = None,
    ) -> AssistantTurn | None:
        """Execute one backbone turn with retry, compaction, escalation, and blank-turn recovery."""
        loop = asyncio.get_running_loop()
        cfg = self.cfg
        self.last_failure = ""
        research = purpose is Purpose.RESEARCH
        keep = (
            cfg.recovery.compaction_keep_recent_tool_results if keep_recent is None else keep_recent
        )
        max_tokens = self.max_tokens()
        work = messages
        budget = Budget(cfg, self.provider)

        def compacted() -> list[dict[str, Any]] | None:
            if not cfg.recovery.auto_compact:
                raise ContextFull
            cut = recovery.compact_messages(work, keep_recent=keep)
            if cut is None:
                return None
            if on_trim is not None:
                on_trim(Trimmed(estimate_tokens(work), estimate_tokens(cut[0])))
            return cut[0]

        while True:
            fraction = cfg.recovery.compaction_threshold if cfg.recovery.auto_compact else 1.0
            if over_budget(
                work, window=self.window, max_tokens=max_tokens, fraction=fraction, tools=tools
            ) and (research or cfg.recovery.auto_compact):
                work = compacted() or work

            cap: float | None = float(cfg.limits.per_call_timeout_s) if research else None
            bounded = False
            if research and deadline is not None:
                left = deadline - loop.time()
                if left <= 0:
                    raise WrapUpDue
                bounded = left <= cap
                cap = min(cap, left)
            try:
                response = await self._attempt(work, tools, max_tokens, cap)
            except Exception as err:  # noqa: BLE001
                if purpose is Purpose.OPTIONAL:
                    self.last_failure = f"error_{type(err).__name__}"
                    status = getattr(err, "status_code", None)
                    if isinstance(status, int):
                        self.last_failure += f"_http_{status}"
                    code = str(getattr(err, "code", ""))
                    if re.fullmatch(r"[0-9]{1,6}", code):
                        self.last_failure += f"_code_{code}"
                    return None
                if isinstance(err, usage.TokenBudgetExceeded):
                    raise
                if isinstance(err, TimeoutError):
                    if bounded:
                        raise WrapUpDue from None
                    _LOG.warning("model call to %s timed out; retrying", self.profile.name)
                step = budget.after_error(err)
                if step.action == "stop":
                    self.last_failure = failure_text(err)
                    return None
                if step.action == "compact":
                    try:
                        cut = compacted()
                    except ContextFull as full:
                        raise full from err
                    if cut is None:
                        self.last_failure = "the conversation no longer fits the model"
                        return None
                    work = cut
                    continue
                delay = step.delay_s
                if research and deadline is not None:
                    delay = min(delay, max(deadline - loop.time(), 0))
                await asyncio.sleep(delay)
                continue

            allow_escalate = (
                purpose is not Purpose.OPTIONAL if escalate_length is None else escalate_length
            )
            if response.finish_reason == "length" and allow_escalate:
                nxt = budget.escalate(
                    max_tokens, self.max_tokens(cfg.generation.max_tokens_ceiling)
                )
                if nxt is not None:
                    max_tokens = nxt
                    continue
            has_tool_markup = _RAW_TOOL_CALL.match((response.content or "").lstrip()) is not None
            invalid_tool_reply = bool(response.tool_calls and not tools) or (
                not response.tool_calls and has_tool_markup
            )
            if invalid_tool_reply or not response.is_actionable:
                if purpose is Purpose.OPTIONAL:
                    if (
                        invalid_tool_reply
                        and not tools
                        and budget.regenerated == 0
                        and budget.after_blank()
                    ):
                        reminder = harness_note(
                            "Tools are unavailable in this step. Do not call tools; reply "
                            "directly in plain text as instructed above."
                        )
                        if work[-1:] != [reminder]:
                            work = [*work, reminder]
                        continue
                    self.last_failure = (
                        "unexpected_tool_call" if invalid_tool_reply else "empty_reply"
                    )
                    if response.finish_reason != "stop":
                        self.last_failure = f"finish_{response.finish_reason}"
                    return None
                if budget.after_blank():
                    if invalid_tool_reply and not tools:
                        reminder = harness_note(
                            "Write the report in Markdown using existing evidence and citations. "
                            "Tools are unavailable in this step."
                        )
                        if work[-1:] != [reminder]:
                            work = [*work, reminder]
                    continue
                self.last_failure = (
                    "The model returned a tool command instead of an answer."
                    if invalid_tool_reply
                    else "the model returned an empty reply"
                )
                return None
            return response


def output_budget(profile: ModelProfile, config: RuntimeConfig, tokens: int | None = None) -> int:
    """Output token budget clamped to the profile's declared output limit."""
    return profile.capped(tokens if tokens is not None else config.generation.max_tokens)


async def completion(
    config: RuntimeConfig,
    profile: ModelProfile,
    messages: list[dict[str, Any]],
    *,
    client: Any | None = None,
    max_tokens: int | None = None,
    response_schema: dict[str, Any] | None = None,
) -> Completion:
    """Execute one structured completion (used by the page reader) under the recovery policy."""
    provider = provider_for(profile, client)
    budget = Budget(config, provider)
    max_tokens = output_budget(profile, config, max_tokens)
    while True:
        try:
            with usage.reserve_request(messages, response_schema, max_tokens) as allowed:
                return await provider.complete(
                    messages, max_tokens=allowed, response_schema=response_schema
                )
        except Exception as err:  # noqa: BLE001
            step = budget.after_error(err)
            if step.action != "retry":
                raise
            await asyncio.sleep(step.delay_s)
