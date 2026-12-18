# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Stock wiki tools for hosted research."""

import contextlib
import datetime as dt
import math
import re
from collections.abc import Collection
from typing import Annotated, Any
from urllib.parse import urlsplit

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
        "published_at",
    }
)
_STATEMENT_PERIOD = re.compile(r"\d{4}(?:Q[1-4])?")
_QUARTER_ENDS = ("03-31", "06-30", "09-30", "12-31")
_KAP_RED_FLAGS = re.compile(
    r"devre kesici|idari para cezası|istifa|görevden|ertelen|temerrüt",
    re.IGNORECASE,
)
_NON_PUBLIC_SOURCE_HOSTS = frozenset({"api.istfin.com"})
_ROUTINE_KAP_TITLE = re.compile(
    r"spk işlem yasağı|temerrüt işlemi|bistech pay piyasası",
    re.IGNORECASE,
)
_MAX_DOSSIER_VISIBLE_EVENTS = 8
_MAX_DEEP_DIVE_VISIBLE_EVENTS = 12
_MAX_DEEP_DIVE_SOURCES = 25
_MAX_RADAR_REVISIONS_PER_ITEM = 2


def _url_host(url: str) -> str:
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return ""
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
        return ""
    return parts.hostname.lower().removeprefix("www.")


def _is_citable_url(url: str) -> bool:
    host = _url_host(url)
    return bool(host) and host not in _NON_PUBLIC_SOURCE_HOSTS


def _is_market_data_card_url(url: str) -> bool:
    host = _url_host(url)
    if not host:
        return False
    lower = url.lower()
    return (host == "isyatirim.com.tr" and "sirket-karti.aspx" in lower) or host in {
        "tradingview.com",
        "tr.tradingview.com",
    }


def _deep_dive_source_priority(src: Row) -> int:
    url = str(src.get("url") or "").lower()
    title = str(src.get("title") or "")
    if ".pdf" in url or "#page=" in url or "/file/download/" in url:
        return 0
    if _ROUTINE_KAP_TITLE.search(title):
        return 2
    return 1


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


def _quarter_period_code(day: dt.date) -> str:
    quarter = (day.month - 1) // 3 + 1
    return f"{day.year}Q{quarter}"


def _compute_net_debt(
    rows: list[Row],
    statement_end: dt.date | None = None,
    key_metrics: list[Row] | None = None,
) -> Row | None:
    def display(value: float) -> str:
        return _format_try(value) or f"{value:,.2f} TRY"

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
    bs_period_end: dt.date | None = None
    if period is not None:
        year, _, quarter = period.partition("Q")
        bs_period_end = _parse_iso_date(f"{year}-{_QUARTER_ENDS[int(quarter or '4') - 1]}")

    for row in key_metrics or ():
        if row.get("metric_key") != "net_debt" or row.get("status") != "available":
            continue
        obs_end = _parse_iso_date(row.get("period_end"))
        obs_val = _try_float(row.get("value_numeric"))
        if (
            obs_end is not None
            and obs_val is not None
            and (bs_period_end is None or obs_end > bs_period_end)
        ):
            obs_period = (
                _quarter_period_code(obs_end)
                if row.get("period_type") == "quarter"
                else str(obs_end.year)
            )
            summary: Row = {
                "net_debt_try": obs_val,
                "net_debt_display": display(obs_val),
                "position": "net_cash" if obs_val < 0 else "net_debt",
                "period": obs_period,
            }
            if statement_end and obs_end < statement_end:
                summary["lag_note"] = (
                    f"Balance sheet net debt is from {obs_period} ({obs_end}), older than the "
                    f"latest statement period ({statement_end}). State the balance sheet date "
                    "when citing."
                )
            return summary

    if period is None:
        return None

    cash = None
    short_investments = None
    borrowings: dict[str, float] = {}
    section = ""
    for row in rows:
        label = normalize_statement_label(str(row.get("Item", "")))
        if label in (
            "donen varliklar",
            "duran varliklar",
            "kisa vadeli yukumlulukler",
            "uzun vadeli yukumlulukler",
        ):
            section = label
        value = _try_float(row.get(period))
        if value is None:
            continue
        if label == "nakit ve nakit benzerleri":
            cash = value
        elif label == "kisa vadeli finansal yatirimlar":
            short_investments = value
        elif label == "finansal yatirimlar" and section in ("", "donen varliklar"):
            if short_investments is None:
                short_investments = value
        elif label in ("kisa vadeli borclanmalar", "kisa vadeli finansal borclar"):
            borrowings["short"] = value
        elif label in ("uzun vadeli borclanmalar", "uzun vadeli finansal borclar"):
            borrowings["long"] = value
        elif label == "finansal borclar":
            maturity = "long" if section == "uzun vadeli yukumlulukler" else "short"
            borrowings.setdefault(maturity, value)

    if cash is None or "short" not in borrowings or "long" not in borrowings:
        return None
    cash += short_investments or 0.0
    total_borrowings = sum(borrowings.values())
    net_debt = total_borrowings - cash

    summary = {
        "net_debt_try": net_debt,
        "net_debt_display": display(net_debt),
        "position": "net_cash" if net_debt < 0 else "net_debt",
        "period": period,
        "cash_display": display(cash),
        "borrowings_display": display(total_borrowings),
    }
    if bs_period_end and statement_end and bs_period_end < statement_end:
        summary["lag_note"] = (
            f"Balance sheet net debt is from {period} ({bs_period_end}), older than the latest "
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


_KAP_QUARTER_END_DATES = {(3, 31), (6, 30), (9, 30), (12, 31)}
_KAP_DATE_DMY_RE = re.compile(r"\b(\d{2})\.(\d{2})\.(\d{4})\b")
_KAP_DATE_ISO_RE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_KAP_QUARTER_RE = re.compile(
    r"\b(?:(?P<q1>[1-4])\s*Q\s*(?P<y1>\d{2}|\d{4})"
    r"|Q(?P<q2>[1-4])\s*(?P<y2>\d{2}|\d{4})"
    r"|(?P<y3>\d{4})\s*Q(?P<q3>[1-4])"
    r"|(?P<y4>\d{4})\s*(?P<q4>[1-4])\.\s*(?:dönem|donem|çeyrek|ceyrek)"
    r"|(?P<m5>3|6|9)M\s*(?P<y5>\d{2}|\d{4})"
    r"|FY\s*(?P<y6>\d{2}|\d{4})"
    r"|(?P<y7>\d{4})/(?P<m7>0?3|0?6|0?9|12))\b",
    re.IGNORECASE,
)


def _expand_year(raw: str) -> int:
    year = int(raw)
    return 2000 + year if year < 100 else year


def _parse_kap_report_period_end(event: Row) -> dt.date | None:
    text = " ".join(
        str(event.get(key) or "") for key in ("title", "headline", "summary") if event.get(key)
    )
    if not text:
        return None
    candidates: list[dt.date] = []
    for day_s, month_s, year_s in _KAP_DATE_DMY_RE.findall(text):
        month, day, year = int(month_s), int(day_s), int(year_s)
        if (month, day) in _KAP_QUARTER_END_DATES:
            with contextlib.suppress(ValueError):
                candidates.append(dt.date(year, month, day))
    for year_s, month_s, day_s in _KAP_DATE_ISO_RE.findall(text):
        month, day, year = int(month_s), int(day_s), int(year_s)
        if (month, day) in _KAP_QUARTER_END_DATES:
            with contextlib.suppress(ValueError):
                candidates.append(dt.date(year, month, day))
    for match in _KAP_QUARTER_RE.finditer(text):
        groups = match.groupdict()
        year_s = next(
            (groups[k] for k in ("y1", "y2", "y3", "y4", "y5", "y6", "y7") if groups[k]), None
        )
        if year_s is None:
            continue
        year = _expand_year(year_s)
        if q := (groups["q1"] or groups["q2"] or groups["q3"] or groups["q4"]):
            quarter = int(q)
        elif m := (groups["m5"] or groups["m7"]):
            quarter = int(m) // 3
        else:
            quarter = 4
        if end := _parse_iso_date(f"{year}-{_QUARTER_ENDS[quarter - 1]}"):
            candidates.append(end)
    return max(candidates, default=None)


def _kap_financial_reports(events: list[Row]) -> list[tuple[dt.date, dt.date | None]]:
    reports: list[tuple[dt.date, dt.date | None]] = []
    for event in events:
        if (
            any("Finansal Rapor" in str(event.get(key)) for key in ("title", "headline"))
            and (day := _parse_iso_date(event.get("event_at") or event.get("date"))) is not None
        ):
            reports.append((day, _parse_kap_report_period_end(event)))
    return reports


def _latest_kap_financial_report_date(events: list[Row]) -> dt.date | None:
    return max((day for day, _ in _kap_financial_reports(events)), default=None)


def _filing_lag_note(statement_end: dt.date | None, events: list[Row]) -> str | None:
    if statement_end is None:
        return None
    newer: list[tuple[dt.date, dt.date | None]] = []
    for filing_date, reported_end in _kap_financial_reports(events):
        if reported_end is not None:
            if reported_end > statement_end:
                newer.append((filing_date, reported_end))
        elif (filing_date - statement_end).days > 75:
            newer.append((filing_date, None))
    if not newer:
        return None
    filing_date, reported_end = max(newer, key=lambda item: (item[1] or dt.date.min, item[0]))
    period_clause = f" for period ending {reported_end}" if reported_end is not None else ""
    return (
        f"Structured statements end at {statement_end}, while KAP published a financial "
        f"report{period_clause} on {filing_date}. This indicates structured feed lag, not a late "
        "company filing. Reconcile against the newer KAP filing before relying on older statements."
    )


def _period_end_from_code(period: Any) -> dt.date | None:
    if not isinstance(period, str) or not _STATEMENT_PERIOD.fullmatch(period):
        return None
    year, _, quarter = period.partition("Q")
    return _parse_iso_date(f"{year}-{_QUARTER_ENDS[int(quarter or '4') - 1]}")


def _latest_table_period(rows: list[Row]) -> tuple[dt.date | None, str | None]:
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
        return None, None
    end = _period_end_from_code(period)
    return end, (f"{period} ({end})" if end is not None else None)


def _pick_newer_period(
    *candidates: tuple[dt.date | None, str | None],
) -> tuple[dt.date | None, str | None]:
    best_end: dt.date | None = None
    best_label: str | None = None
    for end, label in candidates:
        if end is not None and (best_end is None or end > best_end):
            best_end, best_label = end, label
    return best_end, best_label


def _period_freshness(
    key_metrics: list[Row],
    events: list[Row],
    net_debt_summary: Row | None,
    filing_lag_note: str | None,
    refresh_errors: dict[str, str],
    *,
    income_statement: list[Row] = (),
    balance_sheet: list[Row] = (),
    cash_flow: list[Row] = (),
    financial_group: str | None = None,
) -> Row | None:
    def latest_metric(keys: tuple[str, ...]) -> tuple[dt.date | None, str | None]:
        best_end: dt.date | None = None
        best_label: str | None = None
        for row in key_metrics:
            if row.get("metric_key") not in keys:
                continue
            end = _parse_iso_date(row.get("period_end"))
            if end is None:
                continue
            if best_end is None or end > best_end:
                best_end = end
                label = row.get("period_label")
                best_label = f"{label} ({end})" if label else end.isoformat()
        return best_end, best_label

    income_end, income_label = _pick_newer_period(
        latest_metric(("revenue", "operating_profit", "net_income")),
        _latest_table_period(list(income_statement)),
    )
    ocf_end, ocf_label = _pick_newer_period(
        latest_metric(("operating_cash_flow",)),
        _latest_table_period(list(cash_flow)),
    )
    nd_period = (net_debt_summary or {}).get("period")
    nd_end = _period_end_from_code(nd_period)
    nd_label = f"{nd_period} ({nd_end})" if nd_period and nd_end else None
    bs_end, bs_label = _pick_newer_period(
        (nd_end, nd_label),
        latest_metric(("net_debt",)),
        _latest_table_period(list(balance_sheet)),
    )
    ratio_end, _ = latest_metric(("pe", "pb", "ev_ebitda", "ev_sales"))
    price_end, _ = latest_metric(("close_price_adj",))
    kap_report_date = _latest_kap_financial_report_date(events)

    failed_statements = sorted(
        key
        for key in ("financial_statements", "income_statement", "balance_sheet", "cash_flow")
        if key in refresh_errors
    )
    required_ends = (
        (income_end, bs_end) if financial_group == "UFRS" else (income_end, ocf_end, bs_end)
    )
    present_ends = [day for day in (income_end, ocf_end, bs_end) if day is not None]
    if failed_statements:
        status = "refresh_failed"
    elif filing_lag_note:
        status = "feed_behind_kap"
    elif len(set(present_ends)) > 1:
        status = "mixed_periods"
    elif all(day is not None for day in required_ends):
        status = "aligned"
    elif present_ends:
        status = "incomplete"
    else:
        return None

    info: Row = {"status": status}
    if income_label:
        info["income_statement_period"] = income_label
    if ocf_label:
        info["cash_flow_period"] = ocf_label
    if bs_label:
        info["balance_sheet_period"] = bs_label
    if ratio_end:
        info["ratio_date"] = ratio_end.isoformat()
    if price_end:
        info["price_date"] = price_end.isoformat()
    if kap_report_date:
        info["latest_kap_financial_report"] = kap_report_date.isoformat()
    if failed_statements:
        info["failed_statement_sources"] = failed_statements
    return info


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


class DeepDiveCacheRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbol: Symbol


class DeepDiveCacheOutput(Output):
    model_config = rendered(
        then="If available=true, reuse the cached memo sections instead of redoing old "
        "multi-year research or re-reading archived PDFs; inspect only material new_events_since, "
        "recompute live price, FX, EV bridge, multiples, and valuation with calc, and cite "
        "sources using their numeric [N] citation column (never internal [eN] IDs). "
        "If available=false, run a fresh bist-deep-dive."
    )

    symbol: str
    entity: Annotated[Row | None, hint(fields=("canonical_key", "name", "ticker", "sector"))] = None
    available: bool
    version: int | None = None
    build_mode: str | None = None
    as_of_period: str | None = None
    as_of_commit_seq: int | None = None
    built_at: str | None = None
    last_full_built_at: str | None = None
    verified: bool | None = None
    model: str | None = None
    memo: str | None = None
    sections: Annotated[Row | None, hint(hidden=True)] = None
    sources: Annotated[
        list[Annotated[Row, hint(fields=("citation", "title", "url"))]],
        hint(rows=_MAX_DEEP_DIVE_SOURCES),
    ] = Field(default_factory=list)
    new_events_since: Annotated[
        list[
            Annotated[Row, hint(fields=("title", "summary", "event_at", "event_kind", "citation"))]
        ],
        hint(rows=_MAX_DEEP_DIVE_VISIBLE_EVENTS),
    ] = Field(default_factory=list)
    source_revisions: Annotated[list[Row], hint(hidden=True)] = Field(default_factory=list)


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
    source_revisions: Annotated[list[Row], hint(hidden=True)] = Field(default_factory=list)


class DossierOutput(Output):
    model_config = rendered(
        then="Full dossier data is available by evidence path. Read income_statement, "
        "balance_sheet, cash_flow, corporate_actions, events, or source_revisions as needed. "
        "Check period_freshness, filing_lag_note, and refresh_errors before relying on statements."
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
    period_freshness: Row | None = None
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
    visible_rev_ids = _collect_revision_ids(
        (*view.key_metrics, *view.events[:_MAX_DOSSIER_VISIBLE_EVENTS])
    )
    _cite_revisions(view.source_revisions, allowed_ids=visible_rev_ids)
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
    net_debt_summary = (
        _compute_net_debt(view.balance_sheet, statement_end, view.key_metrics)
        if view.entity.get("financial_group") != "UFRS"
        else None
    )
    filing_lag = _filing_lag_note(statement_end, events)
    period_freshness = _period_freshness(
        key_metrics,
        events,
        net_debt_summary,
        filing_lag,
        view.refresh_errors,
        income_statement=view.income_statement,
        balance_sheet=view.balance_sheet,
        cash_flow=view.cash_flow,
        financial_group=view.entity.get("financial_group"),
    )
    view = view.model_copy(
        update={
            "profile": _format_profile(view.profile),
            "key_metrics": key_metrics,
            "events": events,
            "ttm_dividend_yield": ttm_yield,
            "net_debt_summary": net_debt_summary,
            "income_statement": _format_statement_rows(view.income_statement),
            "balance_sheet": _format_statement_rows(view.balance_sheet),
            "cash_flow": _format_statement_rows(view.cash_flow),
            "corporate_actions": _format_corporate_actions(view.corporate_actions),
            "filing_lag_note": filing_lag,
            "period_freshness": period_freshness,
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
    radar_rev_ids = _collect_revision_ids(
        (*view.active_themes, *view.fresh_catalysts),
        per_item=_MAX_RADAR_REVISIONS_PER_ITEM,
    )
    _cite_revisions(view.source_revisions, allowed_ids=radar_rev_ids)
    rev_cites = {
        str(rev["id"]): rev["citation"]
        for rev in (*view.articles, *view.source_revisions)
        if rev.get("id") is not None and rev.get("citation") is not None
    }
    for item in (*view.active_themes, *view.fresh_catalysts):
        ids = item.get("source_revision_ids")
        if isinstance(ids, list):
            cites = [rev_cites[str(rid)] for rid in ids if str(rid) in rev_cites]
            if cites:
                item["citations"] = list(dict.fromkeys(cites))
    return Result(view, Provenance(source="News radar", subject=req.symbol or req.query or "macro"))


def _format_deep_dive_memo(sections: Row | None) -> str | None:
    if not sections:
        return None
    headings = (
        ("business_and_moat", "Business and Moat"),
        ("multi_year_history", "Multi-Year History"),
        ("earnings_quality_and_payout", "Earnings Quality and Payout"),
        ("structural_bear_case", "Structural Bear Case"),
    )
    parts: list[str] = []
    for key, label in headings:
        if text := str(sections.get(key) or "").strip():
            parts.append(f"## {label}\n{text}")
    triggers = sections.get("watch_triggers")
    if isinstance(triggers, list) and triggers:
        lines = ["## Watch Triggers"]
        for item in triggers:
            if not isinstance(item, dict):
                continue
            date = str(item.get("expected_date") or "").strip()
            confirm = str(item.get("confirm") or "").strip()
            brk = str(item.get("break") or "").strip()
            lines.append(f"- {date}: confirm={confirm} | break={brk}")
        if len(lines) > 1:
            parts.append("\n".join(lines))
    return "\n\n".join(parts) or None


async def _deep_dive_cache(req: DeepDiveCacheRequest) -> Result:
    raw = await _port().read_bist_deep_dive(req.symbol)
    view = DeepDiveCacheOutput.model_validate(raw)
    visible_rev_ids = _collect_revision_ids(view.new_events_since[:_MAX_DEEP_DIVE_VISIBLE_EVENTS])
    _cite_revisions(view.source_revisions, allowed_ids=visible_rev_ids)
    rev_cites = {
        str(rev["id"]): rev["citation"]
        for rev in view.source_revisions
        if rev.get("id") is not None and rev.get("citation") is not None
    }
    cited_urls = {
        str(rev["url"]).strip(): rev["citation"]
        for rev in view.source_revisions
        if rev.get("url") and rev.get("citation") is not None
    }
    candidates: list[Row] = []
    seen_urls: set[str] = set()
    for src in view.sources:
        url = str(src.get("url") or "").strip()
        if not url or url in seen_urls or not _is_citable_url(url) or _is_market_data_card_url(url):
            continue
        seen_urls.add(url)
        candidates.append(dict(src))
    candidates.sort(key=_deep_dive_source_priority)
    sources = candidates[:_MAX_DEEP_DIVE_SOURCES]
    for src in sources:
        url = str(src["url"]).strip()
        if url in cited_urls:
            src["citation"] = cited_urls[url]
            continue
        title = str(src.get("title") or url)
        rev_id = src.get("source_revision_id")
        citation = cite_source(
            url,
            title,
            title,
            wiki_source_revision_id=str(rev_id) if rev_id is not None else None,
        )
        src["citation"] = citation
        if citation is not None:
            cited_urls[url] = citation
    new_events = [dict(ev) for ev in view.new_events_since]
    for ev in new_events:
        for rev_id in ev.get("source_revision_ids") or ():
            if (citation := rev_cites.get(str(rev_id))) is not None:
                ev["citation"] = citation
                break
    view = view.model_copy(
        update={
            "memo": _format_deep_dive_memo(view.sections),
            "sources": sources,
            "new_events_since": new_events,
        }
    )
    return Result(
        view,
        Provenance(
            source="BIST structural deep-dive cache",
            subject=view.symbol,
            as_of=view.built_at,
        ),
    )


def _collect_revision_ids(rows: Collection[Row], *, per_item: int | None = None) -> set[str]:
    selected: set[str] = set()
    for row in rows:
        item_ids: list[str] = []
        if (primary := row.get("source_revision_id")) is not None:
            item_ids.append(str(primary))
        if isinstance(linked := row.get("source_revision_ids"), list):
            item_ids.extend(str(rid) for rid in linked if rid is not None)
        if per_item is not None:
            item_ids = item_ids[:per_item]
        selected.update(item_ids)
    return selected


def _cite_revisions(
    revisions: list[Row],
    *,
    allowed_ids: Collection[str] | None = None,
) -> None:
    for source in revisions:
        url = str(source.get("url") or "").strip()
        rev_id = source.get("id")
        if not url or rev_id is None or not _is_citable_url(url):
            continue
        if allowed_ids is not None and str(rev_id) not in allowed_ids:
            continue
        title = str(source.get("title") or url)
        source["citation"] = cite_source(
            url,
            title,
            title,
            revision_tag=source.get("revision_key") or str(rev_id),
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
        "Use it before separate data.market.bist or KAP calls.",
        request_schema=DossierRequest,
        output=DossierOutput,
        handler=_dossier,
    ),
    ToolSpec(
        name="data_market_bist_deep_dive",
        display_name="data.market.bist_deep_dive",
        tier="deferred",
        result_kind="data",
        description="Read the cached price-free structural deep-dive memo for a BIST company "
        "(business mechanics, physical moat, multi-year history, footnote earnings-quality "
        "checks, external structural bear case, watch triggers, pinned sources, and new KAP "
        "events since the last update). Use before redoing full multi-year research; always "
        "recompute live price, FX, EV bridge, and valuation fresh.",
        request_schema=DeepDiveCacheRequest,
        output=DeepDiveCacheOutput,
        handler=_deep_dive_cache,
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
