# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Stock wiki tools for hosted research."""

import datetime as dt
import math
import re
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field

from trading_r1.contract.spec import Output, Provenance, Result, ToolError, ToolSpec, hint, rendered
from trading_r1.runtime.sources import cite_source
from trading_r1.tools.data.common import Symbol
from trading_r1.tools.data.market.bist_data import (
    NET_INCOME_LABELS,
    OPERATING_CASH_FLOW_LABELS,
    normalize_statement_label,
)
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
    }
)
_STATEMENT_PERIOD = re.compile(r"\d{4}(?:Q[1-4])?")
_QUARTER_ENDS = ("03-31", "06-30", "09-30", "12-31")
_KAP_RED_FLAGS = re.compile(
    r"devre kesici|idari para cezası|istifa|görevden|ertelen|temerrüt",
    re.IGNORECASE,
)


def _try_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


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


def _period_label(start: dt.date, end: dt.date) -> str:
    if start.year == end.year:
        if (start.month, start.day) == (1, 1):
            label = {(3, 31): "3M", (6, 30): "6M", (9, 30): "9M", (12, 31): "FY"}
            if prefix := label.get((end.month, end.day)):
                return f"{prefix}{end.year}"
        if (start.month, start.day, end.month, end.day) == (10, 1, 12, 31):
            return f"Q4 {end.year}"
    return f"{start} to {end}"


def _clean_key_metrics(metrics: list[Row]) -> list[Row]:
    cleaned: list[Row] = []
    for row in metrics:
        item = {k: v for k, v in row.items() if k not in _METRIC_DROP_KEYS}
        if item.get("inapplicable_reason") is None:
            item.pop("inapplicable_reason", None)
        if item.get("currency") is None:
            item.pop("currency", None)
        start = _parse_iso_date(item.get("period_start"))
        end = _parse_iso_date(item.get("period_end"))
        if start is not None and end is not None and start <= end:
            item["period_label"] = _period_label(start, end)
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
    out.pop("netDebt", None)
    out.pop("netDebtDisplay", None)
    num = _try_float(out.get("marketCap"))
    if num is not None and (display := _format_try(num)) is not None:
        out["marketCapDisplay"] = display
    return out


def _compute_net_debt(rows: list[Row], statement_end: dt.date | None = None) -> Row | None:
    period = max(
        (
            key
            for row in rows
            for key, value in row.items()
            if value is not None and _STATEMENT_PERIOD.fullmatch(key)
        ),
        key=lambda key: key if "Q" in key else f"{key}Q4",
        default=None,
    )
    if period is None:
        return None

    cash = None
    short_investments = None
    borrowings: dict[str, float] = {}
    section = ""
    for row in rows:
        label = " ".join(str(row.get("Item", "")).casefold().split())
        if label in (
            "dönen varlıklar",
            "duran varlıklar",
            "kısa vadeli yükümlülükler",
            "uzun vadeli yükümlülükler",
        ):
            section = label
        value = _try_float(row.get(period))
        if value is None:
            continue
        if label == "nakit ve nakit benzerleri":
            cash = value
        elif label == "kısa vadeli finansal yatırımlar":
            short_investments = value
        elif label == "finansal yatırımlar" and section in ("", "dönen varlıklar"):
            if short_investments is None:
                short_investments = value
        elif label in ("kısa vadeli borçlanmalar", "kısa vadeli finansal borçlar"):
            borrowings["short"] = value
        elif label in ("uzun vadeli borçlanmalar", "uzun vadeli finansal borçlar"):
            borrowings["long"] = value
        elif label == "finansal borçlar":
            maturity = "long" if section == "uzun vadeli yükümlülükler" else "short"
            borrowings.setdefault(maturity, value)

    if cash is None or not borrowings:
        return None
    cash += short_investments or 0.0
    total_borrowings = sum(borrowings.values())
    net_debt = total_borrowings - cash

    def display(value: float) -> str:
        return _format_try(value) or f"{value:,.2f} TRY"

    summary = {
        "net_debt_try": net_debt,
        "net_debt_display": display(net_debt),
        "position": "net_cash" if net_debt < 0 else "net_debt",
        "period": period,
        "cash_display": display(cash),
        "borrowings_display": display(total_borrowings),
    }
    year, _, quarter = period.partition("Q")
    period_end = _parse_iso_date(f"{year}-{_QUARTER_ENDS[int(quarter or '4') - 1]}")
    if period_end and statement_end and period_end < statement_end:
        summary["lag_note"] = (
            f"Balance sheet net debt is from {period} ({period_end}), older than the latest "
            f"statement period ({statement_end}). State the balance sheet date when citing."
        )
    return summary


def _latest_statement_end(key_metrics: list[Row]) -> dt.date | None:
    return max(
        (
            end
            for row in key_metrics
            if row.get("period_type") in ("quarter", "annual")
            and (end := _parse_iso_date(row.get("period_end"))) is not None
        ),
        default=None,
    )


def _filing_lag_note(statement_end: dt.date | None, events: list[Row]) -> str | None:
    filing_date = max(
        (
            day
            for event in events
            if any("Finansal Rapor" in str(event.get(key)) for key in ("title", "headline"))
            and (day := _parse_iso_date(event.get("event_at") or event.get("date"))) is not None
        ),
        default=None,
    )
    if statement_end and filing_date and (filing_date - statement_end).days > 75:
        return (
            f"KAP published a financial report on {filing_date}, more than 75 days after "
            f"the latest statement period end ({statement_end})."
        )
    return None


def _annual_statement_values(rows: list[Row], labels: tuple[str, ...]) -> dict[dt.date, float]:
    labeled_rows = [(normalize_statement_label(str(row.get("Item", ""))), row) for row in rows]
    values: dict[dt.date, float] = {}
    for label in labels:
        for row_label, row in labeled_rows:
            if row_label != label:
                continue
            for period, raw in row.items():
                if (
                    re.fullmatch(r"\d{4}", period)
                    and (end := _parse_iso_date(f"{period}-12-31")) is not None
                    and (value := _try_float(raw)) is not None
                ):
                    values.setdefault(end, value)
    return values


def _cash_conversion_flag(
    key_metrics: list[Row], income_statement: list[Row], cash_flow: list[Row]
) -> str | None:
    income = _annual_statement_values(income_statement, NET_INCOME_LABELS)
    ocf = _annual_statement_values(cash_flow, OPERATING_CASH_FLOW_LABELS)
    by_metric = {"net_income": income, "operating_cash_flow": ocf}
    for row in key_metrics:
        if (
            row.get("period_type") == "annual"
            and (values := by_metric.get(row.get("metric_key"))) is not None
            and (end := _parse_iso_date(row.get("period_end"))) is not None
            and (value := _try_float(row.get("value_numeric"))) is not None
        ):
            values[end] = value

    end = max(income.keys() | ocf.keys(), default=None)
    if end is not None and end in income and end in ocf and income[end] > 0:
        ratio = ocf[end] / income[end]
        if ratio < 0.5:
            return f"Low cash conversion in FY{end.year} (OCF / net income = {ratio:.2f}x)."
    return None


def _kap_event_flags(events: list[Row]) -> list[str]:
    signals: list[str] = []
    for event in events:
        for key in ("title", "headline"):
            title = " ".join(str(event.get(key) or "").split())
            if _KAP_RED_FLAGS.search(title):
                day = _parse_iso_date(event.get("event_at") or event.get("date"))
                citation = event.get("citation")
                marker = f" [{citation}]" if citation is not None else ""
                signals.append(f"{day or 'Date unavailable'} - {title}{marker}")
                break
        if len(signals) == 5:
            break
    return signals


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
    payout_dates = sorted((day for day, _ in dividends), reverse=True)
    result: Row = {
        "gross_yield_pct": gross_yield_pct,
        "ttm_dividend_per_share_try": total_dps,
        "price_try": price,
        "price_as_of": as_of.isoformat(),
        "payout_count": len(dividends),
        "payout_dates": [day.isoformat() for day in payout_dates],
    }
    notes = []
    if payout_dates and any(day > payout_dates[-1] for day in capital_changes):
        notes.append(
            "A capital change occurred after a trailing dividend. Verify split adjustment "
            "before relying on the per-share sum."
        )
    if len(payout_dates) >= 3 or (
        len(payout_dates) >= 2 and (payout_dates[0] - payout_dates[-1]).days >= 330
    ):
        notes.append(
            "Calendar-date drift may have captured an extra dividend cycle in the 365-day "
            "window. Check the annual run-rate payout."
        )
    if notes:
        result["note"] = " ".join(notes)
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
    model_config = rendered(
        then="Full dossier data is available by evidence path. Read income_statement, "
        "balance_sheet, cash_flow, corporate_actions, events, or source_revisions as needed."
    )

    entity: Annotated[
        Row,
        hint(fields=("canonical_key", "name", "ticker", "sector", "financial_group", "currency")),
    ]
    profile: Annotated[
        Row | None,
        hint(
            fields=(
                "sector",
                "industry",
                "longBusinessSummary",
                "last",
                "timestamp",
                "prev_close",
                "marketCapDisplay",
                "trailingPE",
                "priceToBook",
                "enterpriseToEbitda",
                "floatShares",
                "foreignRatio",
                "heldPercentInsiders",
                "heldPercentInstitutions",
            )
        ),
    ]
    key_metrics: list[
        Annotated[
            Row,
            hint(
                fields=(
                    "metric_key",
                    "value_numeric",
                    "display",
                    "unit",
                    "currency",
                    "period_type",
                    "period_start",
                    "period_end",
                    "period_label",
                    "reporting_basis",
                    "status",
                    "inapplicable_reason",
                    "citation",
                )
            ),
        ]
    ]
    ttm_dividend_yield: Row | None = None
    net_debt_summary: Row | None = None
    income_statement: Annotated[list[Row], hint(hidden=True)]
    balance_sheet: Annotated[list[Row], hint(hidden=True)]
    cash_flow: Annotated[list[Row], hint(hidden=True)]
    corporate_actions: Annotated[list[Row], hint(hidden=True)]
    corporate_action_notes: list[str] = Field(default_factory=list)
    holders: list[Row]
    events: Annotated[
        list[
            Annotated[Row, hint(fields=("title", "summary", "event_at", "event_kind", "citation"))]
        ],
        hint(rows=8),
    ]
    filing_lag_note: str | None = None
    red_flag_signals: list[str] = Field(default_factory=list)
    source_revisions: Annotated[list[Row], hint(hidden=True)]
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
    _cite_revisions(view.source_revisions)
    citations = {
        str(rev["id"]): rev["citation"]
        for rev in view.source_revisions
        if rev.get("id") is not None and rev.get("citation") is not None
    }
    key_metrics = _clean_key_metrics(view.key_metrics)
    events = [dict(event) for event in view.events]
    for row in (*key_metrics, *events):
        ids = [row.get("source_revision_id")]
        if isinstance(linked := row.get("source_revision_ids"), list):
            ids.extend(linked)
        for revision_id in ids:
            if (citation := citations.get(str(revision_id))) is not None:
                row["citation"] = citation
                break

    statement_end = _latest_statement_end(view.key_metrics)
    red_flags = []
    if cash_conversion := _cash_conversion_flag(
        view.key_metrics, view.income_statement, view.cash_flow
    ):
        red_flags.append(cash_conversion)
    float_shares = _try_float((view.profile or {}).get("floatShares"))
    if float_shares is not None and 0 < float_shares < 15:
        red_flags.append(f"Low free float ({float_shares:g}%).")
    red_flags.extend(_kap_event_flags(events))

    ttm_yield = _compute_ttm_dividend_yield(
        view.key_metrics, view.corporate_actions, view.refresh_errors
    )
    view = view.model_copy(
        update={
            "profile": _format_profile(view.profile),
            "key_metrics": key_metrics,
            "events": events,
            "ttm_dividend_yield": ttm_yield,
            "net_debt_summary": (
                _compute_net_debt(view.balance_sheet, statement_end)
                if view.entity.get("financial_group") != "UFRS"
                else None
            ),
            "income_statement": _format_statement_rows(view.income_statement),
            "balance_sheet": _format_statement_rows(view.balance_sheet),
            "cash_flow": _format_statement_rows(view.cash_flow),
            "corporate_actions": _format_corporate_actions(view.corporate_actions),
            "filing_lag_note": _filing_lag_note(statement_end, events),
            "red_flag_signals": red_flags,
        }
    )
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
        "within a bounded wait. The result shows key facts; read detailed rows by evidence path. "
        "Use it before separate data.market.bist or IstFin calls.",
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
