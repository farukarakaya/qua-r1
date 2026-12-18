# SPDX-License-Identifier: Apache-2.0

import unittest
from types import SimpleNamespace

from openai.types.chat import ChatCompletion

from trading_r1.providers.chat import turn_from_completion
from trading_r1.providers.client import build_create_kwargs
from trading_r1.providers.profiles import ModelProfile
from trading_r1.providers.usage import (
    TokenBudgetExceeded,
    bounded,
    metered,
    record_openai,
    reserve_request,
)
from trading_r1.runtime.context_budget import estimate_tokens

_PROFILE = ModelProfile(name="deepseek", model="deepseek-v4.1-flash")
_OTHER = ModelProfile(name="other", model="other-model")
_OTHER_GATEWAY = ModelProfile(name="other-gateway", model="deepseek-v4.1-flash")


def _completion(message: dict, finish_reason: str = "tool_calls") -> ChatCompletion:
    return ChatCompletion.model_validate(
        {
            "id": "fixture",
            "object": "chat.completion",
            "created": 0,
            "model": "deepseek-v4.1-flash",
            "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
        }
    )


def _tool_call() -> dict:
    return {
        "id": "call_1",
        "type": "function",
        "function": {"name": "calc", "arguments": "{}"},
    }


class ChatReasoningTests(unittest.TestCase):
    def test_cached_prompt_is_reported_without_double_charging(self):
        chat = SimpleNamespace(
            prompt_tokens=100,
            completion_tokens=15,
            prompt_tokens_details=SimpleNamespace(cached_tokens=80),
        )
        responses = SimpleNamespace(
            input_tokens=50,
            output_tokens=10,
            input_tokens_details=SimpleNamespace(cached_tokens=20),
        )
        with metered() as usage, bounded(1000) as budget:
            for counts in (chat, responses):
                with reserve_request([], None, 100):
                    record_openai("test", SimpleNamespace(usage=counts))
        self.assertEqual(
            usage["test"],
            {
                "calls": 2,
                "prompt": 150,
                "completion": 25,
                "cached_prompt": 100,
            },
        )
        self.assertEqual(budget.charged, 175)

    def test_non_streaming_turn_keeps_reasoning_for_tool_calls(self):
        completion = _completion(
            {
                "role": "assistant",
                "content": None,
                "reasoning_content": "Use the calculator.",
                "tool_calls": [_tool_call()],
            }
        )
        turn = turn_from_completion(completion, _PROFILE)
        self.assertEqual(turn.reasoning, "Use the calculator.")
        message = turn.to_message()
        self.assertEqual(
            message["_native"]["items"],
            [{"type": "reasoning", "text": "Use the calculator."}],
        )
        kwargs = build_create_kwargs(_PROFILE, [message], max_tokens=8)
        self.assertEqual(kwargs["messages"][0]["reasoning_content"], "Use the calculator.")

    def test_reasoning_is_replayed_without_tool_calls_for_the_same_profile(self):
        completion = _completion(
            {
                "role": "assistant",
                "content": "The answer is four.",
                "reasoning_content": "Add the two numbers.",
            },
            finish_reason="stop",
        )
        turn = turn_from_completion(completion, _PROFILE)
        kwargs = build_create_kwargs(_PROFILE, [turn.to_message()], max_tokens=8)
        self.assertEqual(kwargs["messages"][0]["reasoning_content"], "Add the two numbers.")

    def test_reasoning_is_not_forwarded_to_a_different_chat_profile(self):
        completion = _completion(
            {
                "role": "assistant",
                "content": "The answer is four.",
                "reasoning_content": "Add the two numbers.",
            },
            finish_reason="stop",
        )
        turn = turn_from_completion(completion, _PROFILE)
        kwargs = build_create_kwargs(_OTHER, [turn.to_message()], max_tokens=8)
        self.assertNotIn("reasoning_content", kwargs["messages"][0])

    def test_reasoning_is_not_forwarded_to_a_same_model_gateway(self):
        completion = _completion(
            {
                "role": "assistant",
                "content": "The answer is four.",
                "reasoning_content": "Add the two numbers.",
            },
            finish_reason="stop",
        )
        turn = turn_from_completion(completion, _PROFILE)
        kwargs = build_create_kwargs(_OTHER_GATEWAY, [turn.to_message()], max_tokens=8)
        self.assertNotIn("reasoning_content", kwargs["messages"][0])

    def test_untagged_reasoning_is_stripped(self):
        message = {
            "role": "assistant",
            "content": "Answer",
            "reasoning_content": "From an older history.",
        }
        kwargs = build_create_kwargs(_PROFILE, [message], max_tokens=8)
        self.assertNotIn("reasoning_content", kwargs["messages"][0])

    def test_reasoning_counts_toward_the_context_budget(self):
        completion = _completion(
            {
                "role": "assistant",
                "content": None,
                "reasoning_content": "x" * 400,
                "tool_calls": [_tool_call()],
            }
        )
        message = turn_from_completion(completion, _PROFILE).to_message()
        without = {key: value for key, value in message.items() if key != "_native"}
        self.assertGreaterEqual(estimate_tokens([message]) - estimate_tokens([without]), 100)

    def test_reservation_counts_replayed_reasoning(self):
        completion = _completion(
            {
                "role": "assistant",
                "content": "Answer",
                "reasoning_content": "x" * 20_000,
            },
            finish_reason="stop",
        )
        message = turn_from_completion(completion, _PROFILE).to_message()
        with (
            self.assertRaises(TokenBudgetExceeded),
            bounded(200),
            reserve_request([message], None, max_tokens=64),
        ):
            pass
