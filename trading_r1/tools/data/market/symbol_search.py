# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""data.market.symbol_search: find BIST stock and index symbols by name or partial ticker."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, StringConstraints

from trading_r1.contract.spec import Output, Provenance, Result, ToolError, ToolSpec
from trading_r1.contract.units import Code
from trading_r1.tools.data import bist
from trading_r1.tools.data.common import provenance

_DESCRIPTION = (
    "Find BIST stock or index symbols by company name or partial ticker via borsapy. "
    "Accepts plain names/tickers as well as XIST: or .IS forms. asset_type 'any' (default) "
    "checks BIST stocks first and falls back to BIST indices; 'equity' or 'index' restricts "
    "to that class."
)
AssetType = Literal["any", "equity", "index"]


class SymbolSearchRequest(BaseModel):
    """Input for a BIST symbol search."""

    query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)] = (
        Field(..., description="Company name or partial BIST ticker.")
    )
    asset_type: AssetType = Field("any", description="'any', 'equity', or 'index'.")
    limit: int = Field(8, ge=1, le=20, description="Most matches to return.")


class Match(BaseModel):
    symbol: Code
    key: Code
    name: Code = None
    instrument_type: Code = None


class SymbolSearchOutput(Output):
    """Matching BIST symbols, best first."""

    query: Code
    asset_type: Code
    matches: list[Match]


def _clean_query(query: str) -> str:
    if query.upper().startswith("XIST:"):
        query = query[5:].strip()
    if ":" not in query and query.upper().endswith(".IS"):
        query = query[:-3].strip()
    return query


def _bist_matches(bp: Any, query: str, req: SymbolSearchRequest) -> tuple[list[Match], str]:
    def matches(rows: Any, code: str, name: str, kind: str) -> list[Match]:
        found: dict[str, Match] = {}
        for row in rows:
            if not row.get(code):
                continue
            try:
                ticker = bist.bist_ticker(f"XIST:{row[code]}")
            except ToolError:
                continue
            symbol = f"XIST:{ticker}"
            if symbol not in found:
                found[symbol] = Match(
                    symbol=symbol,
                    key=f"security:{symbol}",
                    name=row.get(name),
                    instrument_type=kind,
                )
            if len(found) >= req.limit:
                break
        return list(found.values())

    if req.asset_type != "index":
        rows = bp.search_companies(query).to_dict("records")
        stocks = matches(rows, "ticker", "name", "stock")
        if stocks or req.asset_type == "equity":
            return stocks, "KAP (via borsapy)"
    rows = bp.search(query, type="index", exchange="BIST", limit=req.limit, full_info=True)
    supported = bist.index_symbols(bp)
    indices = (
        row for row in rows if row.get("exchange") == "BIST" and row.get("symbol") in supported
    )
    return matches(indices, "symbol", "description", "index"), bist.SOURCE


async def _handler(req: SymbolSearchRequest) -> Result:
    query = _clean_query(req.query)
    if not query:
        raise ToolError("Give a BIST name or ticker, e.g. XIST:THYAO or THYAO.IS.")
    matches, source = await bist.run(
        req.query, "symbol search", lambda bp: _bist_matches(bp, query, req)
    )
    if not matches:
        raise ToolError(f"No BIST symbol matched '{req.query}': try a shorter name or ticker.")
    return Result(
        SymbolSearchOutput(query=req.query, asset_type=req.asset_type, matches=matches),
        Provenance(**provenance(subject=req.query, source=source)),
    )


SPEC = ToolSpec(
    name="data_market_symbol_search",
    display_name="data.market.symbol_search",
    result_kind="data",
    tier="deferred",
    description=_DESCRIPTION,
    request_schema=SymbolSearchRequest,
    handler=_handler,
    output=SymbolSearchOutput,
    tags=("market", "symbols", "search", "lookup", "ticker", "bist", "data"),
)
