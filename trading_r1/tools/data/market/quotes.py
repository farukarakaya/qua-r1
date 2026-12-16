# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""data.market.quotes: current quotes for BIST stocks, indices, and TRY FX pairs."""

from __future__ import annotations

import asyncio
import datetime as dt
import math
from contextlib import suppress
from typing import Any

from pydantic import BaseModel, Field

from trading_r1.contract.spec import Output, Provenance, Result, ToolError, ToolSpec
from trading_r1.contract.units import Code, Count, Day, Percent, Price, Text
from trading_r1.tools.data import bist
from trading_r1.tools.data.common import is_num, provenance

_MAX_SYMBOLS = 50
_DESCRIPTION = (
    "Current quotes for up to 50 BIST stocks/indices (XIST:THYAO, THYAO.IS, XIST:XU100) and "
    "TRY FX pairs (USDTRY=X, EURTRY=X) via borsapy: last price, day change, previous close, "
    "day range, volume, currency, and quote timestamp."
)


class MarketQuotesRequest(BaseModel):
    """Input for the batch-quote tool."""

    symbols: list[str] = Field(
        ...,
        min_length=1,
        max_length=_MAX_SYMBOLS,
        description="Symbols to quote, e.g. ['XIST:THYAO', 'XIST:XU100', 'USDTRY=X'].",
    )


class Quote(BaseModel):
    price: Price
    change: Price = None
    change_pct: Percent = None
    previous_close: Price = None
    day_high: Price = None
    day_low: Price = None
    volume: Count = None
    high_52w: Price = None
    low_52w: Price = None
    currency: Code = None
    market_state: Code = None
    as_of: Day = None
    session_date: Day = None


class MarketQuotesOutput(Output):
    """One quote per symbol, in the order asked; `left_out` names each symbol with no quote."""

    quotes: dict[str, Quote]
    left_out: dict[str, Text] = {}
    notes: list[Text] = []


def _bist_quote(bp: Any, ticker: str) -> Quote | None:
    is_index = ticker in bist.index_symbols(bp)
    info = (bp.Index(ticker) if is_index else bp.Ticker(ticker)).info
    last = info.get("last")
    if not is_num(last) or not math.isfinite(last) or last <= 0:
        return None
    as_of = None
    stamp = info.get("timestamp")
    if is_num(stamp) and stamp > 0:
        with suppress(OSError, OverflowError, ValueError):
            as_of = dt.datetime.fromtimestamp(stamp, dt.UTC).isoformat().replace("+00:00", "Z")
    return Quote(
        price=last,
        change=info.get("change"),
        change_pct=info.get("change_percent"),
        previous_close=info.get("prev_close"),
        day_high=info.get("high"),
        day_low=info.get("low"),
        volume=info.get("volume"),
        currency=info.get("currency") or (None if is_index else "TRY"),
        as_of=as_of,
    )


def _bist_fx_quote(bp: Any, base: str) -> Quote | None:
    info = bp.FX(base).current
    if not isinstance(info, dict):
        return None
    last = info.get("last")
    if not is_num(last) or not math.isfinite(last) or last <= 0:
        return None
    as_of = None
    stamp = info.get("update_time")
    if isinstance(stamp, dt.datetime):
        zone = stamp.tzinfo or bist.istanbul()
        as_of = stamp.replace(tzinfo=zone).astimezone(dt.UTC).isoformat().replace("+00:00", "Z")
    elif isinstance(stamp, str) and stamp.strip():
        as_of = stamp.strip()
    return Quote(
        price=last,
        day_high=info.get("high"),
        day_low=info.get("low"),
        currency="TRY",
        as_of=as_of,
    )


async def _handler(req: MarketQuotesRequest) -> Result:
    asked: dict[str, list[str]] = {}
    labels: dict[str, str] = {}
    tickers: dict[str, str] = {}
    fx_bases: dict[str, str] = {}
    left_out: dict[str, str] = {}
    for symbol in req.symbols:
        try:
            if ticker := bist.bist_ticker(symbol):
                label = f"XIST:{ticker}"
                key = f"security:{label}"
                tickers[key] = ticker
            elif base := bist.try_fx_base(symbol):
                label = f"{base}TRY"
                key = f"fx:{label}"
                fx_bases[key] = base
            else:
                left_out[symbol] = (
                    "Unsupported symbol: use a BIST ticker (XIST:THYAO or THYAO.IS) "
                    "or a TRY FX pair (USDTRY=X)."
                )
                continue
        except ToolError as err:
            left_out[symbol] = str(err)
            continue
        if symbol not in asked.setdefault(key, []):
            asked[key].append(symbol)
        labels.setdefault(key, label)
    if not asked:
        raise ToolError("no symbol could be quoted: " + "; ".join(left_out.values()))

    local_calls = [
        *(
            (key, bist.run(labels[key], "quote", lambda bp, t=ticker: _bist_quote(bp, t)))
            for key, ticker in tickers.items()
        ),
        *(
            (key, bist.run(labels[key], "FX quote", lambda bp, b=base: _bist_fx_quote(bp, b)))
            for key, base in fx_bases.items()
        ),
    ]
    native = dict(
        zip(
            (key for key, _ in local_calls),
            await asyncio.gather(*(call for _, call in local_calls), return_exceptions=True),
            strict=True,
        )
    )
    quotes: dict[str, Quote] = {}
    sources: dict[str, None] = {}
    dates: list[str] = []
    for key, spellings in asked.items():
        quote = native[key]
        why = None
        if isinstance(quote, ToolError):
            why, quote = str(quote), None
        elif isinstance(quote, BaseException):
            raise quote
        source = bist.FX_SOURCE if key in fx_bases else bist.SOURCE
        if quote is not None:
            label = labels[key] if labels[key] not in quotes else key
            quotes[label] = quote
            sources[source] = None
            if day := quote.session_date or quote.as_of:
                dates.append(day[:10])
        else:
            left_out.update({symbol: why or "no price right now" for symbol in spellings})
    if not quotes:
        raise ToolError("no quotes available: " + "; ".join(left_out.values()))
    return Result(
        MarketQuotesOutput(quotes=quotes, left_out=left_out),
        Provenance(
            **provenance(
                subject=", ".join(quotes),
                view="quotes",
                as_of=max(dates, default=None),
                source=" + ".join(sources),
            )
        ),
    )


SPEC = ToolSpec(
    name="data_market_quotes",
    display_name="data.market.quotes",
    result_kind="data",
    tier="deferred",
    description=_DESCRIPTION,
    request_schema=MarketQuotesRequest,
    handler=_handler,
    output=MarketQuotesOutput,
    tags=("market", "quotes", "watchlist", "portfolio", "prices", "bist", "data"),
)
