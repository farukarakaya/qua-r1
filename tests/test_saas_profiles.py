# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import httpx
from google.genai import types
from openai import AsyncOpenAI

from trading_r1.providers import get_profile, provider_for
from trading_r1.providers.profiles import ProfileSelectionError
from trading_r1.saas.config import HostedConfig
from trading_r1.saas.wiki import jobs
from trading_r1.saas.wiki.briefs import BriefResult
from trading_r1.saas.wiki.crawler import NewsCrawlSummary
from trading_r1.state import credentials


class HostedProfilesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.profiles_file = self.directory / "providers.json"
        self.profiles_file.write_text(
            json.dumps(
                {
                    "profiles": {
                        "analyst": {
                            "provider": "chat",
                            "base_url": "https://openrouter.ai/api/v1",
                            "model": "vendor/analyst-fixture",
                            "api_key_env": "ROUTER_KEY",
                            "reader_profile": "reader",
                        },
                        "reader": {
                            "provider": "chat",
                            "role": "reader",
                            "base_url": "https://reader.example/v1",
                            "model": "reader-fixture",
                            "api_key_env": "READER_KEY",
                        },
                        "summarizer": {
                            "provider": "gemini",
                            "model": "gemini-fixture",
                            "api_key_env": "SUMMARY_KEY",
                        },
                        "brief": {
                            "provider": "chat",
                            "base_url": "https://gateway.example/v1",
                            "model": "brief-fixture",
                            "api_key_env": "BRIEF_KEY",
                        },
                    }
                }
            )
        )
        self.env = {
            "TR1_PROVIDERS_CONFIG": str(self.profiles_file),
            "QUA_SAAS_MODEL_PROFILE": "analyst",
            "QUA_SAAS_READER_PROFILE": "reader",
            "QUA_SAAS_WIKI_ARTICLE_MODEL_PROFILE": "summarizer",
            "QUA_SAAS_WIKI_CLUSTER_MODEL_PROFILE": "analyst",
            "QUA_SAAS_WIKI_BRIEF_MODEL_PROFILE": "brief",
            "ROUTER_KEY": "router-fixture-key",
            "READER_KEY": "reader-fixture-key",
            "SUMMARY_KEY": "summary-fixture-key",
            "BRIEF_KEY": "brief-fixture-key",
            "UNRELATED_SECRET": "must-not-enter-hosted-scope",
        }

    def test_explicit_profiles_and_named_credentials_remain_isolated_from_machine_defaults(self):
        cfg = HostedConfig.from_env(self.env)
        self.assertNotIn("UNRELATED_SECRET", cfg.provider_credentials)
        with (
            patch.dict(os.environ, {"TR1_PROVIDERS_CONFIG": "/missing/ambient-profiles.json"}),
            credentials.scoped(cfg.provider_credentials),
        ):
            for name, key in (("analyst", "ROUTER_KEY"), ("summarizer", "SUMMARY_KEY")):
                self.assertEqual(get_profile(name).resolve_api_key(), self.env[key])
            with self.assertRaises(ProfileSelectionError):
                get_profile("unknown-custom-profile")
            with credentials.scoped({}), self.assertRaises(ProfileSelectionError):
                get_profile("analyst")

    def test_missing_or_invalid_explicit_file_fails_instead_of_selecting_builtins(self):
        env = {**self.env, "TR1_PROVIDERS_CONFIG": str(self.directory / "missing.json")}
        with self.assertRaises(ProfileSelectionError):
            HostedConfig.from_env(env)
        self.profiles_file.write_text('{"profiles":{"broken":{"api_key":"secret-value"}}}')
        with self.assertRaises(ProfileSelectionError) as error:
            HostedConfig.from_env(self.env)
        self.assertNotIn("secret-value", str(error.exception))

    async def test_custom_chat_requests_use_each_profiles_endpoint_model_and_credential(self):
        cfg = HostedConfig.from_env(self.env)
        requests = []

        def respond(request):
            data = json.loads(request.content)
            requests.append((str(request.url), request.headers["authorization"], data["model"]))
            return httpx.Response(
                200,
                json={
                    "id": "fixture-completion",
                    "object": "chat.completion",
                    "created": 0,
                    "model": data["model"],
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "Fixture response."},
                            "finish_reason": "stop",
                        }
                    ],
                },
            )

        with credentials.scoped(cfg.provider_credentials):
            for name in ("analyst", "reader", "brief"):
                profile = get_profile(name)
                async with AsyncOpenAI(
                    base_url=profile.base_url,
                    api_key=profile.resolve_api_key(),
                    http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
                ) as client:
                    turn = await provider_for(profile, client).generate(
                        [{"role": "user", "content": "Summarize the supplied facts."}],
                        max_tokens=128,
                    )
                self.assertEqual(turn.content, "Fixture response.")
        self.assertEqual(
            requests,
            [
                (
                    "https://openrouter.ai/api/v1/chat/completions",
                    "Bearer router-fixture-key",
                    "vendor/analyst-fixture",
                ),
                (
                    "https://reader.example/v1/chat/completions",
                    "Bearer reader-fixture-key",
                    "reader-fixture",
                ),
                (
                    "https://gateway.example/v1/chat/completions",
                    "Bearer brief-fixture-key",
                    "brief-fixture",
                ),
            ],
        )

    async def test_native_gemini_profile_uses_its_custom_credential_and_model(self):
        cfg = HostedConfig.from_env(self.env)
        generate = AsyncMock(
            return_value=types.GenerateContentResponse(
                candidates=[
                    types.Candidate(
                        content=types.Content(parts=[types.Part(text="Gemini summary.")]),
                        finish_reason="STOP",
                    )
                ]
            )
        )
        client = Mock(aio=Mock(models=Mock(generate_content=generate)))
        with (
            credentials.scoped(cfg.provider_credentials),
            patch("trading_r1.providers.gemini.genai.Client", return_value=client) as create,
        ):
            turn = await provider_for(get_profile("summarizer")).generate(
                [{"role": "user", "content": "Article facts."}], max_tokens=128
            )
        self.assertEqual(create.call_args.kwargs["api_key"], "summary-fixture-key")
        self.assertEqual(generate.await_args.kwargs["model"], "gemini-fixture")
        self.assertEqual(turn.content, "Gemini summary.")

    async def test_wiki_jobs_use_individual_profiles_or_the_existing_wiki_default(self):
        for overrides in ({}, self.env):
            with self.subTest(overrides=bool(overrides)):
                cfg = HostedConfig.from_env(
                    {"QUA_SAAS_WIKI_MODEL_PROFILE": "shared-wiki", **overrides}
                )
                database = Mock(dispose=AsyncMock())
                cluster = Mock(cluster_recent=AsyncMock(return_value=Mock(affected_entities=())))
                writer = Mock(write_section=AsyncMock(return_value=BriefResult(status="noop")))
                with (
                    patch.object(jobs, "create_hosted_async_engine", return_value=database),
                    patch.object(jobs, "ArticleSummarizer") as summarize,
                    patch.object(jobs, "EventClusterer", return_value=cluster) as cluster_type,
                    patch.object(jobs, "BriefWriter", return_value=writer) as writer_type,
                    patch.object(
                        jobs,
                        "crawl_news_feeds",
                        return_value=NewsCrawlSummary(
                            feeds_checked=0, feeds_failed=0, articles_seen=0
                        ),
                    ) as crawl,
                ):
                    await jobs._run_news_crawl(cfg, None, None)
                    await jobs._write_section(cfg, str(uuid4()), "overview", "basis")
                expected = ("summarizer", "analyst", "brief") if overrides else ("shared-wiki",) * 3
                self.assertEqual(summarize.call_args.kwargs["wiki_model_profile"], expected[0])
                self.assertEqual(cluster_type.call_args.kwargs["wiki_model_profile"], expected[1])
                self.assertEqual(writer_type.call_args.kwargs["wiki_model_profile"], expected[2])
                self.assertIs(
                    crawl.await_args.kwargs["summarize_article"], summarize.return_value.summarize
                )
