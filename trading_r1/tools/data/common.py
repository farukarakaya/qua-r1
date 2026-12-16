# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Shared helpers for market and macro data tools."""

from __future__ import annotations

import calendar
import datetime as dt
import numbers
from typing import Annotated, Any

from pydantic import AfterValidator, BeforeValidator, Field

from trading_r1.tools.data.symbols import canonical

__all__ = [
    "Symbol",
    "SymbolList",
    "TICKER_MAX_LEN",
    "is_num",
    "months_back",
    "provenance",
]

TICKER_MAX_LEN = 40


def _normalize(value: Any) -> Any:
    return canonical(value) if isinstance(value, str) else value


def _distinct(names: list[str]) -> list[str]:
    if len(set(names)) != len(names):
        raise ValueError("symbols must be distinct")
    return names


Symbol = Annotated[str, BeforeValidator(_normalize), Field(min_length=1, max_length=TICKER_MAX_LEN)]
SymbolList = Annotated[list[Symbol], AfterValidator(_distinct)]


def is_num(v: Any) -> bool:
    """True for a real, non-NaN number; bool is excluded."""
    return isinstance(v, numbers.Real) and not isinstance(v, bool) and v == v


def months_back(day: dt.date, months: int) -> dt.date:
    """Calendar months before ``day``, clamping month ends."""
    index = day.year * 12 + day.month - 1 - months
    year, month = divmod(index, 12)
    return day.replace(
        year=year, month=month + 1, day=min(day.day, calendar.monthrange(year, month + 1)[1])
    )


def provenance(
    *,
    subject: str | None = None,
    view: str | None = None,
    as_of: str | None = None,
    source: str | None = None,
) -> dict[str, str]:
    """Build standard provenance metadata for a data tool result."""
    out: dict[str, str] = {}
    if source:
        out["source"] = source
    if as_of:
        out["as_of"] = as_of[:10]
    if subject:
        out["subject"] = subject
    if view:
        out["view"] = view
    return out
