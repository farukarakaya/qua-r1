# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Typed events emitted by a research run and forwarded by the hosted SaaS sink."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict


class Event(BaseModel):
    """One event on the run stream. ``kind`` is its name on the wire."""

    model_config = ConfigDict(extra="forbid")

    kind: ClassVar[str]


class ToolEvent(Event):
    """An event raised from inside a tool handler, tagged with the call it came from."""

    name: str | None = None
    call_id: str | None = None


class ToolCall(Event):
    kind = "tool_call"
    name: str
    call_id: str
    args: dict[str, Any]
    round: int


class ToolProgress(ToolEvent):
    kind = "tool_progress"
    detail: str


class ToolResult(Event):
    kind = "tool_result"
    name: str
    call_id: str
    ok: bool
    elapsed_s: float
    round: int


class Source(ToolEvent):
    kind = "source"
    index: int
    url: str
    title: str
    headline: str


class DataRecord(Event):
    kind = "record"
    call_id: str
    id: str
    tool: str
    subject: str | None
    view: str | None
    as_of: str | None
    source: str | None


PlanStatus = Literal["pending", "in_progress", "completed"]


class PlanItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    step: str
    status: PlanStatus


class Plan(ToolEvent):
    kind = "plan"
    items: list[PlanItem]


class Phase(Event):
    kind = "phase"
    label: str


class Compaction(Event):
    """Context compaction lifecycle event (``trim`` cuts old tool results to pointers)."""

    kind = "compaction"
    stage: Literal["start", "end", "failed"]
    how: Literal["trim", "summary"]
    tokens_before: int
    tokens_after: int | None = None


class RunError(Event):
    kind = "error"
    error: str


class Done(Event):
    kind = "done"
    termination: str | None = None


Emit = Callable[[str, dict[str, Any]], None]


def send(emit: Emit, event: Event) -> None:
    """Hand `event` to a sink as its wire name and JSON-ready data."""
    emit(event.kind, event.model_dump(mode="json"))
