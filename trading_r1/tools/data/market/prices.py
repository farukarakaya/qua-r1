# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""data.market.prices: OHLCV history and derived technicals for BIST and TRY FX."""

from __future__ import annotations

from pydantic import Field

from trading_r1.contract.spec import Result, ToolSpec
from trading_r1.tools.data.common import Symbol
from trading_r1.tools.data.pricing import (
    EQUITY,
    PriceOutput,
    PriceWindow,
    asset_class_for,
    fetch_bars,
    price_response,
)

_DESCRIPTION = (
    "OHLCV price history plus derived technicals for BIST stocks and indices (XIST:THYAO, "
    "THYAO.IS, XIST:XU100) and TRY FX pairs (USDTRY=X, EURTRY=X) via borsapy. Returns "
    "SMA(20/50/200) and last cross, realized volatility, trailing returns (1d, 1w, 1m, 3m, "
    "6m, 1y), closing range with dates, quote currency, and chain-ready `closes`, "
    "`simple_returns`, `dates`, and `periods_per_year`. BIST stocks are in TRY, daily/weekly/"
    "monthly only, adjusted for splits only (`period_return.price`, excluding cash dividends). "
    "Annualized by class: 252 trading days (BIST), 260 weekdays (TRY FX)."
)


class MarketPricesRequest(PriceWindow):
    """Input for the price history of one BIST or TRY FX instrument."""

    symbol: Symbol = Field(
        ...,
        description="BIST symbol (XIST:THYAO, THYAO.IS, XIST:XU100) or TRY FX pair (USDTRY=X).",
    )


async def _handler(req: MarketPricesRequest) -> Result:
    bars = await fetch_bars(req.symbol, req.period, req.interval, req.start, req.end)
    asset = asset_class_for(bars.instrument.kind if bars.instrument else None) or EQUITY
    return price_response(req.symbol, bars, req.interval, asset)


SPEC = ToolSpec(
    name="data_market_prices",
    display_name="data.market.prices",
    result_kind="data",
    tier="deferred",
    description=_DESCRIPTION,
    request_schema=MarketPricesRequest,
    handler=_handler,
    output=PriceOutput,
    tags=("market", "prices", "technical", "bist", "fx", "data"),
)
