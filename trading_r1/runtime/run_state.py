# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Typed state of one research run: how it ended, what it wrote, and where it stands."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from trading_r1.runtime.checkpoint import DecisionCheckpoint
from trading_r1.runtime.elicitation import AskQuestions
from trading_r1.runtime.skill_registry import SkillSessionState
from trading_r1.runtime.tool_registry import ToolSessionState

EventCallback = Callable[[str, dict[str, Any]], None]


class Termination(StrEnum):
    """How a run ended."""

    COMPLETED = "answer"
    BUDGET_REPORT = "budget_report"
    TIMEOUT = "timeout"
    MAX_ROUNDS = "max_rounds"
    CONTEXT_FULL = "context_full"
    TRUNCATED = "length"
    ERROR = "error"
    CANCELLED = "cancelled"

    @classmethod
    def of_finish(cls, finish_reason: str | None) -> Termination:
        """How a run ends when the model's last message carried this finish reason."""
        if finish_reason in ("stop", "tool_calls"):
            return cls.COMPLETED
        return cls.TRUNCATED if finish_reason == "length" else cls.ERROR

    @property
    def completed(self) -> bool:
        """Whether the turn finished, at its budget or before it."""
        return self in (Termination.COMPLETED, Termination.BUDGET_REPORT)

    @property
    def cut_off(self) -> bool:
        """Whether the turn was stopped by a limit, with whatever it had written."""
        return self in (Termination.TRUNCATED, Termination.TIMEOUT, Termination.MAX_ROUNDS)


_HARNESS_LABEL = "[Harness] "


def harness_note(text: str) -> dict[str, Any]:
    return {"role": "user", "content": _HARNESS_LABEL + text}


def is_harness_note(message: dict[str, Any]) -> bool:
    content = message.get("content")
    return (
        message.get("role") == "user"
        and isinstance(content, str)
        and content.startswith(_HARNESS_LABEL)
    )


def strip_system(messages: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Drop system messages before handing stored history back into a new turn."""
    return [m for m in (messages or []) if m.get("role") != "system"]


def last_text(messages: list[dict[str, Any]]) -> str:
    """Return the last assistant text message with no tool calls, or empty string."""
    for m in reversed(messages):
        content = m.get("content")
        spoke = m.get("role") == "assistant" and isinstance(content, str) and content.strip()
        if spoke and not m.get("tool_calls"):
            return content.strip()
    return ""


class RunPolicy(StrEnum):
    """Execution mode for a hosted run (interactive user turn vs background job)."""

    HOSTED = "hosted"
    UNATTENDED = "unattended"


@dataclass
class RunContext:
    """Per-run state bound into the tool registry."""

    session_state: ToolSessionState
    skill_state: SkillSessionState
    emit: EventCallback
    elicit_timeout_s: float = 0.0
    policy: RunPolicy = RunPolicy.HOSTED
    ask_questions: AskQuestions | None = None


@dataclass
class RunState:
    """Mutable state shared across a run's stages."""

    messages: list[dict[str, Any]]
    wrap_up_at: float
    evidence_from: int
    tool_log: list[dict[str, Any]] = field(default_factory=list)
    rounds: int = 0
    turn_from: int = 0
    termination: Termination = Termination.ERROR
    error: str = ""
    checkpoint: DecisionCheckpoint | None = None
    verification: str = "disabled"
    original_draft: str | None = None

    @property
    def verified(self) -> bool:
        return self.verification in ("unchanged", "revised")
