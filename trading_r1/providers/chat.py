# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""OpenAI-compatible Chat Completions provider."""

from __future__ import annotations

from typing import Any

from openai.types.chat import ChatCompletion

from trading_r1.providers.base import AssistantTurn, Provider, ToolCall, tag_native
from trading_r1.providers.client import complete
from trading_r1.providers.profiles import ModelProfile


def turn_from_completion(cc: ChatCompletion, profile: ModelProfile | None = None) -> AssistantTurn:
    """Normalize a ``ChatCompletion`` into an :class:`AssistantTurn`."""
    if not cc.choices:
        return AssistantTurn(finish_reason="error")
    choice = cc.choices[0]
    msg = choice.message
    calls: list[ToolCall] = [
        ToolCall(id=tc.id, name=tc.function.name, arguments=tc.function.arguments)
        for tc in (getattr(msg, "tool_calls", None) or [])
    ]
    reasoning = getattr(msg, "reasoning_content", None) or getattr(msg, "reasoning", None)
    reasoning = reasoning if isinstance(reasoning, str) else ""
    native = (
        tag_native(profile, [{"type": "reasoning", "text": reasoning}])
        if profile is not None and reasoning
        else None
    )
    return AssistantTurn(
        content=msg.content or "",
        reasoning=reasoning,
        tool_calls=calls,
        finish_reason=choice.finish_reason or "stop",
        native=native,
    )


class ChatCompletionsProvider(Provider):
    """OpenAI-compatible Chat Completions backbone."""

    overflow_signatures = (
        "maximum context length",
        "reduce the length",
        "longer than the maximum",
        "context length",
    )

    async def generate(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        max_tokens: int,
    ) -> AssistantTurn:
        cc = await complete(
            self.profile,
            messages,
            tools=tools,
            max_tokens=max_tokens,
            client=self.client,
        )
        return turn_from_completion(cc, self.profile)
