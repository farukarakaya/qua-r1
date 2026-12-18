# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Shared BIST disclosure and valuation request and row schemas."""

from __future__ import annotations

import datetime as dt
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from trading_r1.contract.spec import ToolError
from trading_r1.contract.units import Code, Multiple, Text
from trading_r1.tools.data import bist
from trading_r1.tools.data.common import Symbol, SymbolList


def ticker(symbol: str) -> str:
    code = bist.bist_ticker(symbol)
    if not code:
        raise ToolError("Use a BIST ticker like XIST:THYAO or THYAO.IS.")
    return code


def window(
    start: dt.date | None, end: dt.date | None, default: int, maximum: int
) -> tuple[dt.date, dt.date]:
    last = end or dt.datetime.now(bist.istanbul()).date()
    first = start or last - dt.timedelta(days=default - 1)
    if not 0 <= (last - first).days < maximum:
        raise ToolError(f"Use a date range of 1 to {maximum} calendar days.")
    return first, last


class BistRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DateWindow(BistRequest):
    start: dt.date | None = Field(None, description="First date, inclusive (Istanbul).")
    end: dt.date | None = Field(None, description="Last date, inclusive (Istanbul).")

    @model_validator(mode="after")
    def _check_order(self) -> Self:
        if self.start and self.end and self.start > self.end:
            raise ValueError("start must be on or before end")
        return self

    def date_params(self) -> dict[str, str | int]:
        return {k: day.isoformat() for k, day in (("from", self.start), ("to", self.end)) if day}


class NewsRequest(DateWindow):
    symbols: SymbolList = Field(
        default_factory=list, max_length=50, description="Qualified BIST symbols, e.g. THYAO.IS."
    )
    types: list[Literal["FR", "ODA", "CA", "DG", "DUY", "FON"]] = Field(
        default_factory=list,
        max_length=6,
        description="FR financial reports, ODA material events, CA corporate actions, DG other, "
        "DUY announcements, FON fund disclosures.",
    )
    query: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=120)]
        | None
    ) = None
    cursor: int | None = Field(None, gt=0, description="next_cursor from the previous page.")
    limit: int = Field(15, ge=1, le=100)


class ProviderRow(BaseModel):
    model_config = ConfigDict(validate_by_name=True, json_schema_mode_override="serialization")


class ContentBlock(BaseModel):
    type: Code
    label: Text = None
    value: Text = None


class Attachment(ProviderRow):
    name: Text = Field(None, validation_alias="fileName")
    url: Code = None


Metric = Literal["pe", "pb", "evSales", "evEbitda", "peg"]


class RatiosRequest(DateWindow):
    symbol: Symbol = Field(description="Qualified BIST stock, e.g. XIST:THYAO.")
    metrics: list[Metric] = Field(default_factory=lambda: ["pe", "pb"], min_length=1, max_length=5)
    limit: int = Field(60, ge=1, le=500, description="Maximum number of daily observations.")


class RatioRow(ProviderRow):
    day: str
    as_of_quarter: Code = Field(validation_alias="asOfQuarter")
    as_of_source: Code = Field(validation_alias="asOfSource")
    values: dict[str, Multiple]


ReportType = Literal[
    "financial",
    "activity",
    "governance",
    "sustainability",
    "dividend_policy",
    "valuation",
]


class ReportsRequest(DateWindow):
    symbol: Symbol = Field(description="Qualified BIST stock, e.g. XIST:THYAO or THYAO.IS.")
    report_type: ReportType = Field(
        description="financial (Finansal Rapor), activity (Faaliyet Raporu), "
        "governance (Kurumsal Yönetim Uyum Raporu), sustainability (Sürdürülebilirlik or TSRS), "
        "dividend_policy (Kar Dağıtım Politikası), or valuation (Değerleme Raporu)."
    )
    years: int = Field(
        3,
        ge=1,
        le=10,
        description="Lookback years when start is omitted for financial reports (1 to 10).",
    )
    cursor: int | None = Field(None, gt=0, description="next_cursor from the previous page.")
    limit: int = Field(20, ge=1, le=100)
