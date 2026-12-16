# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Quirk adapters: per-model transforms of chat-completion kwargs."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from trading_r1.providers.adapters.reasoning import reasoning_adapter

Adapter = Callable[[dict[str, Any]], dict[str, Any]]

_ADAPTERS: dict[str, Adapter] = {
    "openai-reasoning": reasoning_adapter,
}


def apply_adapter(name: str | None, kwargs: dict[str, Any]) -> dict[str, Any]:
    """Apply the named adapter to ``kwargs``; identity when name is falsy or unknown."""
    if not name:
        return kwargs
    adapter = _ADAPTERS.get(name)
    return adapter(kwargs) if adapter is not None else kwargs


__all__ = ["Adapter", "apply_adapter", "reasoning_adapter"]
