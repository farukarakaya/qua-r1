# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Compute historical portfolio paths from dated prices, cash and dividends."""

from __future__ import annotations

import datetime as dt
import math
import statistics
from bisect import bisect_left, bisect_right
from collections import defaultdict
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from trading_r1.contract.spec import Output, Provenance, Result, ToolError, ToolSpec, hint
from trading_r1.contract.units import Code, Count, Day, Fraction, Price, Text
from trading_r1.tools.compute.risk.drawdown import DrawdownRequest, compute_drawdown
from trading_r1.tools.compute.series import MAX_SERIES_LEN, Prices, pct_returns

_DAYS_PER_YEAR = 365.25
_TOTAL_BASES = {"split_dividend_adjusted", "total_return"}
_PRICE_BASES = {"quoted", "split_adjusted"}
_DAY_LIST = Annotated[list[dt.date], Field(min_length=2, max_length=MAX_SERIES_LEN)]
_WEIGHT = Annotated[float, Field(gt=0, le=1, allow_inf_nan=False)]
_Currency = Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
Rebalance = Literal["each_session", "month_end", "buy_and_hold"]
DividendStatus = Literal[
    "verified", "provisional", "no_events_reported", "unresolved", "unavailable"
]


class Window(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start: dt.date
    end: dt.date

    @model_validator(mode="after")
    def _date_order(self) -> Window:
        if self.end <= self.start:
            raise ValueError("window end must be after start")
        return self


class PriceMetadata(BaseModel):
    # Keep only the fields used from aligned_prices.per_symbol.
    price_basis: str
    currency: str | None = None


class Dividend(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ex_date: dt.date
    amount: float | None = Field(ge=0, allow_inf_nan=False)
    reported_amount: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class DividendHistory(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start: dt.date
    end: dt.date
    status: DividendStatus
    payments: list[Dividend]

    @model_validator(mode="after")
    def _coverage(self) -> DividendHistory:
        if self.start > self.end or any(
            not self.start <= p.ex_date <= self.end for p in self.payments
        ):
            raise ValueError("dividend payments must fall within the stated coverage")
        if self.status == "provisional" and not self.payments:
            raise ValueError("use verified status for a confirmed zero-payout window")
        return self


class BacktestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    dates: _DAY_LIST = Field(description="Aligned daily dates. Chain aligned_prices.dates.")
    prices: dict[str, Prices] = Field(description="Chain aligned_prices.series.")
    price_metadata: dict[str, PriceMetadata] = Field(
        description="Chain aligned_prices.per_symbol. Use price_basis=total_return for a "
        "separately verified total-return index."
    )
    calendar_dates: _DAY_LIST = Field(
        description="Expected daily sessions across all windows, before basket alignment. "
        "Use an independent calendar or a separate daily benchmark history."
    )
    windows: list[Window] = Field(min_length=1)
    weights: dict[str, _WEIGHT] = Field(
        min_length=1, max_length=20, description="Positive weights as fractions of total NAV."
    )
    cash_weight: float = Field(ge=0, lt=1)
    cash_rate_annual: float | None = Field(
        default=None, gt=-1, description="Effective annual cash rate in reporting currency."
    )
    rebalance: Rebalance
    periods_per_year: float = Field(ge=1, le=366, description="Daily sessions per year.")
    price_currency: _Currency
    reporting_currency: _Currency
    fx_symbol: str | None = Field(
        default=None, description="Price currency per unit of reporting currency, e.g. USDTRY=X."
    )
    price_benchmark: str | None = Field(default=None, description="Price index key in prices.")
    total_return_benchmark: str | None = Field(
        default=None, description="Verified total-return index or adjusted series key in prices."
    )
    dividends: dict[str, DividendHistory] | None = Field(
        default=None,
        description="Chain bist_corporate_actions.dividends or supply verified coverage and "
        "gross ex-date amounts per share on the same split-adjusted basis as prices. "
        "For verified zero payouts, supply a verified history with empty payments.",
    )
    accept_provisional_dividends: bool = False

    @model_validator(mode="after")
    def _check_inputs(self) -> BacktestRequest:
        for name in ("dates", "calendar_dates"):
            dates = getattr(self, name)
            if any(left >= right for left, right in zip(dates, dates[1:], strict=False)):
                raise ValueError(f"{name} must be strictly increasing")
        if not math.isclose(
            math.fsum((*self.weights.values(), self.cash_weight)), 1, rel_tol=0, abs_tol=1e-9
        ):
            raise ValueError("holding weights plus cash_weight must sum to 1")
        if self.cash_weight and self.cash_rate_annual is None:
            raise ValueError("cash_rate_annual is required with positive cash_weight")
        if (self.price_currency != self.reporting_currency) != (self.fx_symbol is not None):
            raise ValueError("provide fx_symbol exactly when converting currency")
        auxiliary = [
            symbol
            for symbol in (self.fx_symbol, self.price_benchmark, self.total_return_benchmark)
            if symbol is not None
        ]
        if len(set(auxiliary)) != len(auxiliary) or set(auxiliary) & self.weights.keys():
            raise ValueError(
                "FX and benchmark symbols must be distinct from each other and holdings"
            )
        symbols = set(self.weights) | set(auxiliary)
        if symbols - self.prices.keys():
            raise ValueError("prices must contain all holdings, FX and benchmark symbols")
        if any(len(self.prices[symbol]) != len(self.dates) for symbol in symbols):
            raise ValueError("each used price series must match dates in length")
        for symbol in symbols - {self.fx_symbol}:
            metadata = self.price_metadata.get(symbol)
            bases = _TOTAL_BASES if symbol == self.total_return_benchmark else _PRICE_BASES
            if metadata is None or metadata.price_basis not in bases:
                raise ValueError(f"{symbol} needs price_metadata on its requested return basis")
            if metadata.currency is not None and metadata.currency != self.price_currency:
                raise ValueError(f"{symbol} must be quoted in {self.price_currency}")
        return self


class Metrics(Output):
    name: Code
    kind: Code
    basis: Code
    cumulative_return: Fraction
    cagr: Fraction = None
    annualized_volatility: Fraction = None
    max_drawdown: Fraction = None
    peak_date: Day = None
    trough_date: Day = None
    excess_return: Fraction = None
    excess_cagr: Fraction = None


class WindowResult(Output):
    requested_start: Day
    requested_end: Day
    start: Day = None
    end: Day = None
    sessions: Count
    missing_sessions: Count
    notes: list[Text]
    results: Annotated[list[Metrics], hint(rows=44)]
    missing_dates: Annotated[list[Day], hint(hidden=True)]
    dates: Annotated[list[Day], hint(hidden=True)]
    paths: Annotated[dict[str, dict[str, list[Price]]], hint(hidden=True)]


class BacktestOutput(Output):
    currency: Code
    rebalance: Code
    cash_weight: Fraction
    cash_rate_annual: Fraction
    method: Text
    windows: list[WindowResult]


def _normalized_path(prices: list[float], fx: list[float]) -> list[float]:
    return [(p / prices[0]) * (fx[0] / f) for p, f in zip(prices, fx, strict=True)]


def _total_path(
    prices: list[float], fx: list[float], dates: list[dt.date], dividends: dict[dt.date, float]
) -> list[float]:
    path = [1.0]
    for i, day in enumerate(dates[1:], start=1):
        gross_return = ((prices[i] + dividends.get(day, 0)) / prices[i - 1]) * (fx[i - 1] / fx[i])
        path.append(path[-1] * gross_return)
    return path


def _portfolio(
    paths: dict[str, list[float]], dates: list[dt.date], req: BacktestRequest
) -> list[float]:
    values = dict(req.weights)
    cash = req.cash_weight
    cash_log_rate = math.log1p(req.cash_rate_annual or 0) if cash else 0.0
    path = [1.0]
    for i, day in enumerate(dates[1:], start=1):
        for symbol, levels in paths.items():
            values[symbol] *= levels[i] / levels[i - 1]
        elapsed = (day - dates[i - 1]).days
        cash *= math.exp(cash_log_rate * elapsed / _DAYS_PER_YEAR)
        nav = math.fsum((*values.values(), cash))
        path.append(nav)
        if i == len(dates) - 1:
            break
        if req.rebalance == "each_session" or (
            req.rebalance == "month_end" and day.month != dates[i + 1].month
        ):
            values = {symbol: nav * weight for symbol, weight in req.weights.items()}
            cash = nav * req.cash_weight
    return path


def _metrics(
    name: str,
    kind: str,
    basis: str,
    path: list[float],
    dates: list[dt.date],
    periods_per_year: float,
    *,
    endpoints_only: bool = False,
) -> Metrics:
    if any(not math.isfinite(level) or level <= 0 for level in path):
        raise ToolError(f"{name} produced an invalid wealth path. Check price and payout inputs.")
    elapsed = (dates[-1] - dates[0]).days
    # A February 29 start has its next anniversary on February 28.
    start, end = dates[0], dates[-1]
    total = path[-1] / path[0]
    cagr = None
    if (end.year, end.month, end.day) >= (
        start.year + 1,
        start.month,
        min(start.day, 28) if start.month == 2 else start.day,
    ):
        cagr = math.expm1(math.log(total) * _DAYS_PER_YEAR / elapsed)
    result = Metrics(name=name, kind=kind, basis=basis, cumulative_return=total - 1, cagr=cagr)
    if endpoints_only:
        return result
    returns = pct_returns(path)
    if any(not math.isfinite(value) for value in returns):
        raise ToolError(f"{name} produced a non-finite daily return.")
    if len(returns) >= 2:
        result.annualized_volatility = statistics.stdev(returns) * math.sqrt(periods_per_year)
    drawdown = compute_drawdown(
        DrawdownRequest(closes=path, dates=[day.isoformat() for day in dates], limit=1)
    )
    result.max_drawdown = drawdown["max_drawdown"]
    if episode := drawdown["max_drawdown_episode"]:
        result.peak_date = episode["peak_date"]
        result.trough_date = episode["trough_date"]
    return result


def _payments(
    req: BacktestRequest, symbol: str, dates: list[dt.date], sessions: set[dt.date]
) -> tuple[dict[dt.date, float] | None, bool, str | None]:
    history = req.dividends.get(symbol)
    if history is None or history.start > dates[0] or history.end < dates[-1]:
        return None, False, "dividend coverage does not span the window"
    provisional = history.status == "provisional"
    if history.status != "verified" and not (provisional and req.accept_provisional_dividends):
        return None, False, f"dividend coverage is {history.status}"
    if req.price_metadata[symbol].price_basis != "split_adjusted":
        return None, False, "dividends require split-adjusted prices on the same share basis"
    payments = defaultdict(float)
    for payment in history.payments:
        if dates[0] < payment.ex_date <= dates[-1]:
            if payment.amount is None or payment.ex_date not in sessions:
                return None, False, f"unresolved dividend or missing close on {payment.ex_date}"
            payments[payment.ex_date] += payment.amount
    return dict(payments), provisional, None


def _window(req: BacktestRequest, window: Window, positions: dict[dt.date, int]) -> WindowResult:
    left = bisect_left(req.calendar_dates, window.start)
    right = bisect_right(req.calendar_dates, window.end)
    dates = req.calendar_dates[left:right]
    missing = [day for day in dates if day not in positions]
    out = WindowResult(
        requested_start=window.start.isoformat(),
        requested_end=window.end.isoformat(),
        start=dates[0].isoformat() if dates else None,
        end=dates[-1].isoformat() if dates else None,
        sessions=len(dates),
        missing_sessions=len(missing),
        missing_dates=[day.isoformat() for day in missing],
        dates=[],
        notes=[],
        paths={},
        results=[],
    )
    if window.start < req.calendar_dates[0] or window.end > req.calendar_dates[-1]:
        out.notes.append("Check the requested bounds against the observed calendar coverage.")
    if len(dates) < 2:
        out.notes.append("The calendar contains fewer than two sessions in this window.")
        return out
    if dates[0] not in positions or dates[-1] not in positions:
        out.notes.append("A required endpoint is missing. Results are withheld for this window.")
        return out
    if missing:
        preview = ", ".join(day.isoformat() for day in missing[:3])
        out.notes.append(
            f"Missing sessions include {preview}. Portfolio, total-return and risk results "
            "are withheld for this window."
        )
        dates = [dates[0], dates[-1]]
    out.dates = [day.isoformat() for day in dates]
    indices = [positions[day] for day in dates]
    fx = [req.prices[req.fx_symbol][i] for i in indices] if req.fx_symbol else [1.0] * len(dates)
    sessions = set(dates)
    price_paths = {}
    total_paths = {}
    provisional = False
    for symbol in req.weights:
        closes = [req.prices[symbol][i] for i in indices]
        price = _normalized_path(closes, fx)
        out.results.append(
            _metrics(
                symbol,
                "holding",
                "price",
                price,
                dates,
                req.periods_per_year,
                endpoints_only=bool(missing),
            )
        )
        price_paths[symbol] = price
        if missing or req.dividends is None:
            continue
        payments, estimated, issue = _payments(req, symbol, dates, sessions)
        if issue:
            out.notes.append(f"{symbol}: {issue}.")
            continue
        total = _total_path(closes, fx, dates, payments)
        total_paths[symbol] = total
        provisional |= estimated
        basis = "provisional_total" if estimated else "total"
        out.results.append(_metrics(symbol, "holding", basis, total, dates, req.periods_per_year))
    out.paths["holding_price"] = price_paths
    if missing:
        return out
    if total_paths:
        out.paths["holding_total"] = total_paths
    price_portfolio = _portfolio(price_paths, dates, req)
    out.paths["portfolio"] = {"price": price_portfolio}
    price_result = _metrics(
        "Portfolio", "portfolio", "price", price_portfolio, dates, req.periods_per_year
    )
    portfolio_results = {"price": price_result}
    if total_paths.keys() == price_paths.keys():
        total_portfolio = _portfolio(total_paths, dates, req)
        out.paths["portfolio"]["total"] = total_portfolio
        basis = "provisional_total" if provisional else "total"
        portfolio_results["total"] = _metrics(
            "Portfolio", "portfolio", basis, total_portfolio, dates, req.periods_per_year
        )
    elif req.dividends is not None:
        out.notes.append("Portfolio total return requires usable dividends for every holding.")
    out.results[0:0] = portfolio_results.values()

    for basis, symbol in (("price", req.price_benchmark), ("total", req.total_return_benchmark)):
        if symbol is None:
            continue
        index_path = _normalized_path([req.prices[symbol][i] for i in indices], fx)
        out.paths.setdefault("benchmark", {})[basis] = index_path
        benchmark = _metrics(symbol, "benchmark", basis, index_path, dates, req.periods_per_year)
        out.results.append(benchmark)
        if portfolio := portfolio_results.get(basis):
            portfolio.excess_return = portfolio.cumulative_return - benchmark.cumulative_return
            if portfolio.cagr is not None and benchmark.cagr is not None:
                portfolio.excess_cagr = portfolio.cagr - benchmark.cagr
    if "total" in portfolio_results and req.total_return_benchmark is None:
        out.notes.append("Total-return excess performance requires a total-return benchmark.")
    return out


async def _handler(req: BacktestRequest) -> Result:
    positions = {day: i for i, day in enumerate(req.dates)}
    try:
        windows = [_window(req, window, positions) for window in req.windows]
    except (OverflowError, ZeroDivisionError) as exc:
        raise ToolError("Backtest arithmetic exceeded valid bounds. Check the inputs.") from exc
    return Result(
        BacktestOutput(
            currency=req.reporting_currency,
            rebalance=req.rebalance,
            cash_weight=req.cash_weight,
            cash_rate_annual=req.cash_rate_annual,
            method="Gross of tax and trading costs. Cash accrues at the supplied annual rate. "
            "Dividends are reinvested at the ex-date close. Rebalances are at the close.",
            windows=windows,
        ),
        Provenance(method="Historical simulation on dated daily closes"),
    )


SPEC = ToolSpec(
    name="compute_portfolio_backtest",
    display_name="compute.portfolio.backtest",
    result_kind="compute",
    tier="deferred",
    description=(
        "Backtest a long-only portfolio on aligned daily closes in one or more date windows. "
        "Accepts FX, cash, rebalancing, dated cash dividends and matched price or total-return "
        "benchmarks. Returns gross returns and dated drawdowns without expanding the wealth paths."
    ),
    request_schema=BacktestRequest,
    handler=_handler,
    output=BacktestOutput,
    tags=("compute", "portfolio", "backtest", "dividends", "drawdown"),
)
