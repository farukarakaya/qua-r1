# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Token usage, metered per run.

Every model response passes through a provider (the Chat Completions seam in `client`, or the
Responses, Gemini or Anthropic provider), and each reports its token counts here. A run opens a
:func:`metered` scope; every call made inside it (the backbone, the page reader, recovery,
wrap-up, the grounding review) adds to that run's meter, keyed by profile: a reader on a profile
of its own (`vllm-reader`) is counted apart from its backbone, one that reads with the
backbone's profile (`tauric`) with it. A call cancelled mid-flight
(a run's timeout) reports nothing. Calls outside a scope
are not counted.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

Usage = dict[str, dict[str, int]]  # profile -> {"calls", "prompt", "completion"}

# the meters open in this context, outermost first: a call is counted in every one
_meter: ContextVar[tuple[Usage, ...]] = ContextVar("tr1_usage", default=())


class TokenBudgetExceeded(Exception):
    """The run cannot reserve another model request."""


@dataclass
class TokenBudget:
    limit: int
    charged: int = 0
    unknown: bool = False
    attempted: bool = False


_budget: ContextVar[TokenBudget | None] = ContextVar("tr1_token_budget", default=None)
_request_usage: ContextVar[list[int | None] | None] = ContextVar("tr1_request_usage", default=None)


@contextlib.contextmanager
def bounded(limit: int) -> Iterator[TokenBudget]:
    budget = TokenBudget(limit)
    token = _budget.set(budget)
    try:
        yield budget
    finally:
        _budget.reset(token)


def _strip_content_for_estimate(content: Any) -> tuple[Any, int]:
    if not isinstance(content, list):
        return content, 0
    extra_tokens = 0
    blocks: list[Any] = []
    for b in content:
        if isinstance(b, dict) and b.get("type") in ("image", "document") and "data_b64" in b:
            btype = b.get("type")
            data_len = len(str(b.get("data_b64") or ""))
            if btype == "image":
                extra_tokens += 1_000
            else:
                extra_tokens += min(max(data_len // 32, 1_000), 16_000)
            blocks.append({k: ("<b64>" if k == "data_b64" else v) for k, v in b.items()})
        else:
            blocks.append(b)
    return blocks, extra_tokens


def _native_reasoning_bytes(native: Any) -> int:
    """Bytes of chat reasoning items that will be replayed as ``reasoning_content``."""
    if not isinstance(native, dict):
        return 0
    total = 0
    for item in native.get("items") or ():
        if isinstance(item, dict) and item.get("type") == "reasoning":
            text = item.get("text")
            if isinstance(text, str):
                total += len(text.encode())
    return total


def _estimate_input_tokens(messages: list[dict[str, Any]], schema: Any) -> int:
    """Estimate input tokens conservatively without inflating base64, counting replayed native
    reasoning."""
    extra_tokens = 0
    native_bytes = 0
    cleaned: list[Any] = []
    for msg in messages:
        if not isinstance(msg, dict):
            cleaned.append(msg)
            continue
        stripped: dict[str, Any] = {}
        for k, v in msg.items():
            if k == "_native":
                native_bytes += _native_reasoning_bytes(v)
                continue
            if k == "content":
                norm_content, add = _strip_content_for_estimate(v)
                extra_tokens += add
                stripped[k] = norm_content
            else:
                stripped[k] = v
        cleaned.append(stripped)
    payload_bytes = len(json.dumps((cleaned, schema), ensure_ascii=False).encode())
    return (payload_bytes + native_bytes + 3) // 4 + 64 + extra_tokens


@contextlib.contextmanager
def reserve_request(messages: list[dict[str, Any]], schema: Any, max_tokens: int) -> Iterator[int]:
    """Reserve estimated input and bounded output before a billable request starts."""
    budget = _budget.get()
    if budget is None:
        yield max_tokens
        return

    input_bound = _estimate_input_tokens(messages, schema)
    allowed = min(max_tokens, budget.limit - budget.charged - input_bound)
    if allowed <= 0:
        raise TokenBudgetExceeded("Run does not have enough tokens for another model request.")
    reservation = input_bound + allowed
    budget.charged += reservation
    budget.attempted = True
    counts: list[int | None] = []
    token = _request_usage.set(counts)
    try:
        yield allowed
    finally:
        _request_usage.reset(token)
        reported = sum(count for count in counts if count is not None)
        if not counts or None in counts:
            budget.unknown = True
            reported = max(reservation, reported)
        budget.charged += reported - reservation


@contextlib.contextmanager
def metered() -> Iterator[Usage]:
    """Meter the calls made inside the scope; the yielded mapping fills as they return."""
    usage: Usage = {}
    token = _meter.set((*_meter.get(), usage))
    try:
        yield usage
    finally:
        _meter.reset(token)


# the counts of the calls made inside a :func:`captured` scope, one entry per call
_capture: ContextVar[list[dict[str, int]] | None] = ContextVar("tr1_usage_capture", default=None)


@contextlib.contextmanager
def captured() -> Iterator[list[dict[str, int]]]:
    """Collect the token counts of the calls made inside the scope (``prompt_tokens`` and
    ``completion_tokens`` of each call the endpoint reported)."""
    calls: list[dict[str, int]] = []
    token = _capture.set(calls)
    try:
        yield calls
    finally:
        _capture.reset(token)


def record(profile: str, prompt: int | None, completion: int | None) -> None:
    """Add one call's counts to the active meter (a count the endpoint did not report is 0;
    the call is still counted)."""
    if (calls := _capture.get()) is not None and (prompt is not None or completion is not None):
        calls.append({"prompt_tokens": prompt or 0, "completion_tokens": completion or 0})
    if (request_usage := _request_usage.get()) is not None:
        request_usage.append(
            prompt + completion if prompt is not None and completion is not None else None
        )
    for usage in _meter.get():
        row = usage.setdefault(profile, {"calls": 0, "prompt": 0, "completion": 0})
        row["calls"] += 1
        row["prompt"] += prompt or 0
        row["completion"] += completion or 0


def record_openai(profile: str, response: Any) -> None:
    """Counts from an OpenAI-style response or stream chunk (Chat Completions or Responses)."""
    usage = getattr(response, "usage", None)
    prompt = getattr(usage, "prompt_tokens", None)
    completion = getattr(usage, "completion_tokens", None)
    if prompt is None:
        prompt = getattr(usage, "input_tokens", None)
    if completion is None:
        completion = getattr(usage, "output_tokens", None)
    record(profile, prompt, completion)
