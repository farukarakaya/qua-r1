# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""The backbone client seam: build a client and issue chat completions.

One place constructs the OpenAI-compatible ``AsyncOpenAI`` client and assembles
the create-kwargs (model-agnostic base + profile ``extra_body`` + quirk adapter).
Both a non-streaming :func:`complete` and a streaming :func:`stream` are provided;
the streaming path returns an assembled ``ChatCompletion`` of the *same shape* as
the non-streaming one, so every downstream consumer is identical either way.

The ``client`` argument is injectable so the seam is unit-testable without a
network (pass a fake exposing ``chat.completions.create`` / ``.stream``).
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

import httpx
from openai import AsyncOpenAI
from openai.types.chat import ChatCompletion, ChatCompletionMessage
from openai.types.chat.chat_completion import Choice
from openai.types.chat.chat_completion_message_tool_call import (
    ChatCompletionMessageToolCall,
    Function,
)

from trading_r1 import USER_AGENT
from trading_r1.providers.adapters import apply_adapter
from trading_r1.providers.base import DeltaCallback, native_items
from trading_r1.providers.profiles import ModelProfile
from trading_r1.providers.usage import record_openai

_CONVERSATION: ContextVar[str | None] = ContextVar("tr1_conversation", default=None)
_PROCESS_ID = uuid.uuid4().hex


def current_conversation_id() -> str:
    """The conversation ID for this request, or a process-wide ID outside a research run."""
    return _CONVERSATION.get() or _PROCESS_ID


@contextmanager
def conversation_scope(conversation_id: str | None = None) -> Iterator[None]:
    """Bind the conversation ID that a profile's ``session_header`` carries. A nested scope
    keeps the existing ID unless it names another."""
    current = _CONVERSATION.get()
    token = _CONVERSATION.set(conversation_id or current or uuid.uuid4().hex)
    try:
        yield
    finally:
        _CONVERSATION.reset(token)


def set_header(headers: dict[str, str], name: str, value: str) -> None:
    """Set a header, replacing any existing spelling that differs only by case."""
    for existing in [key for key in headers if key.lower() == name.lower()]:
        del headers[existing]
    headers[name] = value


def profile_headers(profile: ModelProfile) -> dict[str, str]:
    """The profile's static headers plus its conversation header, when it names one."""
    headers = dict(profile.headers)
    if profile.session_header:
        set_header(headers, profile.session_header, current_conversation_id())
    return headers


def request_headers(profile: ModelProfile) -> dict[str, str]:
    """Headers for an OpenAI-compatible request: the profile's own plus qua's user agent."""
    headers = profile_headers(profile)
    set_header(headers, "User-Agent", USER_AGENT)
    return headers


def base_url_for(profile: ModelProfile) -> str:
    """The OpenAI-compatible base URL, resolved without constructing an HTTP client."""
    return profile.base_url or os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1"


def _native_reasoning(profile: ModelProfile, message: dict[str, Any]) -> str:
    """The reasoning this profile wrote, from the message's tagged native items."""
    parts = [
        item["text"]
        for item in native_items(profile, message) or ()
        if isinstance(item, dict)
        and item.get("type") == "reasoning"
        and isinstance(item.get("text"), str)
    ]
    return "".join(parts)


def tool_call_extra(tc: Any) -> Any:
    """The provider's ``extra_content`` on a tool call, whether the SDK surfaced it as a
    real attribute or parked it in ``model_extra``. Gemini rides a ``thought_signature``
    here that must round-trip or multi-turn tool calling 400s; absent for other providers."""
    return getattr(tc, "extra_content", None) or (getattr(tc, "model_extra", None) or {}).get(
        "extra_content"
    )


def client_for(profile: ModelProfile) -> AsyncOpenAI:
    """Construct the async OpenAI-compatible client for a profile. A keyless
    vLLM endpoint gets the conventional ``"EMPTY"`` placeholder. The SDK's own retries are
    off: the runtime's one recovery policy (`runtime.model_call`) retries. Redirects are
    off too: a cross-origin redirect would forward the profile's headers and session ID."""
    return AsyncOpenAI(
        api_key=profile.resolve_api_key() or "EMPTY",
        base_url=profile.base_url,
        timeout=profile.timeout_s,
        max_retries=0,
        default_headers=request_headers(profile),
        http_client=httpx.AsyncClient(
            timeout=profile.timeout_s,
            follow_redirects=False,
        ),
    )


def _normalize_chat_content(content: Any) -> Any:
    if not isinstance(content, list):
        return content
    blocks: list[dict[str, Any]] = []
    for b in content:
        if not isinstance(b, dict):
            continue
        btype = b.get("type")
        if btype == "text":
            blocks.append({"type": "text", "text": b.get("text") or ""})
        elif btype == "image" and b.get("data_b64"):
            blocks.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{b['media_type']};base64,{b['data_b64']}"},
                }
            )
        elif btype == "document" and b.get("data_b64"):
            blocks.append(
                {
                    "type": "file",
                    "file": {
                        "filename": b.get("filename") or "document.pdf",
                        "file_data": f"data:{b['media_type']};base64,{b['data_b64']}",
                    },
                }
            )
        else:
            blocks.append(b)
    return blocks


def build_create_kwargs(
    profile: ModelProfile,
    messages: list[dict[str, Any]],
    *,
    tools: list[dict[str, Any]] | None = None,
    max_tokens: int,
    response_schema: dict[str, Any] | None = None,
    stream: bool = False,
) -> dict[str, Any]:
    """Assemble the chat-completion kwargs for a profile.

    Vanilla OpenAI params first (so any compatible endpoint works), then the
    profile's ``extra_body``, then the quirk adapter. ``tools`` are omitted
    entirely when empty (endpoints treat that as "no tool calling").

    ``response_schema`` (a JSON Schema) constrains the reply to that shape via
    ``response_format``, schema-enforced structured output.
    A single wire field the OpenAI-compatible endpoints (OpenAI, vLLM, Gemini's compat
    layer) share, so it needs no per-provider branch."""
    g = profile.generation
    # Strip "_"-prefixed history keys (opaque provider state, e.g. another provider's
    # "_native" threading items): they're not valid wire fields for Chat Completions.
    prepared: list[dict[str, Any]] = []
    for m in messages:
        if not isinstance(m, dict):
            continue
        out = {
            k: (_normalize_chat_content(v) if k == "content" and m.get("role") == "user" else v)
            for k, v in m.items()
            if not k.startswith("_") and k != "reasoning_content"
        }
        if m.get("role") == "assistant":
            reasoning = _native_reasoning(profile, m)
            if reasoning:
                out["reasoning_content"] = reasoning
        prepared.append(out)
    messages = prepared
    kwargs: dict[str, Any] = {
        "model": profile.model,
        "messages": messages,
        "temperature": g.temperature,
        "top_p": g.top_p,
        "max_tokens": max_tokens,
        "presence_penalty": g.presence_penalty,
    }
    if tools:
        kwargs["tools"] = tools
        kwargs["tool_choice"] = "auto"
    if response_schema is not None:
        kwargs["response_format"] = {
            "type": "json_schema",
            "json_schema": {"name": "output", "schema": response_schema, "strict": True},
        }
    if stream:
        # the final chunk then carries the token counts (an adapter may drop this for an
        # endpoint that rejects it)
        kwargs["stream"] = True
        kwargs["stream_options"] = {"include_usage": True}
    extra_body = dict(profile.extra_body) if profile.extra_body else {}
    if profile.reasoning_effort is not None:
        extra_body["reasoning_effort"] = profile.reasoning_effort
    if extra_body:
        kwargs["extra_body"] = extra_body
    return apply_adapter(profile.adapter, kwargs)


async def complete(
    profile: ModelProfile,
    messages: list[dict[str, Any]],
    *,
    max_tokens: int,
    tools: list[dict[str, Any]] | None = None,
    response_schema: dict[str, Any] | None = None,
    client: AsyncOpenAI | None = None,
) -> ChatCompletion:
    """Issue one non-streaming chat completion and return it."""
    kwargs = build_create_kwargs(
        profile,
        messages,
        tools=tools,
        max_tokens=max_tokens,
        response_schema=response_schema,
    )
    owned = client is None
    cl = client or client_for(profile)
    try:
        cc = await cl.chat.completions.create(**kwargs)
    finally:
        if owned:
            await cl.close()
    record_openai(profile.name, cc)
    return cc


async def stream(
    profile: ModelProfile,
    messages: list[dict[str, Any]],
    *,
    max_tokens: int,
    tools: list[dict[str, Any]] | None = None,
    on_delta: DeltaCallback | None = None,
    client: AsyncOpenAI | None = None,
) -> ChatCompletion:
    """Stream one completion, surfacing reasoning/content deltas via ``on_delta``,
    and return the assembled ``ChatCompletion`` (same shape as :func:`complete`).

    Uses the raw ``create(stream=True)`` iterator: the SDK's beta ``.stream()``
    auto-parse helper rejects non-``strict`` function tools, and these tools aren't
    strict. Accumulates content / reasoning
    / tool-call deltas ourselves and rebuild a ``ChatCompletion`` so every
    downstream consumer (and the recovery layer's ``length`` check) is identical
    to the non-streaming path."""
    kwargs = build_create_kwargs(profile, messages, tools=tools, max_tokens=max_tokens, stream=True)
    owned = client is None
    cl = client or client_for(profile)

    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_calls: dict[int, dict[str, Any]] = {}
    finish_reason: str | None = None
    resp_id = "stream"
    model_name = profile.model
    created = 0
    last_usage = None  # the stream's final chunk, with no choices, carries the counts

    try:
        async for chunk in await cl.chat.completions.create(**kwargs):
            resp_id = chunk.id or resp_id
            model_name = chunk.model or model_name
            created = chunk.created or created
            if getattr(chunk, "usage", None):
                last_usage = chunk
            if not chunk.choices:
                continue
            choice = chunk.choices[0]
            if choice.finish_reason:
                finish_reason = choice.finish_reason
            delta = choice.delta
            reasoning = getattr(delta, "reasoning", None) or getattr(
                delta, "reasoning_content", None
            )
            if isinstance(reasoning, str) and reasoning:
                reasoning_parts.append(reasoning)
                if on_delta is not None:
                    on_delta("reasoning", reasoning)
            if delta.content:
                content_parts.append(delta.content)
                if on_delta is not None:
                    on_delta("content", delta.content)
            for tc in delta.tool_calls or []:
                acc = tool_calls.setdefault(
                    tc.index, {"id": "", "name": "", "arguments": "", "extra_content": None}
                )
                if tc.id:
                    acc["id"] = tc.id
                if tc.function and tc.function.name:
                    acc["name"] = tc.function.name
                if tc.function and tc.function.arguments:
                    acc["arguments"] += tc.function.arguments
                # Capture the tool-call extra_content (Gemini thought_signature) off the first
                # delta that carries it, to echo back next turn; see tool_call_extra.
                if extra := tool_call_extra(tc):
                    acc["extra_content"] = extra
    finally:
        if owned:
            await cl.close()

    record_openai(profile.name, last_usage)
    return _assemble_completion(
        resp_id=resp_id,
        model=model_name,
        created=created,
        content="".join(content_parts),
        reasoning="".join(reasoning_parts),
        tool_calls=tool_calls,
        finish_reason=finish_reason,
    )


def _assemble_completion(
    *,
    resp_id: str,
    model: str,
    created: int,
    content: str,
    reasoning: str,
    tool_calls: dict[int, dict[str, Any]],
    finish_reason: str | None,
) -> ChatCompletion:
    """Rebuild a ``ChatCompletion`` from accumulated streaming deltas: the same
    shape ``complete()`` returns, so the loop, recovery, and logging are agnostic
    to whether the call streamed."""
    calls = [
        ChatCompletionMessageToolCall(
            id=acc["id"] or f"call_{idx}",
            type="function",
            function=Function(name=acc["name"], arguments=acc["arguments"]),
            # preserve the provider's tool-call extra_content (Gemini thought_signature);
            # the SDK model allows extras, so it lands in model_extra for echo-back.
            **({"extra_content": acc["extra_content"]} if acc.get("extra_content") else {}),
        )
        for idx, acc in sorted(tool_calls.items())
    ]
    message = ChatCompletionMessage(
        role="assistant",
        content=content or None,
        tool_calls=calls or None,
        **({"reasoning_content": reasoning} if reasoning else {}),
    )
    choice = Choice(
        index=0,
        message=message,
        # default to "stop" only if the stream ended without a reason
        finish_reason=finish_reason or "stop",  # type: ignore[arg-type]
    )
    return ChatCompletion(
        id=resp_id,
        choices=[choice],
        created=created,
        model=model,
        object="chat.completion",
    )
