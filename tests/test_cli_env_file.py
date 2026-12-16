# SPDX-License-Identifier: Apache-2.0

import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from trading_r1.cli import main
from trading_r1.cli import saas as saas_cli
from trading_r1.providers import load_profiles


class TestEnvFile(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.env_file = self.directory / ".env"

    def test_saas_cli_loads_env_file_with_shell_precedence(self):
        self.env_file.write_text(
            "QUA_SAAS_MODEL_PROFILE=gpt\nOPENAI_API_KEY=file-key\nISTFIN_API_KEY=file-istfin\n"
        )
        with (
            patch.dict(os.environ, {"OPENAI_API_KEY": "shell-key"}, clear=True),
            patch("sys.argv", ["trading-r1", "-e", str(self.env_file), "saas", "dev"]),
            patch.object(saas_cli, "_cmd_dev", return_value=0) as launch,
            self.assertRaises(SystemExit) as result,
        ):
            main()
        self.assertEqual(result.exception.code, 0)
        cfg = launch.call_args.args[1]
        self.assertEqual(cfg.model_profile, "gpt")
        self.assertEqual(cfg.provider_credentials["OPENAI_API_KEY"], "shell-key")
        self.assertEqual(cfg.provider_credentials["ISTFIN_API_KEY"], "file-istfin")

    def test_missing_file_fails_before_launch(self):
        stderr = io.StringIO()
        with (
            patch("sys.argv", ["trading-r1", "--env-file", str(self.env_file), "saas", "dev"]),
            patch.object(saas_cli, "_cmd_dev") as launch,
            redirect_stderr(stderr),
            self.assertRaises(SystemExit) as result,
        ):
            main()
        launch.assert_not_called()
        self.assertEqual(result.exception.code, 2)
        self.assertIn("cannot read environment file", stderr.getvalue())

    def test_profile_specific_settings_take_precedence(self):
        providers = self.directory / "providers.json"
        providers.write_text('{"profiles":{"gpt-reader":{"base_url":"https://reader.example/v1"}}}')
        profiles = load_profiles(
            path=providers,
            env={
                "QUA_MODEL": "fixture-model",
                "QUA_REASONING_EFFORT": "low",
                "OPENAI_BASE_URL": "https://gateway.example/v1",
                "TR1_GPT_MODEL": "main-model",
                "TR1_GPT_BASE_URL": "https://main.example/v1",
                "TR1_GPT_REASONING_EFFORT": " Medium ",
                "TR1_GPT_READER_REASONING_EFFORT": "none",
            },
        )
        self.assertEqual(profiles["gpt"].model, "main-model")
        self.assertEqual(profiles["gpt"].base_url, "https://main.example/v1")
        self.assertEqual(profiles["gpt"].reasoning_effort, "medium")
        self.assertEqual(profiles["gpt-reader"].base_url, "https://reader.example/v1")
        self.assertEqual(profiles["gpt-reader"].reasoning_effort, "none")
