# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Built-in cloud model profiles (OpenAI, Anthropic, Google Gemini)."""

from __future__ import annotations

from typing import Any

_ANTHROPIC_BASE_URL = "https://api.anthropic.com"


def builtin_profiles() -> dict[str, dict[str, Any]]:
    """Built-in profile definitions, keyed by profile name."""
    return {
        "gpt": {
            "name": "gpt",
            "model": "gpt-6.1-sol",
            "api_key_env": "OPENAI_API_KEY",
            "provider": "openai-responses",
            "adapter": "openai-reasoning",
            "reader_profile": "gpt-reader",
            "context_window": 922000,
        },
        "gpt-reader": {
            "name": "gpt-reader",
            "role": "reader",
            "api_key_env": "OPENAI_API_KEY",
            "model": "gpt-6-luna",
            "adapter": "openai-reasoning",
        },
        "anthropic": {
            "name": "anthropic",
            "model": "claude-sonnet-5-5",
            "provider": "anthropic",
            "base_url": _ANTHROPIC_BASE_URL,
            "api_key_env": "ANTHROPIC_API_KEY",
            "reader_profile": "anthropic-reader",
            "context_window": 200000,
        },
        "anthropic-reader": {
            "name": "anthropic-reader",
            "role": "reader",
            "model": "claude-haiku-5-5",
            "provider": "anthropic",
            "base_url": _ANTHROPIC_BASE_URL,
            "api_key_env": "ANTHROPIC_API_KEY",
        },
        "gemini": {
            "name": "gemini",
            "model": "gemini-3.8-flash",
            "provider": "gemini",
            "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
            "api_key_env": "GEMINI_API_KEY",
            "reader_profile": "gemini",
            "context_window": 1048576,
            "generation": {"temperature": 0.7, "top_p": 0.95},
        },
    }
