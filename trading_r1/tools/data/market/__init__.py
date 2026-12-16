# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Market-data tools for BIST equities, indices, TRY FX, KAP disclosures, and Foreks news."""

from trading_r1.tools.data.market import (
    aligned_prices,
    bist_corporate_actions,
    bist_data,
    bist_screen,
    bist_sectors,
    foreks_news,
    news,
    prices,
    quotes,
    symbol_search,
    wiki,
)

MARKET_DATA_SPECS = [
    prices.SPEC,
    symbol_search.SPEC,
    aligned_prices.SPEC,
    quotes.SPEC,
    news.SPEC,
    foreks_news.SPEC,
    bist_data.SPEC,
    bist_corporate_actions.SPEC,
    bist_screen.SPEC,
    bist_sectors.SPEC,
]

__all__ = [
    "MARKET_DATA_SPECS",
    "aligned_prices",
    "bist_corporate_actions",
    "bist_data",
    "bist_screen",
    "bist_sectors",
    "foreks_news",
    "news",
    "prices",
    "quotes",
    "symbol_search",
    "wiki",
]
