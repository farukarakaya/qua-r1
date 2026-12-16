# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Shared OHLCV pricing engine for BIST equities, BIST indices, and TRY FX pairs."""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from typing import Annotated, Any

from pydantic import BaseModel, Field, field_validator, model_validator

from trading_r1.contract.spec import Provenance, Result, Series, ToolError, hint
from trading_r1.contract.units import Code, Count, Day, Fraction, Number, Price, Text
from trading_r1.tools.compute.risk.volatility import realized_vol
from trading_r1.tools.compute.series import pct_returns
from trading_r1.tools.compute.technical.indicators import Cross, last_cross, sma_last
from trading_r1.tools.data import bist
from trading_r1.tools.data.common import is_num, months_back, provenance
from trading_r1.tools.data.symbols import Instrument

PRESET_PERIODS = ("1d", "5d", "1mo", "3mo", "6mo", "1y", "2y", "5y", "10y", "ytd", "max")
_LOOKBACK = re.compile(r"^(\d{1,3})(d|w|mo|y)$")
_MAX_LOOKBACK_YEARS = 50
_UNITS_PER_YEAR = {"d": 252, "w": 52, "mo": 12, "y": 1}
INTERVALS = ("1d", "1wk", "1mo")
_WEEKS_PER_YEAR = 52
_MONTHS_PER_YEAR = 12


@dataclass(frozen=True)
class AssetClass:
    """Annualization calendar for an instrument kind."""

    label: str
    trading_days: float
    kinds: frozenset[str]

    def bars_per_year(self, interval: str) -> float:
        return {"1d": self.trading_days, "1wk": _WEEKS_PER_YEAR, "1mo": _MONTHS_PER_YEAR}[interval]


EQUITY = AssetClass("equity", 252, frozenset({"security", "index"}))
FX = AssetClass("FX pair", 260, frozenset({"fx"}))
ASSET_CLASSES = (EQUITY, FX)


def asset_class_for(kind: str | None) -> AssetClass | None:
    return next((c for c in ASSET_CLASSES if kind in c.kinds), None)


@dataclass(frozen=True)
class Bars:
    """Fetched OHLCV history with instrument metadata and price basis."""

    rows: list[dict[str, Any]]
    instrument: Instrument | None = None
    currency: str | None = None
    instrument_type: str | None = None
    price_basis: str = "quoted"
    source: str = bist.SOURCE
    requested_start: str | None = None
    requested_sessions: int | None = None
    requested_end: str | None = None
    limits: tuple[str, ...] = ()


def validate_period(v: str) -> str:
    v = re.sub(r"^(\d+)m$", r"\1mo", v.strip().lower())
    if v in PRESET_PERIODS:
        return v
    match = _LOOKBACK.match(v)
    years = int(match.group(1)) / _UNITS_PER_YEAR[match.group(2)] if match else 0
    if not 0 < years <= _MAX_LOOKBACK_YEARS:
        raise ValueError(
            f"period must be one of {PRESET_PERIODS} or a lookback like '10d', '18mo' or '3y'"
        )
    return v


class PriceWindow(BaseModel):
    """Window and bar interval shared by price tools."""

    period: str = Field(
        "1y",
        description="Window: a preset (1d, 5d, 1mo ... 10y, ytd, max) or a lookback: '2w', '18mo', "
        "'3y', or '10d' (last 10 sessions). Counts back from `end`, or from today.",
    )
    start: dt.date | None = Field(
        None, description="First date of the window (overrides period), e.g. 2020-03-01."
    )
    end: dt.date | None = Field(
        None, description="Last date of the window, e.g. 2020-03-31 (default: latest bar)."
    )
    interval: str = Field("1d", description="Bar interval: 1d (default), 1wk, or 1mo.")

    @field_validator("period")
    @classmethod
    def _period(cls, v: str) -> str:
        return validate_period(v)

    @field_validator("interval")
    @classmethod
    def _interval(cls, v: str) -> str:
        if v not in INTERVALS:
            raise ValueError(f"interval must be one of {INTERVALS}")
        return v

    @model_validator(mode="after")
    def _window(self) -> PriceWindow:
        if self.start and self.end and self.start > self.end:
            raise ValueError(f"start {self.start} is after end {self.end}")
        return self


def _lookback(period: str) -> tuple[int | None, str | None]:
    if period in PRESET_PERIODS:
        return None, None
    count, unit = _LOOKBACK.match(period).groups()
    return int(count), unit


_SESSIONS_OF_PRESET = {"1d": 1, "5d": 5}
_PRESET_OFFSET = {
    "1mo": (1, "mo"),
    "3mo": (3, "mo"),
    "6mo": (6, "mo"),
    "1y": (1, "y"),
    "2y": (2, "y"),
    "5y": (5, "y"),
    "10y": (10, "y"),
}


def _day(today: Any) -> dt.date:
    if today is None:
        return dt.date.today()
    return today if isinstance(today, dt.date) else dt.date.fromisoformat(today)


def window_start(period: str, today: Any = None) -> str | None:
    today = _day(today)
    if period == "ytd":
        return today.replace(month=1, day=1).isoformat()
    preset = period in PRESET_PERIODS
    count, unit = _PRESET_OFFSET.get(period, (None, None)) if preset else _lookback(period)
    if unit in (None, "d"):
        return None
    if unit == "w":
        return (today - dt.timedelta(weeks=count)).isoformat()
    return months_back(today, count * (_MONTHS_PER_YEAR if unit == "y" else 1)).isoformat()


def window_sessions(period: str) -> int | None:
    if period in _SESSIONS_OF_PRESET:
        return _SESSIONS_OF_PRESET[period]
    count, unit = _lookback(period)
    return count if unit == "d" else None


def resample(
    rows: list[dict[str, Any]], interval: str, *, complete_extrema: bool = False
) -> list[dict[str, Any]]:
    """Group daily bars by ISO week or month, dated by each group's last session."""
    if interval == "1d":
        return rows

    def key(r: dict[str, Any]) -> tuple[int, int]:
        d = dt.date.fromisoformat(r["date"])
        return d.isocalendar()[:2] if interval == "1wk" else (d.year, d.month)

    groups: dict[tuple[int, int], list[dict[str, Any]]] = {}
    for r in rows:
        groups.setdefault(key(r), []).append(r)
    out = []
    for g in groups.values():
        volumes = [r["volume"] for r in g]
        highs = [r["high"] for r in g if is_num(r["high"])]
        lows = [r["low"] for r in g if is_num(r["low"])]
        out.append(
            {
                "date": g[-1]["date"],
                "open": g[0]["open"],
                "high": max(highs, default=None)
                if not complete_extrema or len(highs) == len(g)
                else None,
                "low": min(lows, default=None)
                if not complete_extrema or len(lows) == len(g)
                else None,
                "close": g[-1]["close"],
                "volume": sum(volumes) if all(is_num(v) for v in volumes) else None,
            }
        )
    return out


async def _bist_bars(
    ticker: str, period: str, interval: str, start: dt.date | None, end: dt.date | None
) -> Bars:
    if interval not in INTERVALS:
        raise ToolError("BIST history supports daily, weekly, and monthly intervals.")
    today = dt.datetime.now(bist.istanbul()).date()
    last = min(end or today, today - dt.timedelta(days=1))
    floor = today - dt.timedelta(days=bist.MAX_LOOKBACK_DAYS - 1)
    first = start.isoformat() if start else window_start(period, end or today)
    sessions = None if start else window_sessions(period)
    earliest = dt.date.fromisoformat(first) if first else floor
    if sessions and last >= floor:
        earliest = last - dt.timedelta(days=sessions * 2 + 14)
    if last < max(earliest, floor):
        raise ToolError("No completed BIST sessions in the requested history window.")
    rows, is_index = await bist.fetch_daily(ticker, max(earliest, floor), last)
    if not rows:
        raise ToolError(f"No {bist.SOURCE} bars for XIST:{ticker} in the requested window.")
    notes: list[str] = []
    if earliest < floor or (not first and not sessions):
        notes.append(f"BIST history requests are limited to dates on or after {floor}.")
    if sessions:
        rows = rows[-sessions:]
        if len(rows) < sessions:
            notes.append(f"Only {len(rows)} of the requested {sessions} BIST sessions returned.")
    label = f"XIST:{ticker}"
    return Bars(
        resample(rows, interval),
        Instrument("security", f"security:{label}", label),
        currency=None if is_index else "TRY",
        instrument_type="index" if is_index else None,
        price_basis="quoted" if is_index else "split_adjusted",
        source=bist.SOURCE,
        requested_start=first,
        requested_end=last.isoformat() if end and end < today else None,
        limits=tuple(notes),
    )


async def _bist_fx_bars(
    base: str, period: str, interval: str, start: dt.date | None, end: dt.date | None
) -> Bars:
    if interval not in INTERVALS:
        raise ToolError("TRY FX history supports daily, weekly, and monthly intervals.")
    today = dt.datetime.now(bist.istanbul()).date()
    last = min(end or today, today)
    floor = today - dt.timedelta(days=bist.MAX_LOOKBACK_DAYS - 1)
    first = start.isoformat() if start else window_start(period, last)
    sessions = None if start else window_sessions(period)
    earliest = dt.date.fromisoformat(first) if first else floor
    if sessions and last >= floor:
        earliest = last - dt.timedelta(days=sessions * 2 + 14)
    if last < max(earliest, floor):
        raise ToolError("No FX sessions in the requested history window.")
    rows, close_only = await bist.fetch_fx_daily(base, max(earliest, floor), last)
    if not rows:
        raise ToolError(f"No usable {bist.FX_SOURCE} bars for {base}TRY in the requested window.")
    notes: list[str] = []
    if earliest < floor or (not first and not sessions):
        notes.append(f"TRY FX history requests are limited to dates on or after {floor}.")
    if sessions:
        rows = rows[-sessions:]
        if len(rows) < sessions:
            notes.append(f"Only {len(rows)} of the requested {sessions} FX sessions returned.")
    pair = f"{base}TRY"
    if close_only:
        close_only = [date for date in close_only if date >= rows[0]["date"]]
        if close_only:
            sample = ", ".join(close_only[:4]) + (", ..." if len(close_only) > 4 else "")
            notes.append(
                f"{pair} kept FX closes for {len(close_only)} bar(s) without usable "
                f"open/high/low data: {sample}."
            )
    return Bars(
        resample(rows, interval, complete_extrema=True),
        Instrument("fx", f"fx:{pair}", pair),
        currency="TRY",
        price_basis="quoted",
        source=bist.FX_SOURCE,
        requested_start=first,
        requested_end=last.isoformat() if end and end < today else None,
        limits=tuple(notes),
    )


async def fetch_bars(
    symbol: str,
    period: str,
    interval: str,
    start: dt.date | None = None,
    end: dt.date | None = None,
) -> Bars:
    """Fetch OHLCV bars for a BIST equity/index (`XIST:THYAO`, `THYAO.IS`) or TRY FX pair."""
    if ticker := bist.bist_ticker(symbol):
        return await _bist_bars(ticker, period, interval, start, end)
    if base := bist.try_fx_base(symbol):
        return await _bist_fx_bars(base, period, interval, start, end)
    raise ToolError(
        f"Unsupported symbol '{symbol}'. Supply a BIST symbol (e.g. XIST:THYAO or THYAO.IS) "
        "or a TRY FX pair (e.g. USDTRY=X or EURTRY=X)."
    )


class Bar(BaseModel):
    date: Day
    open: Price
    high: Price
    low: Price
    close: Price
    volume: Count


class RealizedVol(BaseModel):
    per_bar: Fraction
    annualized: Fraction
    periods_per_year: Number


_TRAILING = (("1d", None), ("1w", 0), ("1m", 1), ("3m", 3), ("6m", 6), ("1y", 12))


class Trailing(BaseModel):
    window: Code
    from_date: Day
    ret: Fraction


def trailing_returns(dates: list[str], closes: list[float]) -> list[Trailing]:
    last = dt.date.fromisoformat(dates[-1][:10])
    days = [d[:10] for d in dates]
    out: list[Trailing] = []
    for name, months in _TRAILING:
        if months is None:
            i = len(closes) - 2
        else:
            target = last - dt.timedelta(days=7) if months == 0 else months_back(last, months)
            if days[0] > target.isoformat():
                continue
            i = max(k for k, d in enumerate(days) if d <= target.isoformat())
        if i >= 0 and closes[i]:
            out.append(Trailing(window=name, from_date=dates[i], ret=closes[-1] / closes[i] - 1))
    return out


class PriceOutput(Series):
    ticker: Code
    key: Code = None
    asset_class: Code
    instrument_type: Code = None
    currency: Code = None
    price_basis: Code
    notes: list[Text] = []
    n_bars: Count
    start_date: Day
    start: Price
    current: Price
    period_return: dict[str, Fraction]
    trailing: list[Trailing] = []
    high: Price
    high_date: Day
    low: Price
    low_date: Day
    sma: dict[str, Price]
    last_cross: Cross | None = None
    realized_vol: RealizedVol
    periods_per_year: Number
    dates: list[Day]
    closes: list[Price]
    simple_returns: Annotated[list[Fraction], hint(hidden=True)]
    bars: Annotated[list[Bar], hint(hidden=True)]


def price_response(symbol: str, bars: Bars, interval: str, asset: AssetClass) -> Result:
    rows = bars.rows
    closes = [r["close"] for r in rows]
    bars_per_year = asset.bars_per_year(interval)
    per_bar, annualized = realized_vol(closes, bars_per_year)
    hi = max(range(len(closes)), key=closes.__getitem__)
    lo = min(range(len(closes)), key=closes.__getitem__)
    past = bars.requested_end is not None
    notes = [
        "Closes are split-adjusted only; returns exclude cash dividends."
        if bars.price_basis == "split_adjusted"
        else "Levels and returns use the quoted close."
    ]
    if past:
        notes.append(
            f"The window ends {rows[-1]['date']}: `current` and `trailing` are as of that bar."
        )
    if bars.instrument and bars.instrument.note:
        notes.append(bars.instrument.note)
    notes.extend(bars.limits)
    out = PriceOutput(
        ticker=symbol,
        key=bars.instrument.key if bars.instrument else None,
        asset_class=asset.label,
        instrument_type=bars.instrument_type,
        currency=bars.currency,
        price_basis=bars.price_basis,
        notes=notes,
        n_bars=len(rows),
        start_date=rows[0]["date"],
        start=closes[0],
        current=closes[-1],
        period_return={"price": closes[-1] / closes[0] - 1},
        trailing=trailing_returns([r["date"] for r in rows], closes),
        high=closes[hi],
        high_date=rows[hi]["date"],
        low=closes[lo],
        low_date=rows[lo]["date"],
        sma={str(w): sma_last(closes, w) for w in (20, 50, 200)},
        last_cross=last_cross(closes),
        realized_vol=RealizedVol(
            per_bar=per_bar, annualized=annualized, periods_per_year=bars_per_year
        ),
        periods_per_year=bars_per_year,
        dates=[r["date"] for r in rows],
        closes=closes,
        simple_returns=pct_returns(closes),
        bars=rows,
    )
    return Result(
        out, Provenance(**provenance(subject=symbol, as_of=rows[-1]["date"], source=bars.source))
    )
