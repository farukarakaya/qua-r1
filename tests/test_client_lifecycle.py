# SPDX-License-Identifier: Apache-2.0

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from openai.types.chat import ChatCompletion, ChatCompletionChunk

from trading_r1.providers.anthropic import _build_client as build_anthropic
from trading_r1.providers.client import complete, stream
from trading_r1.providers.gemini import _build_client as build_gemini
from trading_r1.providers.profiles import ModelProfile

_PROFILE = ModelProfile(name="p", model="m")


def _completion() -> ChatCompletion:
    return ChatCompletion.model_validate(
        {
            "id": "fixture",
            "object": "chat.completion",
            "created": 0,
            "model": "m",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "ok"},
                    "finish_reason": "stop",
                }
            ],
        }
    )


def _chunk() -> ChatCompletionChunk:
    return ChatCompletionChunk.model_validate(
        {
            "id": "fixture",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "m",
            "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}],
        }
    )


class _Completions:
    def __init__(self, result) -> None:
        self._result = result
        self.create = AsyncMock(side_effect=self._create)

    async def _create(self, **kwargs):
        return self._result

    async def _stream(self):
        yield self._result


class _StreamCompletions:
    def __init__(self, chunk: ChatCompletionChunk) -> None:
        self._chunk = chunk
        self.create = AsyncMock(side_effect=self._create)

    async def _create(self, **kwargs):
        return self._stream()

    async def _stream(self):
        yield self._chunk


class _Client:
    def __init__(self, completions) -> None:
        self.chat = SimpleNamespace(completions=completions)
        self.close = AsyncMock()


class ClientLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_complete_closes_a_client_it_created(self):
        client = _Client(_Completions(_completion()))
        with patch("trading_r1.providers.client.client_for", return_value=client):
            completion = await complete(_PROFILE, [{"role": "user", "content": "hi"}], max_tokens=8)
        self.assertEqual(completion.choices[0].message.content, "ok")
        client.close.assert_awaited_once()

    async def test_complete_preserves_an_injected_client(self):
        client = _Client(_Completions(_completion()))
        await complete(
            _PROFILE,
            [{"role": "user", "content": "hi"}],
            max_tokens=8,
            client=client,
        )
        client.close.assert_not_awaited()

    async def test_complete_closes_after_a_failed_request(self):
        client = _Client(_Completions(_completion()))
        client.chat.completions.create = AsyncMock(side_effect=RuntimeError("boom"))
        with (
            patch("trading_r1.providers.client.client_for", return_value=client),
            self.assertRaises(RuntimeError),
        ):
            await complete(_PROFILE, [{"role": "user", "content": "hi"}], max_tokens=8)
        client.close.assert_awaited_once()

    async def test_stream_closes_a_client_it_created(self):
        client = _Client(_StreamCompletions(_chunk()))
        with patch("trading_r1.providers.client.client_for", return_value=client):
            completion = await stream(_PROFILE, [{"role": "user", "content": "hi"}], max_tokens=8)
        self.assertEqual(completion.choices[0].message.content, "ok")
        client.close.assert_awaited_once()

    async def test_stream_preserves_an_injected_client(self):
        client = _Client(_StreamCompletions(_chunk()))
        await stream(
            _PROFILE,
            [{"role": "user", "content": "hi"}],
            max_tokens=8,
            client=client,
        )
        client.close.assert_not_awaited()

    async def test_anthropic_client_disables_redirects(self):
        profile = ModelProfile(
            name="claude", model="m", provider="anthropic", api_key_literal="fixture-key"
        )
        async with build_anthropic(profile) as client:
            self.assertFalse(client._client.follow_redirects)

    async def test_gemini_client_disables_redirects(self):
        profile = ModelProfile(
            name="gemini", model="m", provider="gemini", api_key_literal="fixture-key"
        )
        client = build_gemini(profile)
        try:
            self.assertFalse(client._api_client._async_httpx_client.follow_redirects)
            self.assertFalse(client._api_client._httpx_client.follow_redirects)
        finally:
            client.close()
            await client.aio.aclose()
