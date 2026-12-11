# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Run-scoped access to the stock wiki."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Protocol


class WikiPort(Protocol):
    async def read_cached_fetch(
        self, tool_name: str, args: dict[str, Any]
    ) -> dict[str, Any] | None: ...

    async def record_tool_fetch(
        self,
        tool_name: str,
        args: dict[str, Any],
        result_payload: dict[str, Any],
        *,
        as_of: str | None = None,
    ) -> None: ...

    async def read_bist_dossier(
        self, symbol: str, *, force_refresh: bool = False
    ) -> dict[str, Any]: ...

    async def read_bist_deep_dive(self, symbol: str) -> dict[str, Any]: ...

    async def search_news_radar(
        self,
        *,
        query: str | None = None,
        symbol: str | None = None,
        days: int = 14,
        limit: int = 12,
    ) -> dict[str, Any]: ...


_active: ContextVar[WikiPort | None] = ContextVar("tr1_wiki_port", default=None)


@contextmanager
def wiki_scope(port: WikiPort) -> Iterator[None]:
    token = _active.set(port)
    try:
        yield
    finally:
        _active.reset(token)


def current_wiki_port() -> WikiPort | None:
    return _active.get()
