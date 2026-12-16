# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Request-scoped credential overlay for provider and data-tool lookups."""

from __future__ import annotations

import contextlib
import os
from collections.abc import Iterator, Mapping
from contextvars import ContextVar

_scoped_env: ContextVar[Mapping[str, str] | None] = ContextVar("tr1_scoped_env", default=None)


def is_scoped() -> bool:
    """Whether an explicit request-scoped credential mapping is active."""
    return _scoped_env.get() is not None


@contextlib.contextmanager
def scoped(env: Mapping[str, str]) -> Iterator[None]:
    """Bind an explicit credential mapping for the current async/thread context."""
    token = _scoped_env.set(dict(env))
    try:
        yield
    finally:
        _scoped_env.reset(token)


def overlay(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return the active scoped credential mapping, or a copy of ``env`` / ``os.environ``."""
    if env is None and (scoped_env := _scoped_env.get()) is not None:
        return dict(scoped_env)
    return dict(os.environ if env is None else env)
