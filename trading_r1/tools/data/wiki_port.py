# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Run-scoped access to the stock wiki."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date
from decimal import Decimal
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field


class ScanDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    universe_key: str = "XIST:XU100"
    metric_key: str = "operating_margin"
    comparison: Literal["yoy_diff", "yoy_pct", "latest"] = "yoy_diff"
    period_type: Literal["quarter", "annual", "instant"] = "quarter"
    period_end: date | None = None
    reporting_basis: str | None = None
    min_change: Decimal | None = None
    max_change: Decimal | None = None
    min_value: Decimal | None = None
    max_value: Decimal | None = None
    membership_as_of: date | None = None
    allow_mixed_periods: bool = False
    limit: int = Field(100, ge=1)


class WikiPort(Protocol):
    async def read_brief(
        self, symbol: str, *, force_refresh: bool = False, include_notes: bool = True
    ) -> dict[str, Any]: ...

    async def list_changes(
        self,
        *,
        symbol: str | None = None,
        scan_id: str | None = None,
        since_commit_seq: int | None = None,
        use_checkpoint: bool = True,
        advance_checkpoint: bool = False,
        limit: int = 50,
    ) -> dict[str, Any]: ...

    async def run_scan(
        self,
        definition: ScanDefinition | None = None,
        *,
        save_as: str | None = None,
        scan_id: str | None = None,
    ) -> dict[str, Any]: ...

    async def read_notes(self, symbol: str) -> list[dict[str, Any]]: ...

    async def write_note(
        self,
        symbol: str,
        body_markdown: str,
        *,
        section_key: str | None = None,
        source_refs: tuple[str, ...] = (),
    ) -> dict[str, Any]: ...

    async def record_tool_fetch(
        self,
        tool_name: str,
        args: dict[str, Any],
        result_payload: dict[str, Any],
        *,
        as_of: str | None = None,
    ) -> None: ...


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
