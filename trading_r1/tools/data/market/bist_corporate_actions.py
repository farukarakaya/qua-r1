# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Dated BIST dividends and share adjustments for a basket of equities."""

from __future__ import annotations

import asyncio
import datetime as dt
import math
from collections import Counter
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from trading_r1.contract.spec import Output, Provenance, Result, ToolError, ToolSpec, hint
from trading_r1.contract.units import Code, Count, Day, Multiple, Percent, Price, Text
from trading_r1.tools.data import bist
from trading_r1.tools.data.common import SymbolList
from trading_r1.tools.data.market.bist_data import fetch_corporate_actions

_SOURCE = "İş Yatırım via borsapy"
Status = Literal["provisional", "no_events_reported", "unresolved", "unavailable"]


class CorporateActionsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbols: SymbolList = Field(min_length=1, max_length=20)
    start: dt.date
    end: dt.date

    @model_validator(mode="after")
    def _date_order(self) -> CorporateActionsRequest:
        if self.start > self.end:
            raise ValueError("start must be on or before end")
        return self


class Dividend(Output):
    ex_date: Day
    reported_amount: Price
    amount: Price  # gross TRY per share on the current split-adjusted basis


class DividendHistory(Output):
    start: Day
    end: Day
    status: Status
    payments: list[Dividend]


class CapitalAction(Output):
    date: Day
    bonus_factor: Multiple
    rights_pct: Percent


class Coverage(Output):
    status: Code
    dividends: Count
    capital_actions: Count


class CorporateActionsOutput(Output):
    currency: Code = "TRY"
    start: Day
    end: Day
    adjustment_through: Day
    coverage: dict[str, Coverage]
    notes: list[Text]
    dividends: Annotated[dict[str, DividendHistory], hint(hidden=True)]
    capital_actions: Annotated[dict[str, list[CapitalAction]], hint(hidden=True)]


def _normalize(
    rows: list[dict[str, Any]],
    issues: list[str],
    start: dt.date,
    end: dt.date,
    through: dt.date,
) -> tuple[DividendHistory, list[CapitalAction], list[str]]:
    notes = list(issues)
    dated = [(dt.date.fromisoformat(row["Date"][:10]), row) for row in rows]
    dividends = [
        (day, row["Amount"])
        for day, row in dated
        if row["action"] == "dividend" and start <= day <= end
    ]
    capital = [
        (
            day,
            1 + ((row["BonusFromCapital"] or 0) + (row["BonusFromDividend"] or 0)) / 100,
            row["RightsIssue"],
        )
        for day, row in dated
        if row["action"] == "capital_change" and start <= day <= through
    ]
    bonuses = Counter(day for day, factor, _ in capital if factor > 1)
    if any(count > 1 for count in bonuses.values()):
        notes.append("Multiple bonus adjustments on one date need verification.")
    if any(day in bonuses for day, _ in dividends):
        notes.append("Dividends and bonus adjustments on the same date need verification.")
    if len(set(dividends)) != len(dividends):
        notes.append("Duplicate dividend records need verification.")
    if any(rights for _, _, rights in capital):
        notes.append("Rights issues in the adjustment period need verification.")

    payments = []
    for day, reported in sorted(dividends):
        factor = math.prod(factor for split_day, factor, _ in capital if split_day > day)
        amount = reported / factor
        if not math.isfinite(factor) or not math.isfinite(amount) or amount <= 0:
            notes.append("A split-adjusted dividend amount is invalid.")
            amount = None
        payments.append(Dividend(ex_date=day.isoformat(), reported_amount=reported, amount=amount))
    status = "unresolved" if notes else "provisional" if payments else "no_events_reported"
    if notes:
        for payment in payments:
            payment.amount = None
    return (
        DividendHistory(
            start=start.isoformat(), end=end.isoformat(), status=status, payments=payments
        ),
        [
            CapitalAction(date=day.isoformat(), bonus_factor=factor, rights_pct=rights)
            for day, factor, rights in sorted(capital, key=lambda row: row[0])
        ],
        list(dict.fromkeys(notes)),
    )


async def _handler(req: CorporateActionsRequest) -> Result:
    tickers = [bist.bist_ticker(symbol) for symbol in req.symbols]
    if None in tickers or len(set(tickers)) != len(tickers):
        raise ToolError("Use distinct qualified BIST symbols such as XIST:THYAO or THYAO.IS.")
    through = dt.datetime.now(bist.istanbul()).date()
    if req.end > through:
        raise ToolError("The corporate-action window must end on or before today in Istanbul.")
    indices = await bist.run("BIST", "index catalog", bist.index_symbols)
    if set(tickers) & indices:
        raise ToolError("Request corporate actions for BIST equities. Remove any index symbols.")

    results = await asyncio.gather(
        *(fetch_corporate_actions(ticker, precise=True) for ticker in tickers),
        return_exceptions=True,
    )
    histories = {}
    capital_actions = {}
    coverage = {}
    notes = [
        "Provider-reported ex-dates and gross payouts are provisional. Verify coverage and "
        "payment status with KAP. An empty history does not establish a zero payout.",
        "Amounts use bonus adjustments through the fetch date. Use split-adjusted TRY closes "
        "on the same share basis. Repurchases are available separately through KAP disclosures.",
    ]
    for ticker, result in zip(tickers, results, strict=True):
        symbol = f"XIST:{ticker}"
        if isinstance(result, ToolError):
            history = DividendHistory(
                start=req.start.isoformat(),
                end=req.end.isoformat(),
                status="unavailable",
                payments=[],
            )
            capital, issues = [], [str(result)]
        elif isinstance(result, BaseException):
            raise result
        else:
            rows, issues = result
            history, capital, issues = _normalize(rows, issues, req.start, req.end, through)
        histories[symbol] = history
        capital_actions[symbol] = capital
        coverage[symbol] = Coverage(
            status=history.status, dividends=len(history.payments), capital_actions=len(capital)
        )
        notes.extend(f"{symbol}: {issue}" for issue in issues)

    out = CorporateActionsOutput(
        start=req.start.isoformat(),
        end=req.end.isoformat(),
        adjustment_through=through.isoformat(),
        coverage=coverage,
        notes=notes,
        dividends=histories,
        capital_actions=capital_actions,
    )
    return Result(
        out, Provenance(source=_SOURCE, subject=", ".join(histories), as_of=through.isoformat())
    )


SPEC = ToolSpec(
    name="data_market_bist_corporate_actions",
    display_name="data.market.bist_corporate_actions",
    result_kind="data",
    tier="deferred",
    description=(
        "Dated dividends and capital actions for up to 20 qualified BIST equities. "
        "Chain dividends into compute.portfolio.backtest for a provisional estimate. "
        "Check coverage and unresolved events before reporting results."
    ),
    request_schema=CorporateActionsRequest,
    handler=_handler,
    output=CorporateActionsOutput,
    tags=("BIST", "corporate-actions", "dividends", "splits"),
)
