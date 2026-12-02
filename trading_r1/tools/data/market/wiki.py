# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Stock wiki tools for hosted research."""

import datetime as dt
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field

from trading_r1.contract.spec import Output, Provenance, Result, ToolError, ToolSpec, hint
from trading_r1.runtime.sources import cite_source
from trading_r1.tools.data.common import Symbol
from trading_r1.tools.data.wiki_port import WikiPort, current_wiki_port

type Row = dict[str, Any]

_METRIC_DROP_KEYS = frozenset(
    {
        "id",
        "entity_id",
        "commit_seq",
        "derived_from",
        "published_at",
        "superseded_by",
        "period_start",
    }
)
_PROFILE_MONETARY_KEYS = ("marketCap", "netDebt")


def _try_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if num == num else None


def _format_try(value: float) -> str | None:
    magnitude = abs(value)
    if magnitude >= 1e9:
        return f"{value / 1e9:.2f}B TRY"
    if magnitude >= 1e6:
        return f"{value / 1e6:.2f}M TRY"
    return None


def _parse_iso_date(value: Any) -> dt.date | None:
    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        return dt.date.fromisoformat(value[:10])
    except ValueError:
        return None


def _clean_key_metrics(metrics: list[Row]) -> list[Row]:
    cleaned: list[Row] = []
    for row in metrics:
        item = {k: v for k, v in row.items() if k not in _METRIC_DROP_KEYS}
        if item.get("inapplicable_reason") is None:
            item.pop("inapplicable_reason", None)
        if item.get("currency") is None:
            item.pop("currency", None)
        if item.get("unit") == "TRY":
            num = _try_float(item.get("value_numeric"))
            if num is not None and (display := _format_try(num)) is not None:
                item["display"] = display
        cleaned.append(item)
    return cleaned


def _format_statement_rows(rows: list[Row]) -> list[Row]:
    formatted: list[Row] = []
    for row in rows:
        out: Row = {}
        for key, value in row.items():
            if key != "Item":
                num = _try_float(value)
                if num is not None and (display := _format_try(num)) is not None:
                    out[key] = display
                    continue
            out[key] = value
        formatted.append(out)
    return formatted


def _format_corporate_actions(rows: list[Row]) -> list[Row]:
    formatted: list[Row] = []
    for row in rows:
        out = dict(row)
        num = _try_float(out.get("TotalDividend"))
        if num is not None and (display := _format_try(num)) is not None:
            out["TotalDividendDisplay"] = display
        formatted.append(out)
    return formatted


def _format_profile(profile: Row | None) -> Row | None:
    if not isinstance(profile, dict):
        return profile
    out = dict(profile)
    for key in _PROFILE_MONETARY_KEYS:
        num = _try_float(out.get(key))
        if num is not None and (display := _format_try(num)) is not None:
            out[f"{key}Display"] = display
    return out


def _compute_ttm_dividend_yield(
    key_metrics: list[Row],
    corporate_actions: list[Row],
    refresh_errors: dict[str, str],
) -> Row | None:
    if "corporate_actions" in refresh_errors:
        return None
    price: float | None = None
    as_of: dt.date | None = None
    for row in key_metrics:
        if row.get("metric_key") == "close_price_adj" and row.get("status") == "available":
            price = _try_float(row.get("value_numeric"))
            as_of = _parse_iso_date(row.get("period_end"))
            break
    if price is None or price <= 0 or as_of is None:
        return None

    window_start = as_of - dt.timedelta(days=365)
    dividends: list[tuple[dt.date, float]] = []
    capital_changes: list[dt.date] = []
    for action in corporate_actions:
        action_date = _parse_iso_date(action.get("Date"))
        if action_date is None or action_date > as_of:
            continue
        kind = action.get("action")
        if kind == "dividend" and action_date > window_start:
            amount = _try_float(action.get("Amount"))
            if amount is not None and amount > 0:
                dividends.append((action_date, amount))
        elif kind == "capital_change" and action_date > window_start:
            capital_changes.append(action_date)

    total_dps = round(sum(amount for _, amount in dividends), 4)
    gross_yield_pct = round((total_dps / price) * 100, 2)
    result: Row = {
        "gross_yield_pct": gross_yield_pct,
        "ttm_dividend_per_share_try": total_dps,
        "price_try": price,
        "price_as_of": as_of.isoformat(),
        "payout_count": len(dividends),
        "payout_dates": [d.isoformat() for d, _ in sorted(dividends, reverse=True)],
    }
    if dividends:
        earliest_div = min(d for d, _ in dividends)
        if any(cc > earliest_div for cc in capital_changes):
            result["note"] = (
                "A capital change occurred after a trailing dividend; verify split adjustment "
                "before relying on the per-share sum."
            )
    return result


class DossierRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbol: Symbol
    force_refresh: bool = False


class NewsRadarRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str | None = None
    symbol: Symbol | None = None
    days: int = Field(14, ge=1, le=60)
    limit: int = Field(12, ge=1, le=30)


class NewsRadarOutput(Output):
    active_themes: list[Row]
    fresh_catalysts: list[Row]
    curated_at: str | None = None
    articles: Annotated[list[Row], hint(rows=12)]
    source_revisions: list[Row] = Field(default_factory=list)


class DossierOutput(Output):
    entity: Row
    profile: Row | None
    key_metrics: list[Row]
    ttm_dividend_yield: Row | None = None
    income_statement: list[Row]
    balance_sheet: list[Row]
    cash_flow: list[Row]
    corporate_actions: list[Row]
    corporate_action_notes: list[str] = Field(default_factory=list)
    holders: list[Row]
    events: Annotated[list[Row], hint(rows=12)]
    source_revisions: list[Row]
    freshness: dict[str, Row]
    refresh_errors: dict[str, str]


def _port() -> WikiPort:
    port = current_wiki_port()
    if port is None:
        raise ToolError("The stock wiki requires a hosted workspace.", code="wiki_unavailable")
    return port


async def _dossier(req: DossierRequest) -> Result:
    raw = await _port().read_bist_dossier(req.symbol, force_refresh=req.force_refresh)
    view = DossierOutput.model_validate(raw)
    ttm_yield = _compute_ttm_dividend_yield(
        view.key_metrics, view.corporate_actions, view.refresh_errors
    )
    view = view.model_copy(
        update={
            "profile": _format_profile(view.profile),
            "key_metrics": _clean_key_metrics(view.key_metrics),
            "ttm_dividend_yield": ttm_yield,
            "income_statement": _format_statement_rows(view.income_statement),
            "balance_sheet": _format_statement_rows(view.balance_sheet),
            "cash_flow": _format_statement_rows(view.cash_flow),
            "corporate_actions": _format_corporate_actions(view.corporate_actions),
        }
    )
    _cite_revisions(view.source_revisions)
    return Result(view, Provenance(source="BIST dossier", subject=view.entity["canonical_key"]))


async def _news_radar(req: NewsRadarRequest) -> Result:
    view = NewsRadarOutput.model_validate(
        await _port().search_news_radar(
            query=req.query, symbol=req.symbol, days=req.days, limit=req.limit
        )
    )
    _cite_revisions(view.articles)
    _cite_revisions(view.source_revisions)
    return Result(view, Provenance(source="News radar", subject=req.symbol or req.query or "macro"))


def _cite_revisions(revisions: list[Row]) -> None:
    for source in revisions:
        url = source.get("url")
        rev_id = source.get("id")
        if not url or rev_id is None:
            continue
        title = str(source.get("title") or url)
        source["citation"] = cite_source(
            str(url),
            title,
            title,
            revision_tag=source.get("revision_key"),
            wiki_source_revision_id=str(rev_id),
        )


WIKI_SPECS = (
    ToolSpec(
        name="data_market_bist_dossier",
        display_name="data.market.bist_dossier",
        tier="deferred",
        result_kind="data",
        description="Read a BIST company dossier with profile, financial statements, cash flow, "
        "corporate actions, trailing 12-month dividend yield, holders, valuation ratios and "
        "recent KAP events. It resolves BIST tickers and refreshes missing or stale datasets "
        "within a bounded wait. Use it before separate data.market.bist or IstFin calls.",
        request_schema=DossierRequest,
        output=DossierOutput,
        handler=_dossier,
    ),
    ToolSpec(
        name="data_market_news_radar",
        display_name="data.market.news_radar",
        tier="deferred",
        result_kind="data",
        description="Search the curated macro, policy and sector catalyst radar and the stored "
        "Turkish and global wire coverage behind it. Returns active multi-week themes, fresh "
        "72-hour catalysts, their cited source revisions, and matching articles with citations. "
        "Use it before open web searches for pre-balance-sheet catalysts.",
        request_schema=NewsRadarRequest,
        output=NewsRadarOutput,
        handler=_news_radar,
    ),
)
