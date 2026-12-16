# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Shared article model and run-scoped source numbering for KAP and Foreks news tools."""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import BaseModel, Field

from trading_r1.contract.spec import hint
from trading_r1.contract.units import Code, Day, Text, Unit
from trading_r1.runtime.sources import cite_source, in_run

NEWS_PAGE = 25
_LEAD_CHARS = 160


class Article(BaseModel):
    """A news or disclosure item with its run-assigned ``[N]`` citation number."""

    source: Annotated[int | str | None, Field(json_schema_extra={"unit": Unit.CODE.value})] = None
    id: Annotated[str | int | None, hint(hidden=True)] = None
    published: Day = None
    time_basis: Code = None
    publisher: Code = None
    title: Code
    url: Code = None
    summary: Text = None


def lead(summary: str | None) -> str:
    """First snippet of an article summary for the sources rail."""
    text = summary or ""
    return text if len(text) <= _LEAD_CHARS else text[: _LEAD_CHARS - 1].rstrip() + "…"


def number(items: list[dict[str, Any]]) -> dict[str, int | str]:
    """Register each article as a numbered run source and set its ``source`` field."""
    out: dict[str, int | str] = {}
    run = in_run()
    for a in items:
        n = cite_source(a.get("url") or "", a.get("title"), lead(a.get("summary")))
        a["source"] = n if run else a.get("id")
        if a.get("id") is not None and a["source"] is not None:
            out[str(a["id"])] = a["source"]
    return out
