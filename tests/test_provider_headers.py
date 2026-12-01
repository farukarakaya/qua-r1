# SPDX-License-Identifier: Apache-2.0

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from pydantic import ValidationError

from trading_r1.providers import ModelProfile, provider_for
from trading_r1.providers.client import (
    client_for,
    conversation_scope,
    current_conversation_id,
    request_headers,
)
from trading_r1.providers.profiles import ProfileSelectionError, load_profiles
from trading_r1.research import run_logged, run_research
from trading_r1.runtime.session.store import SessionStore


def _chat_response(model: str) -> dict:
    return {
        "id": "fixture",
        "object": "chat.completion",
        "created": 0,
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "ok"},
                "finish_reason": "stop",
            }
        ],
    }


class ProfileHeaderTests(unittest.TestCase):
    def test_header_values_are_validated_without_echoing_them(self):
        with self.assertRaises(ValidationError):
            ModelProfile(name="p", model="m", headers={"bad header": "x"})
        with self.assertRaises(ValidationError):
            ModelProfile(name="p", model="m", headers={"x-test": "bad\r\nvalue"})
        with self.assertRaises(ValidationError):
            ModelProfile(name="p", model="m", headers={"x-test": "Café"})
        with self.assertRaises(ValidationError):
            ModelProfile(name="p", model="m", headers={"x-test": " leading"})
        with self.assertRaises(ValidationError):
            ModelProfile(name="p", model="m", headers={"x-test": "trailing "})
        with self.assertRaises(ValidationError):
            ModelProfile(name="p", model="m", session_header="bad header")

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "providers.json"
            path.write_text(
                json.dumps(
                    {
                        "profiles": {
                            "custom": {
                                "model": "m",
                                "headers": {"x-test": "secret\r\nvalue"},
                            }
                        }
                    }
                )
            )
            with self.assertRaises(ProfileSelectionError) as error:
                load_profiles(path=path, env={})
        self.assertNotIn("secret", str(error.exception))

    def test_session_header_overrides_a_static_header_and_falls_back_outside_a_run(self):
        profile = ModelProfile(
            name="p",
            model="m",
            headers={"x-test": "static", "X-OpenCode-Session": "static-session"},
            session_header="x-opencode-session",
        )
        with conversation_scope("session-1"):
            headers = request_headers(profile)
        self.assertEqual(headers["x-test"], "static")
        self.assertEqual(
            [key for key in headers if key.lower() == "x-opencode-session"],
            ["x-opencode-session"],
        )
        self.assertEqual(headers["x-opencode-session"], "session-1")
        self.assertTrue(current_conversation_id())

    def test_anthropic_models_request_sends_the_session_header(self):
        profile = ModelProfile(
            name="claude",
            model="m",
            provider="anthropic",
            api_key_literal="fixture-key",
            session_header="x-opencode-session",
        )
        with conversation_scope("session-1"):
            _, headers = provider_for(profile).models_request()
        self.assertEqual(headers["x-opencode-session"], "session-1")
        self.assertEqual(headers["x-api-key"], "fixture-key")

    def test_profiles_file_loads_session_header(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "providers.json"
            path.write_text(
                json.dumps(
                    {
                        "profiles": {
                            "custom": {
                                "model": "m",
                                "session_header": "x-opencode-session",
                            }
                        }
                    }
                )
            )
            profiles = load_profiles(path=path, env={})
        self.assertEqual(profiles["custom"].session_header, "x-opencode-session")


class HeaderRequestTests(unittest.IsolatedAsyncioTestCase):
    async def test_client_disables_redirects(self):
        profile = ModelProfile(name="p", model="m", api_key_literal="fixture-key")
        async with client_for(profile) as client:
            self.assertFalse(client._client.follow_redirects)

    async def test_chat_request_sends_the_session_header(self):
        profile = ModelProfile(
            name="go",
            model="fixture-model",
            base_url="https://gateway.example/v1",
            api_key_literal="fixture-key",
            session_header="x-opencode-session",
        )
        seen = {}

        def respond(request):
            seen["session"] = request.headers.get("x-opencode-session")
            return httpx.Response(200, json=_chat_response("fixture-model"))

        with conversation_scope("session-1"):
            client = client_for(profile).with_options(
                http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond))
            )
            try:
                turn = await provider_for(profile, client).generate(
                    [{"role": "user", "content": "hi"}], max_tokens=8
                )
            finally:
                await client.close()

        self.assertEqual(seen["session"], "session-1")
        self.assertEqual(turn.content, "ok")

    async def test_models_request_sends_the_session_header(self):
        profile = ModelProfile(
            name="go",
            model="fixture-model",
            base_url="https://gateway.example/v1",
            api_key_literal="fixture-key",
            headers={"X-OpenCode-Session": "static-session"},
            session_header="x-opencode-session",
        )
        with conversation_scope("session-1"):
            _, headers = provider_for(profile).models_request()
        self.assertEqual(
            [key for key in headers if key.lower() == "x-opencode-session"],
            ["x-opencode-session"],
        )
        self.assertEqual(headers["x-opencode-session"], "session-1")
        self.assertEqual(headers["Authorization"], "Bearer fixture-key")

    async def test_run_logged_binds_the_session_id(self):
        seen = []

        async def fake_run(question, **kwargs):
            seen.append(current_conversation_id())
            return {}

        with tempfile.TemporaryDirectory() as directory:
            store = SessionStore(Path(directory))
            await run_logged(
                store,
                "fixture-session",
                "question",
                profile=ModelProfile(name="p", model="m"),
                run=fake_run,
            )
        self.assertEqual(seen, ["fixture-session"])

    async def test_run_research_binds_the_conversation_before_setup(self):
        seen = []
        profile = ModelProfile(name="p", model="m", reader_profile="p")

        async def fake_window(current):
            seen.append(("window", current_conversation_id()))
            return current

        class FakeAgent:
            def __init__(self, **kwargs):
                pass

            async def run(self, *args, **kwargs):
                seen.append(("run", current_conversation_id()))
                return {}

        with (
            patch("trading_r1.research.with_context_window", side_effect=fake_window),
            patch("trading_r1.research.Agent", FakeAgent),
            patch("trading_r1.research.build_tool_registry", return_value=object()),
        ):
            await run_research(
                "question",
                profile=profile,
                reader_profile=profile,
                client=object(),
            )
            own = {value for _, value in seen}
            self.assertEqual(len(own), 1)
            self.assertTrue(next(iter(own)))

            seen.clear()
            await run_research(
                "question",
                profile=profile,
                reader_profile=profile,
                client=object(),
                conversation_id="hosted-session",
            )
        self.assertEqual({value for _, value in seen}, {"hosted-session"})
