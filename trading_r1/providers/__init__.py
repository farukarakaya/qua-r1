# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Model-agnostic provider seam.

``provider_for(profile)`` returns a :class:`Provider` for the profile's wire protocol
(``chat``, ``openai-responses``, ``anthropic``, or ``gemini``).
"""

import importlib
from typing import Any

from trading_r1.providers.base import AssistantTurn, Provider, ToolCall
from trading_r1.providers.client import build_create_kwargs, client_for, complete
from trading_r1.providers.profiles import (
    Generation,
    ModelProfile,
    ProfileSelectionError,
    get_profile,
    load_profiles,
)

PROTOCOLS: dict[str, str] = {
    "chat": "trading_r1.providers.chat:ChatCompletionsProvider",
    "openai-responses": "trading_r1.providers.openai:OpenAIProvider",
    "gemini": "trading_r1.providers.gemini:GeminiProvider",
    "anthropic": "trading_r1.providers.anthropic:AnthropicProvider",
}


def provider_for(profile: ModelProfile, client: Any | None = None) -> Provider:
    """Build the :class:`Provider` for a profile."""
    module, _, name = PROTOCOLS[profile.provider].partition(":")
    return getattr(importlib.import_module(module), name)(profile, client)


__all__ = [
    "AssistantTurn",
    "Generation",
    "ModelProfile",
    "PROTOCOLS",
    "Provider",
    "ToolCall",
    "ProfileSelectionError",
    "build_create_kwargs",
    "client_for",
    "complete",
    "get_profile",
    "load_profiles",
    "provider_for",
]
