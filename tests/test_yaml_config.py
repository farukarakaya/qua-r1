# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from trading_r1.cli import main
from trading_r1.cli import saas as saas_cli
from trading_r1.providers import ModelProfile, get_profile
from trading_r1.providers.anthropic import _blocks
from trading_r1.providers.profiles import default_backbone_choice
from trading_r1.saas.config import HostedConfig
from trading_r1.saas.engine import EngineRunRequest, HostedResearchEngine
from trading_r1.state import credentials
from trading_r1.state import runtime_config as rc
from trading_r1.state.config_file import ConfigurationError, read_config

YAML = """
env:
  TR1_HOME: ./state
  TR1_PROFILE: analyst
  CUSTOM_KEY: ${CUSTOM_KEY:-}
profiles:
  analyst:
    provider: chat
    model: vendor/analyst
    base_url: https://gateway.example/v1
    api_key_env: CUSTOM_KEY
    reader_profile: reader
  reader:
    extends: analyst
    role: reader
    model: vendor/reader
runtime:
  reader:
    char_budget: 18000
  limits:
    max_rounds: 12
saas:
  database_url: postgresql://database.example/qua
  api_port: 8181
  model_profile: analyst
  wiki_news_feeds: [https://news.example/feed.rss]
  allowed_tools: [web.search, data.market.bist_dossier]
  wiki_crawl_enabled: true
  enable_istfin: true
  static_dir: ./public
"""


class YamlConfigurationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.file = self.directory / "qua.yaml"
        self.file.write_text(YAML)

    def test_hosted_yaml_loads_lists_bools_profiles_and_only_declared_credentials(self):
        cfg = HostedConfig.from_env(
            {"CUSTOM_KEY": "fixture-key", "OTHER_SECRET": "excluded"}, config_file=self.file
        )
        self.assertEqual(cfg.allowed_tools, ("web.search", "data.market.bist_dossier"))
        self.assertEqual(cfg.wiki_news_feeds, ("https://news.example/feed.rss",))
        self.assertTrue(cfg.enable_istfin)
        self.assertTrue(cfg.wiki_crawl_enabled)
        self.assertNotIn("OTHER_SECRET", cfg.provider_credentials)
        with credentials.scoped(cfg.provider_credentials):
            analyst = get_profile(cfg.model_profile)
            reader = get_profile("reader")
        self.assertEqual(analyst.resolve_api_key(cfg.provider_credentials), "fixture-key")
        self.assertEqual(analyst.base_url, "https://gateway.example/v1")
        self.assertEqual(reader.model, "vendor/reader")
        self.assertEqual(reader.role, "reader")

    def test_legacy_wiki_settings_are_ignored(self):
        self.file.write_text(
            YAML
            + "  wiki_news_fetch_bodies: true\n"
            + "  wiki_article_model_profile: old-model\n"
            + "  wiki_briefs_queue: old-briefs\n"
            + "  wiki_briefs_concurrency: 3\n"
            + "  wiki_brief_model_profile: old-brief\n"
            + "  wiki_cluster_model_profile: old-cluster\n"
            + "  wiki_news_tier2_enabled: true\n"
            + "  wiki_platform_daily_token_budget: 250000\n"
        )
        cfg = HostedConfig.from_env(
            {"QUA_SAAS_WIKI_NEWS_FETCH_BODIES": "true"}, config_file=self.file
        )
        self.assertTrue(cfg.wiki_crawl_enabled)
        self.assertEqual(cfg.wiki_news_feeds, ("https://news.example/feed.rss",))
        for name in (
            "wiki_news_fetch_bodies",
            "wiki_article_model_profile",
            "wiki_briefs_queue",
            "wiki_briefs_concurrency",
            "wiki_brief_model_profile",
            "wiki_cluster_model_profile",
            "wiki_news_tier2_enabled",
            "wiki_platform_daily_token_budget",
        ):
            with self.subTest(name=name):
                self.assertNotIn(name, cfg.model_dump())

    def test_dotenv_and_shell_override_yaml_without_modifying_process_environment(self):
        dotenv = self.directory / "secrets.env"
        dotenv.write_text("CUSTOM_KEY=dotenv-key\nQUA_SAAS_PER_RUN_TOOL_LIMIT=18\n")
        with patch.dict(os.environ, {"QUA_SAAS_ENABLE_ISTFIN": "false"}, clear=True):
            cfg = HostedConfig.from_env(env_file=dotenv, config_file=self.file)
            self.assertFalse(cfg.enable_istfin)
            self.assertEqual(cfg.per_run_tool_limit, 18)
            self.assertEqual(cfg.provider_credentials["CUSTOM_KEY"], "dotenv-key")
            self.assertNotIn("TR1_CONFIG", os.environ)
            self.assertNotIn("CUSTOM_KEY", os.environ)

    def test_yaml_relative_paths_are_independent_of_the_current_directory(self):
        with tempfile.TemporaryDirectory() as other, contextlib.chdir(other):
            data = read_config(self.file, env={})
            cfg = HostedConfig.from_env({}, config_file=self.file)
        self.assertEqual(data["env"]["TR1_HOME"], str(self.directory / "state"))
        self.assertEqual(cfg.static_dir, self.directory / "public")

    def test_existing_environment_mode_and_home_paths_keep_their_meaning(self):
        with patch.dict(os.environ, {"HOME": str(self.directory)}):
            cfg = HostedConfig.from_env(
                {"QUA_SAAS_ENGINE_MODE": "STUB", "QUA_SAAS_STATIC_DIR": "~/assets"}
            )
        self.assertEqual(cfg.engine_mode, "stub")
        self.assertEqual(cfg.static_dir, self.directory / "assets")

    def test_runtime_yaml_merges_defaults_and_obeys_environment_overrides(self):
        cfg = rc.load_runtime_config(
            env={"TR1_CONFIG": str(self.file), "TR1_MAX_LLM_CALL_PER_RUN": "25"}
        )
        self.assertEqual(cfg.reader.char_budget, 18000)
        self.assertEqual(cfg.reader.max_tokens, rc.ReaderConfig().max_tokens)
        self.assertEqual(cfg.limits.max_rounds, 25)

    def test_explicit_legacy_json_layers_below_inline_yaml_in_hosted_scopes(self):
        (self.directory / "providers.json").write_text(
            '{"profiles":{"analyst":{"model":"legacy-model","context_window":64000}}}'
        )
        (self.directory / "runtime.json").write_text(
            '{"reader":{"char_budget":10000,"max_tokens":1024}}'
        )
        self.file.write_text(
            YAML.replace(
                "env:\n",
                "env:\n  TR1_PROVIDERS_CONFIG: ./providers.json\n"
                "  TR1_RUNTIME_CONFIG: ./runtime.json\n",
            )
        )
        cfg = HostedConfig.from_env({}, config_file=self.file)
        with credentials.scoped(cfg.provider_credentials):
            profile = get_profile("analyst")
            runtime = rc.load_runtime_config(env=cfg.provider_credentials)
        self.assertEqual(profile.model, "vendor/analyst")
        self.assertEqual(profile.context_window, 64000)
        self.assertEqual(runtime.reader.char_budget, 18000)
        self.assertEqual(runtime.reader.max_tokens, 1024)

    def test_yaml_environment_references_survive_background_credential_scopes(self):
        self.file.write_text(
            YAML.replace("postgresql://database.example/qua", "${DATABASE_CONNECTION}")
            .replace("vendor/analyst", "${ANALYST_MODEL}")
            .replace("18000", "${READER_CHARS}")
        )
        cfg = HostedConfig.from_env(
            {
                "DATABASE_CONNECTION": "postgresql://database.example/qua",
                "ANALYST_MODEL": "configured-model",
                "READER_CHARS": "15000",
                "OTHER_SECRET": "excluded",
            },
            config_file=self.file,
        )
        with credentials.scoped(cfg.provider_credentials):
            self.assertEqual(get_profile("analyst").model, "configured-model")
            self.assertEqual(
                rc.load_runtime_config(env=cfg.provider_credentials).reader.char_budget, 15000
            )
        self.assertNotIn("OTHER_SECRET", cfg.provider_credentials)

    def test_runtime_cache_reloads_after_yaml_changes(self):
        with (
            patch.dict(os.environ, {"TR1_CONFIG": str(self.file)}, clear=True),
            patch.object(rc, "_settled", None),
        ):
            self.assertEqual(rc.runtime_config().reader.char_budget, 18000)
            self.file.write_text(YAML.replace("18000", "12000"))
            stat = self.file.stat()
            os.utime(self.file, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
            self.assertEqual(rc.runtime_config().reader.char_budget, 12000)

    def test_unknown_keys_duplicates_and_unsafe_tags_fail_without_echoing_secret_values(self):
        invalid = (
            "saas:\n  wiki_crawl_enabld: secret-value\n",
            "runtime:\n  reader:\n    char_budjet: secret-value\n",
            "env:\n  CUSTOM_KEY: first-secret-value\n  CUSTOM_KEY: second-secret-value\n",
            "env: [secret-value]\n",
            "!!python/object/apply:os.system ['secret-value']",
            "env: [secret-value\n",
            "[secret-value]",
            "saas:\n  static_dir: {bad: secret-value}\n",
        )
        for text in invalid:
            with self.subTest(text=text):
                self.file.write_text(text)
                stderr = io.StringIO()
                with (
                    patch.dict(os.environ, {}, clear=True),
                    contextlib.chdir(self.directory),
                    contextlib.redirect_stderr(stderr),
                    patch.object(saas_cli, "_cmd_dev") as launch,
                ):
                    code = saas_cli.main(["--config", str(self.file), "dev"])
                self.assertEqual(code, 2)
                launch.assert_not_called()
                self.assertNotIn("secret-value", stderr.getvalue())

    def test_environment_references_support_required_values_and_explicit_defaults(self):
        self.file.write_text("saas:\n  session_secret: ${SESSION_SECRET}\n")
        with self.assertRaisesRegex(
            ConfigurationError, "requires environment variable SESSION_SECRET"
        ):
            read_config(self.file, env={})
        self.assertEqual(
            read_config(self.file, env={"SESSION_SECRET": "resolved"})["saas"]["session_secret"],
            "resolved",
        )
        self.file.write_text("saas:\n  session_secret: ${SESSION_SECRET:-fallback}\n")
        self.assertEqual(read_config(self.file, env={})["saas"]["session_secret"], "fallback")

    def test_terminal_cli_uses_inline_yaml_models_and_runtime(self):
        with (
            patch.dict(os.environ, {}, clear=True),
            patch("sys.argv", ["trading-r1", "--config", str(self.file)]),
            patch("trading_r1.cli.terminal._tui", return_value=0) as launch,
        ):
            with self.assertRaises(SystemExit) as result:
                main()
            self.assertEqual(result.exception.code, 0)
            self.assertEqual(get_profile().model, "vendor/analyst")
            self.assertEqual(rc.load_runtime_config().reader.char_budget, 18000)
            self.assertEqual(os.environ["TR1_HOME"], str(self.directory / "state"))
        launch.assert_called_once()

    def test_cli_routes_yaml_to_saas_and_host_port_flags_override_it(self):
        with (
            patch.dict(os.environ, {}, clear=True),
            contextlib.chdir(self.directory),
            patch(
                "sys.argv",
                ["trading-r1", "saas", "dev", "--config", str(self.file), "--port", "9191"],
            ),
            patch.object(saas_cli, "_cmd_dev", return_value=0) as launch,
        ):
            with self.assertRaises(SystemExit) as result:
                main()
            self.assertEqual(result.exception.code, 0)
        args, cfg = launch.call_args.args
        self.assertEqual(args.port, 9191)
        self.assertEqual(cfg.app_origin, "http://127.0.0.1:9191")
        self.assertEqual(cfg.model_profile, "analyst")

    def test_yaml_api_origin_is_respected_and_yaml_port_is_used(self):
        self.file.write_text(YAML + "  app_origin: https://research.example\n")
        with (
            patch.dict(os.environ, {}, clear=True),
            contextlib.chdir(self.directory),
            patch.object(saas_cli, "_cmd_api", return_value=0) as launch,
        ):
            self.assertEqual(saas_cli.main(["--config", str(self.file), "api"]), 0)
        args, cfg = launch.call_args.args
        self.assertEqual(args.port, 8181)
        self.assertEqual(cfg.app_origin, "https://research.example")

    def test_explicit_secret_file_does_not_merge_an_unselected_default_dotenv(self):
        (self.directory / ".env").write_text("QUA_SAAS_MODEL_PROFILE=unexpected-default\n")
        secrets = self.directory / "secrets.env"
        secrets.write_text("CUSTOM_KEY=fixture-key\n")
        with (
            patch.dict(os.environ, {}, clear=True),
            contextlib.chdir(self.directory),
            patch(
                "sys.argv",
                [
                    "trading-r1",
                    "--config",
                    str(self.file),
                    "--env-file",
                    str(secrets),
                    "saas",
                    "dev",
                ],
            ),
            patch.object(saas_cli, "_cmd_dev", return_value=0) as launch,
            self.assertRaises(SystemExit),
        ):
            main()
        cfg = launch.call_args.args[1]
        self.assertEqual(cfg.model_profile, "analyst")
        self.assertEqual(cfg.provider_credentials["CUSTOM_KEY"], "fixture-key")

    async def test_hosted_analyst_uses_yaml_runtime_under_hosted_operational_caps(self):
        cfg = HostedConfig.from_env({}, config_file=self.file)
        request = EngineRunRequest(
            workspace_id="workspace",
            session_id="session",
            run_id="run",
            question="Research",
            mode="auto",
            history=[],
            prior_evidence=[],
            next_evidence_num=1,
            prior_sources=[],
            decision_checkpoint=None,
            model_profile="analyst",
            reader_profile="reader",
            enable_istfin=False,
            allowed_tools=(),
            per_run_timeout_s=25,
            per_run_tool_limit=7,
            provider_credentials=cfg.provider_credentials,
        )
        research = AsyncMock(return_value={"text": "Report.", "termination": "answer"})
        with patch("trading_r1.saas.engine.run_research", research):
            result = await HostedResearchEngine().execute(request, lambda *_: None)
        self.assertEqual(result.status, "completed")
        self.assertTrue(research.await_args.kwargs["use_bist_governance"])
        runtime = research.await_args.kwargs["config"]
        self.assertEqual(runtime.reader.char_budget, 18000)
        self.assertEqual(runtime.limits.max_rounds, 12)
        self.assertEqual(runtime.limits.run_timeout_s, 25)
        self.assertEqual(runtime.limits.max_tool_calls, 7)

    def test_reference_example_covers_all_supported_server_runtime_and_profile_fields(self):
        reference = Path(__file__).resolve().parents[1] / "qua.example.yaml"
        document = read_config(reference, env={})
        self.assertEqual(set(document["saas"]), set(HostedConfig.model_fields))
        defaults = rc.RuntimeConfig().model_dump()
        self.assertEqual(set(document["runtime"]), set(defaults))
        for section in defaults:
            self.assertEqual(set(document["runtime"][section]), set(defaults[section]))
        self.assertEqual(
            set(document["profiles"]["custom-analyst"]), set(ModelProfile.model_fields) - {"name"}
        )
        cfg = HostedConfig.from_env({}, config_file=reference)
        self.assertFalse(cfg.wiki_crawl_enabled)
        self.assertFalse(cfg.enable_istfin)
        self.assertEqual(cfg.model_profile, "gpt")

    def test_top_level_cli_yaml_with_saas_allows_default_dotenv_to_satisfy_and_override(self):
        self.file.write_text(YAML.replace("postgresql://database.example/qua", "${DB_URL}"))
        (self.directory / ".env").write_text(
            "DB_URL=postgresql://dotenv.example/qua\n"
            "CUSTOM_KEY=dotenv-key\n"
            "TR1_PROFILE=override-from-dotenv\n"
        )
        with (
            patch.dict(os.environ, {}, clear=True),
            contextlib.chdir(self.directory),
            patch("sys.argv", ["trading-r1", "--config", str(self.file), "saas", "dev"]),
            patch.object(saas_cli, "_cmd_dev", return_value=0) as launch,
            self.assertRaises(SystemExit) as result,
        ):
            main()
        self.assertEqual(result.exception.code, 0)
        cfg = launch.call_args.args[1]
        self.assertEqual(cfg.database_url, "postgresql://dotenv.example/qua")
        self.assertEqual(cfg.provider_credentials["CUSTOM_KEY"], "dotenv-key")
        self.assertNotIn("TR1_CONFIG", os.environ)
        with (
            contextlib.chdir(self.directory),
            patch.dict(os.environ, {}, clear=True),
        ):
            env_map = saas_cli.load_env_map(None, config_file=self.file)
        self.assertEqual(env_map["TR1_PROFILE"], "override-from-dotenv")

    def test_skills_dir_splits_on_pathsep_and_recursion_error_is_wrapped(self):
        first = self.directory / "skills-a"
        second = self.directory / "skills-b"
        cfg_file = self.directory / "skills.yaml"
        cfg_file.write_text(f"env:\n  TR1_SKILLS_DIR: ./skills-a{os.pathsep}{second}\n")
        data = read_config(cfg_file)
        self.assertEqual(
            data["env"]["TR1_SKILLS_DIR"],
            f"{first.resolve()}{os.pathsep}{second.resolve()}",
        )

        with (
            patch("trading_r1.state.config_file.yaml.load", side_effect=RecursionError),
            self.assertRaises(ConfigurationError),
        ):
            read_config(self.file)

    def test_profiles_default_backbone_respects_explicit_env(self):
        custom_providers = self.directory / "providers.json"
        custom_providers.write_text('{"default": "gemini"}\n')
        with (
            patch("trading_r1.providers.profiles.persisted_backbone", return_value=None),
            patch.dict(os.environ, {"TR1_PROVIDERS_CONFIG": str(custom_providers)}, clear=False),
        ):
            self.assertEqual(
                default_backbone_choice(env={"TR1_PROVIDERS_CONFIG": str(custom_providers)}),
                ("gemini", "file"),
            )
            self.assertEqual(default_backbone_choice(env={}), (None, None))

    def test_anthropic_blocks_skips_empty_data_b64_payloads(self):
        native = {"type": "image", "source": {"type": "url", "url": "https://example.com/a.png"}}
        blocks = _blocks(
            [
                {"type": "text", "text": "hello"},
                {"type": "image", "media_type": "image/png", "data_b64": ""},
                {"type": "document", "media_type": "application/pdf", "data_b64": None},
                {"type": "image", "media_type": "image/png", "data_b64": "AAAA"},
                native,
            ]
        )
        self.assertEqual(
            blocks,
            [
                {"type": "text", "text": "hello"},
                {
                    "type": "image",
                    "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"},
                },
                native,
            ],
        )
