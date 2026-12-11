# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Normalize approved IstFin and borsapy data into wiki batches."""

from __future__ import annotations

import asyncio
import calendar
import logging
import re
from collections import defaultdict
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from trading_r1.contract.spec import ToolError
from trading_r1.saas.db import utc_now
from trading_r1.saas.wiki.freshness import _latest_close
from trading_r1.saas.wiki.ingestion import (
    CoverageWindow,
    EntityInput,
    EventEntityInput,
    EventInput,
    EventSourceInput,
    IngestBatch,
    ObservationInput,
    SourceRevisionInput,
    UniverseMembershipInput,
    _hash,
)
from trading_r1.tools.data import bist
from trading_r1.tools.data.market import bist_data, istfin

_LOG = logging.getLogger(__name__)

type Row = dict[str, Any]

_RATIO_KEYS = {
    "pe": "pe",
    "pb": "pb",
    "evSales": "ev_sales",
    "evEbitda": "ev_ebitda",
    "peg": "peg",
}
_FINANCIAL_REASON = "UFRS financial institution: industrial operating margin inapplicable"
_STATEMENT_LABELS = {
    "revenue": ("hasilat", "satis gelirleri", "net satislar", "revenue"),
    "operating_profit": ("esas faaliyet kari zarari", "faaliyet kari zarari", "operating profit"),
    "net_income": bist_data.NET_INCOME_LABELS,
    "ebitda": ("favok", "ebitda"),
    "net_debt": ("net borc", "net finansal borc", "net debt"),
    "cash": ("nakit ve nakit benzerleri", "cash and cash equivalents"),
    "short_debt": ("kisa vadeli borclanmalar", "short term borrowings"),
    "current_long_debt": ("uzun vadeli borclanmalarin kisa vadeli kisimlari",),
    "long_debt": ("uzun vadeli borclanmalar", "long term borrowings"),
    "operating_cash_flow": bist_data.OPERATING_CASH_FLOW_LABELS,
    "capex": (
        "maddi duran varlik alimlari",
        "maddi ve maddi olmayan duran varlik alimlari",
        "capital expenditures",
    ),
}
_CASH_FLOW_INPUTS = ("operating_cash_flow", "capex")
_CASH_FLOW_METRICS = (*_CASH_FLOW_INPUTS, "free_cash_flow")
_MATERIAL_ODA_TITLES = (
    "Geleceğe Dönük Değerlendirmeler",
    "İhale",
    "Yeni İş İlişkisi",
    "Pay Alım",
    "Temettü",
    "Kâr Payı",
    "Birleşme",
    "Devralma",
    "Sermaye Artırımı",
    "Kredi Derecelendirmesi",
    "Yatırım",
    "Sözleşme",
)
_PERIOD = re.compile(r"(\d{4})(?:Q([1-4]))?", re.I)
_PRICE_URL = "https://tr.tradingview.com/symbols/BIST-{ticker}/"
_STATEMENT_URL = (
    "https://www.isyatirim.com.tr/tr-tr/analiz/hisse/Sayfalar/sirket-karti.aspx?hisse={ticker}"
)


def bist_key(symbol: str) -> str:
    symbol = symbol.strip().upper()
    ticker = bist.bist_ticker(symbol) or symbol
    if not re.fullmatch(r"[A-Z0-9]{1,12}", ticker):
        raise ToolError("Use a BIST ticker such as THYAO, THYAO.IS or XIST:THYAO.")
    return f"XIST:{ticker}"


def bist_entity(
    key: str,
    *,
    name: str | None = None,
    sector: str | None = None,
    financial_group: str | None = None,
) -> EntityInput:
    ticker = key.removeprefix("XIST:")
    return EntityInput(
        canonical_key=key,
        entity_kind="company",
        name=name or ticker,
        exchange="XIST",
        ticker=ticker,
        currency="TRY",
        sector=sector,
        financial_group=financial_group,
        aliases=(("ticker", ticker),),
        merge_existing=True,
    )


def _stamp(value: str | date | None) -> datetime | None:
    if value is None:
        return None
    stamp = datetime.fromisoformat(value) if isinstance(value, str) else value
    if not isinstance(stamp, datetime):
        stamp = datetime.combine(stamp, time())
    return stamp.replace(tzinfo=stamp.tzinfo or bist.istanbul()).astimezone(UTC)


def _day(value: str | date) -> date:
    stamp = _stamp(value)
    if stamp is None:
        raise ValueError("Missing BIST observation date")
    return stamp.astimezone(bist.istanbul()).date()


def _number(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _source(
    provider: str,
    kind: str,
    external_id: str,
    title: str,
    raw: Row,
    *,
    url: str,
    published_at: datetime | None = None,
    updated_at: datetime | None = None,
    **fields: Any,
) -> SourceRevisionInput:
    digest = _hash(raw)
    stamp = updated_at or published_at
    return SourceRevisionInput(
        provider=provider,
        source_kind=kind,
        external_id=external_id,
        revision_key=f"{stamp.isoformat()}:{digest[:12]}" if stamp else digest,
        content_sha256=digest,
        reuse_policy="licensed_shared" if provider == "istfin" else "public_factual",
        retention_mode="full_structured",
        title=title,
        url=url,
        raw_payload=raw,
        published_at=published_at,
        **fields,
    )


def is_material_kap_disclosure(item: Row) -> bool:
    """Whether a KAP disclosure is likely to move a company's facts or thesis."""
    disclosure_type = str(item.get("type") or item.get("disclosure_type") or "").upper()
    if disclosure_type in ("FR", "CA"):
        return True
    if disclosure_type != "ODA":
        return False
    title = str(item.get("title") or "").casefold()
    return any(marker.casefold() in title for marker in _MATERIAL_ODA_TITLES)


def condense_disclosure_content(content_blocks: list[Row], limit: int = 2500) -> str:
    """Flatten KAP content blocks into bounded text with labels kept as context."""
    parts = []
    for block in content_blocks:
        if not isinstance(block, Mapping):
            continue
        text = " ".join(
            str(block[key]).strip()
            for key in ("label", "value")
            if block.get(key) not in (None, "")
        )
        if text:
            parts.append(text)
    return "\n".join(parts)[:limit].strip()


def normalize_istfin_disclosures(
    symbol: str | None,
    items: list[Row],
    *,
    actor_kind: str = "on_demand",
    covered_from: datetime | None = None,
    covered_through: datetime | None = None,
    cursor_state: Row | None = None,
    checked_at: datetime | None = None,
) -> IngestBatch:
    subject = bist_key(symbol) if symbol else "global:kap"
    entities = {subject: bist_entity(subject)} if symbol and items else {}
    sources, events = [], []
    for item in items:
        filing_id = str(item["id"])
        if not filing_id.isascii() or not filing_id.isdecimal() or int(filing_id) < 1:
            raise ValueError("Invalid KAP disclosure ID")
        published = _stamp(item.get("published_at") or item.get("publishedAt"))
        updated = _stamp(item.get("updated_at") or item.get("updatedAt"))
        if published is None:
            raise ValueError("Missing KAP publication date")
        title = item.get("title") or f"KAP disclosure {filing_id}"
        disclosure_type = str(item.get("type") or "").upper()
        tags = {bist_key(tag) for tag in item.get("symbols") or ()}
        if not tags and symbol:
            tags.add(subject)
        keys = tuple(sorted(tags))
        entities.update((key, bist_entity(key)) for key in keys if key not in entities)
        has_content = "content" in item
        body = condense_disclosure_content(item.get("content") or []) if has_content else ""
        raw = {
            "id": filing_id,
            "title": title,
            "type": disclosure_type,
            "symbols": list(keys),
            "published_at": published.isoformat(),
            "updated_at": updated.isoformat() if updated else None,
            "summary": body or item.get("summary") or "",
            "is_update": bool(item.get("is_update", item.get("isUpdate", False))),
            "is_correction": bool(item.get("is_correction", item.get("isCorrection", False))),
        }
        if has_content:
            raw["body"] = body
        raw.update({key: item[key] for key in ("content", "attachments") if key in item})
        source = _source(
            "istfin",
            "kap_disclosure",
            filing_id,
            title,
            raw,
            url=f"https://www.kap.org.tr/tr/Bildirim/{filing_id}",
            published_at=published,
            updated_at=updated,
            is_update=raw["is_update"],
            is_correction=raw["is_correction"],
            disclosure_type=disclosure_type,
            entity_keys=keys,
        )
        sources.append(source)
        events.append(
            EventInput(
                primary_filing_key=f"kap:{filing_id}",
                event_kind={"FR": "earnings", "CA": "corporate_action"}.get(
                    disclosure_type, "filing"
                ),
                disclosure_type=disclosure_type,
                title=title,
                summary=raw["summary"],
                event_at=published,
                entities=tuple(EventEntityInput(entity_key=key) for key in keys),
                sources=(EventSourceInput(source_key=source.key, is_primary=True),),
            )
        )
    return IngestBatch(
        actor_kind=actor_kind,
        summary=f"KAP disclosures for {subject}",
        coverage=CoverageWindow(
            provider="istfin",
            data_family="kap_disclosures",
            subject_key=subject,
            covered_from=covered_from,
            covered_through=covered_through,
            cursor_state=cursor_state,
        ),
        checked_at=checked_at,
        entities=tuple(entities.values()),
        source_revisions=tuple(sources),
        events=tuple(events),
    )


def _metric(
    *,
    key: str,
    metric: str,
    day: date,
    value: Decimal | None,
    provider: str,
    kind: str,
    basis: str,
    unit: str,
    url: str,
    period_type: str = "instant",
    period_start: date | None = None,
    reason: str | None = None,
    details: Row | None = None,
) -> tuple[SourceRevisionInput, ObservationInput]:
    value_text = format(value, "f") if value is not None else None
    if value_text and "." in value_text:
        value_text = value_text.rstrip("0").rstrip(".")
    raw = {"date": day.isoformat(), "metric": metric, "value": value_text, **(details or {})}
    source = _source(
        provider,
        kind,
        f"{key}:{basis}:{period_type}:{day}:{metric}",
        f"{key} {metric.replace('_', ' ')} for {day}",
        raw,
        url=url,
    )
    return source, ObservationInput(
        entity_key=key,
        metric_key=metric,
        period_type=period_type,
        period_start=period_start,
        period_end=day,
        reporting_basis=basis,
        status="inapplicable" if reason else "missing" if value is None else "available",
        inapplicable_reason=reason,
        value_numeric=value,
        unit=unit,
        currency="TRY" if unit == "TRY" else None,
        source_key=source.key,
    )


def _metric_batch(
    family: str,
    provider: str,
    entity: EntityInput,
    metrics: list[tuple[SourceRevisionInput, ObservationInput]],
    *,
    actor_kind: str,
    checked_at: datetime | None,
    covered_from: datetime | None = None,
    covered_through: datetime | None = None,
) -> IngestBatch:
    return IngestBatch(
        actor_kind=actor_kind,
        summary=f"{family.replace('_', ' ').capitalize()} for {entity.canonical_key}",
        coverage=CoverageWindow(
            provider=provider,
            data_family=family,
            subject_key=entity.canonical_key,
            covered_from=covered_from,
            covered_through=covered_through or checked_at,
        ),
        checked_at=checked_at,
        entities=(entity,) if metrics else (),
        source_revisions=tuple(source for source, _ in metrics),
        observations=tuple(observation for _, observation in metrics),
    )


def normalize_istfin_ratios(
    symbol: str,
    rows: list[Row],
    *,
    actor_kind: str = "on_demand",
    covered_from: datetime | None = None,
    covered_through: datetime | None = None,
    checked_at: datetime | None = None,
) -> IngestBatch:
    key = bist_key(symbol)
    url = f"https://api.istfin.com/v1/ratios/{key.removeprefix('XIST:')}"
    metrics = []
    for row in rows:
        day = _day(row.get("day") or row["date"])
        values = row.get("values", row)
        details = {
            "as_of_quarter": row.get("as_of_quarter", row.get("asOfQuarter")),
            "as_of_source": row.get("as_of_source", row.get("asOfSource")),
        }
        for native, metric in _RATIO_KEYS.items():
            if native in values:
                metrics.append(
                    _metric(
                        key=key,
                        metric=metric,
                        day=day,
                        value=_number(values[native]),
                        provider="istfin",
                        kind="ratio_series",
                        basis="istfin_ratio",
                        unit="multiple",
                        url=url,
                        details=details,
                    )
                )
    return _metric_batch(
        "daily_ratios",
        "istfin",
        bist_entity(key),
        metrics,
        actor_kind=actor_kind,
        checked_at=checked_at,
        covered_from=covered_from
        or (_stamp(min(obs.period_end for _, obs in metrics)) if metrics else None),
        covered_through=covered_through
        or (_stamp(max(obs.period_end for _, obs in metrics)) if metrics else None),
    )


_FINANCIAL_SECTOR_RE = re.compile(
    r"\b(?:bank\w*|sigorta\w*|insur\w*|finans\w*|financ\w*|leasing|"
    r"faktoring|yatirim ortak\w*|menkul\w*|araci kurum\w*|emeklilik)\b"
)
# KAP's umbrella "MALİ KURULUŞLAR" sector covers both UFRS banks/insurers and XI_29 GYOs/holdings.
_AMBIGUOUS_FINANCIAL_SECTOR_RE = re.compile(r"\bmali kurulus\w*\b")
_FLOW_METRICS = ("revenue", "operating_profit", "net_income", "ebitda")


def _financial_sector(sector: str | None) -> bool:
    return bool(sector and _FINANCIAL_SECTOR_RE.search(bist_data.normalize_statement_label(sector)))


def _ambiguous_financial_sector(sector: str | None) -> bool:
    return bool(
        sector
        and _AMBIGUOUS_FINANCIAL_SECTOR_RE.search(bist_data.normalize_statement_label(sector))
    )


def resolve_bist_reporting_group(
    ticker: str,
    *,
    financial_group: str | None = None,
    sector: str | None = None,
    explicit_group: bool = False,
    get_info: Callable[[str], Mapping[str, Any]] | None = None,
    get_kap_details: Callable[[str], Mapping[str, Any]] | None = None,
    get_financial_index_members: Callable[[], Collection[str]] | None = None,
) -> tuple[str | None, str | None]:
    """Resolve BIST reporting group ('UFRS' vs 'XI_29') without guessing on missing metadata."""
    if financial_group in ("XI_29", "UFRS") and (
        explicit_group or not (financial_group == "UFRS" and _ambiguous_financial_sector(sector))
    ):
        return financial_group, sector

    code = ticker.strip().upper().removeprefix("XIST:").removesuffix(".IS")
    resolved_sector = sector.strip() if isinstance(sector, str) and sector.strip() else None
    industry: str | None = None

    if resolved_sector is None and get_kap_details is not None:
        try:
            raw_sector = get_kap_details(code).get("sector")
            if isinstance(raw_sector, str) and raw_sector.strip():
                resolved_sector = raw_sector.strip()
        except Exception as exc:
            _LOG.warning("Wiki KAP sector lookup failed for %s (%s)", code, type(exc).__name__)

    if (resolved_sector is None or industry is None) and get_info is not None:
        try:
            info = get_info(code)
            raw_sector = info.get("sector")
            raw_industry = info.get("industry")
            if resolved_sector is None and isinstance(raw_sector, str) and raw_sector.strip():
                resolved_sector = raw_sector.strip()
            if isinstance(raw_industry, str) and raw_industry.strip():
                industry = raw_industry.strip()
        except Exception as exc:
            _LOG.warning("Wiki ticker info lookup failed for %s (%s)", code, type(exc).__name__)

    combined = " ".join(part for part in (resolved_sector, industry) if part)
    if _financial_sector(combined):
        return "UFRS", resolved_sector or industry

    index_lookup_failed = False
    if get_financial_index_members is not None:
        try:
            members = {
                str(m).strip().upper().removeprefix("XIST:").removesuffix(".IS")
                for m in get_financial_index_members()
            }
            if code in members:
                return "UFRS", resolved_sector or "Financials"
        except Exception as exc:
            index_lookup_failed = True
            _LOG.warning("Wiki financial index lookup failed for %s (%s)", code, type(exc).__name__)

    if _ambiguous_financial_sector(combined):
        return None, resolved_sector

    if resolved_sector and not index_lookup_failed:
        return "XI_29", resolved_sector
    return None, resolved_sector


def _period_end(value: str | date) -> date:
    if match := _PERIOD.fullmatch(str(value)):
        year, quarter = match.groups()
        month = int(quarter) * 3 if quarter else 12
        return date(int(year), month, calendar.monthrange(int(year), month)[1])
    return _day(value)


def _statement_values(rows: Sequence[Row]) -> dict[date, dict[str, Decimal]]:
    by_period: dict[date, dict[str, Decimal]] = defaultdict(dict)
    ranks: dict[tuple[date, str], int] = {}
    labels = {
        text: (key, rank)
        for key, aliases in _STATEMENT_LABELS.items()
        for rank, text in enumerate(aliases)
    }

    def add(day: date, field: str, rank: int, value: Any) -> None:
        values = by_period[day]
        number = _number(value)
        if number is not None and rank < ranks.get((day, field), len(labels)):
            values[field] = number
            ranks[day, field] = rank

    section = ""
    for row in rows:
        if item := row.get("Item"):
            normalized = bist_data.normalize_statement_label(item)
            if normalized in (
                "donen varliklar",
                "duran varliklar",
                "kisa vadeli yukumlulukler",
                "uzun vadeli yukumlulukler",
            ):
                section = normalized
            field = labels.get(normalized)
            if field is None:
                if normalized == "finansal borclar":
                    field = (
                        ("long_debt", len(labels) - 1)
                        if section == "uzun vadeli yukumlulukler"
                        else ("short_debt", len(labels) - 1)
                    )
                elif normalized == "kisa vadeli finansal borclar":
                    field = ("short_debt", len(labels) - 1)
                elif normalized == "uzun vadeli finansal borclar":
                    field = ("long_debt", len(labels) - 1)
                elif normalized == "kisa vadeli finansal yatirimlar" or (
                    normalized == "finansal yatirimlar" and section in ("", "donen varliklar")
                ):
                    field = ("short_investments", 0)
            for column, value in row.items():
                if _PERIOD.fullmatch(column):
                    day = _period_end(column)
                    by_period.setdefault(day, {})
                    if value is not None and field is not None:
                        add(day, *field, value)
        elif period := row.get("period_end") or row.get("period") or row.get("date"):
            day = _period_end(period)
            by_period.setdefault(day, {})
            for field in (*_STATEMENT_LABELS, "short_investments"):
                add(day, field, 0, row.get(field))
    return by_period


def _derive_quarterly_flow(
    day: date,
    periods: dict[date, dict[str, Decimal]],
    metrics: Sequence[str],
) -> tuple[dict[str, Decimal], dict[str, Row], date]:
    values = periods.get(day, {})
    if day.month != 12:
        curated = {metric: values[metric] for metric in metrics if metric in values}
        return curated, {}, date(day.year, 1, 1)

    # Is Yatirim December tables report full-year cumulative totals, not standalone Q4.
    nine_month = periods.get(date(day.year, 9, 30), {})
    curated: dict[str, Decimal] = {}
    details: dict[str, Row] = {}
    for metric in metrics:
        if metric in values and metric in nine_month:
            curated[metric] = values[metric] - nine_month[metric]
            details[metric] = {
                "derived_q4": True,
                "full_year": str(values[metric]),
                "nine_month": str(nine_month[metric]),
            }
    return curated, details, date(day.year, 10, 1)


def normalize_bist_statements(
    symbol: str,
    *,
    financial_group: str | None,
    sector: str | None,
    income_rows: list[Row],
    balance_rows: Sequence[Row] = (),
    cash_flow_rows: Sequence[Row] = (),
    cadence: str = "quarterly",
    actor_kind: str = "on_demand",
    checked_at: datetime | None = None,
) -> IngestBatch:
    key = bist_key(symbol)
    basis = financial_group or "XI_29"
    financial = basis == "UFRS" or _financial_sector(sector)
    period_type = {"quarterly": "quarter", "annual": "annual"}[cadence]
    url = _STATEMENT_URL.format(ticker=key.removeprefix("XIST:"))
    income, balance = _statement_values(income_rows), _statement_values(balance_rows)
    cash = _statement_values(cash_flow_rows)
    metrics = []
    for day in sorted(income.keys() | balance.keys() | cash.keys()):
        bal_values = balance.get(day, {})
        inc_values = income.get(day, {})
        cash_values = cash.get(day, {})
        values = {**bal_values, **inc_values, **cash_values}
        if cadence == "quarterly":
            curated, details, flow_start = _derive_quarterly_flow(day, income, _FLOW_METRICS)
            cash_curated, cash_details, _ = _derive_quarterly_flow(day, cash, _CASH_FLOW_INPUTS)
            curated.update(cash_curated)
            details.update(cash_details)
        else:
            curated = {metric: values[metric] for metric in _FLOW_METRICS if metric in values}
            curated.update(
                (metric, cash_values[metric])
                for metric in _CASH_FLOW_INPUTS
                if metric in cash_values
            )
            details = {}
            flow_start = date(day.year, 1, 1)

        if "operating_cash_flow" in curated and "capex" in curated:
            curated["free_cash_flow"] = curated["operating_cash_flow"] - abs(curated["capex"])
            details["free_cash_flow"] = {
                "operating_cash_flow": str(curated["operating_cash_flow"]),
                "capex": str(curated["capex"]),
            }

        if "net_debt" in values:
            curated["net_debt"] = values["net_debt"]
        if "net_debt" not in curated and {"cash", "short_debt", "long_debt"} <= values.keys():
            debt_fields = tuple(
                field
                for field in ("short_debt", "current_long_debt", "long_debt")
                if field in values
            )
            total_cash = values["cash"] + values.get("short_investments", Decimal(0))
            total_borrowings = sum((values[field] for field in debt_fields), Decimal(0))
            curated["net_debt"] = total_borrowings - total_cash
            details["net_debt"] = {
                **{field: str(values[field]) for field in debt_fields},
                "cash": str(total_cash),
                "borrowings": str(total_borrowings),
            }

        if financial and (inc_values or cadence == "annual" or day.month != 12):
            curated["operating_margin"] = None
        elif (
            not financial
            and curated.get("revenue")
            and "operating_profit" in curated
            and (cadence == "annual" or day.month != 12 or "revenue" in details)
        ):
            curated["operating_margin"] = curated["operating_profit"] / curated["revenue"]
            details["operating_margin"] = {
                field: str(curated[field]) for field in ("revenue", "operating_profit")
            }
            if cadence == "quarterly" and day.month == 12:
                details["operating_margin"]["derived_q4"] = True

        for metric, value in curated.items():
            margin = metric == "operating_margin"
            is_flow = metric in _FLOW_METRICS or margin or metric in _CASH_FLOW_METRICS
            metrics.append(
                _metric(
                    key=key,
                    metric=metric,
                    day=day,
                    value=value,
                    provider="borsapy",
                    kind="statement",
                    basis=basis,
                    unit="ratio" if margin else "TRY",
                    url=url,
                    period_type=period_type,
                    period_start=flow_start if is_flow else None,
                    reason=_FINANCIAL_REASON if margin and financial else None,
                    details=details.get(metric),
                )
            )
    return _metric_batch(
        "financial_statements",
        "borsapy",
        bist_entity(key, sector=sector, financial_group=financial_group),
        metrics,
        actor_kind=actor_kind,
        checked_at=checked_at,
    )


def normalize_bist_prices(
    symbol: str,
    rows: list[Row],
    *,
    actor_kind: str = "on_demand",
    checked_at: datetime | None = None,
) -> IngestBatch:
    key = bist_key(symbol)
    url = _PRICE_URL.format(ticker=key.removeprefix("XIST:"))
    metrics = []
    for row in rows:
        day = _day(row.get("date") or row["Date"])
        value = _number(row.get("close", row.get("Close")))
        if value is None or value <= 0:
            raise ValueError("Invalid BIST closing price")
        metrics.append(
            _metric(
                key=key,
                metric="close_price_adj",
                day=day,
                value=value,
                provider="borsapy",
                kind="price_series",
                basis="market_bar_split_adj",
                unit="TRY",
                url=url,
            )
        )
    return _metric_batch(
        "daily_prices",
        "borsapy",
        bist_entity(key),
        metrics,
        actor_kind=actor_kind,
        checked_at=checked_at,
        covered_from=_stamp(min(obs.period_end for _, obs in metrics)) if metrics else None,
        covered_through=_stamp(max(obs.period_end for _, obs in metrics)) if metrics else None,
    )


def _provider_failure(provider: str, family: str) -> ToolError:
    return ToolError(
        f"{provider} could not refresh {family}.", code="wiki_provider_error", retry="later"
    )


def normalize_bist_index_roster(
    index_symbol: str,
    members: list[Row],
    *,
    as_of_date: date | None = None,
    existing_members: Mapping[str, date] | None = None,
    actor_kind: str = "on_demand",
    checked_at: datetime | None = None,
) -> IngestBatch:
    key = bist_key(index_symbol)
    if not members:
        raise ToolError(f"borsapy returned no index constituents for {key}.")
    checked_at = checked_at or utc_now()
    as_of_date = as_of_date or _day(checked_at)
    existing = existing_members or {}
    ticker = key.removeprefix("XIST:")
    index = replace(
        bist_entity(key, name="BIST 100" if ticker == "XU100" else f"BIST {ticker} index"),
        entity_kind="index",
    )
    entities = {}
    for member in members:
        symbol = member.get("symbol")
        if not isinstance(symbol, str):
            raise ToolError(f"borsapy returned an invalid index constituent for {key}.")
        member_key = bist_key(symbol)
        if member_key == key:
            raise ToolError(f"borsapy returned {key} as its own constituent.")
        name = member.get("name")
        entities[member_key] = bist_entity(
            member_key, name=name.strip() if isinstance(name, str) else None
        )
    active = sorted(entities)
    if any(start > as_of_date for start in existing.values()):
        raise ToolError(f"The index roster date precedes an active membership for {key}.")
    raw = {"members": [{"symbol": item, "name": entities[item].name} for item in active]}
    source = replace(
        _source(
            "borsapy",
            "index_roster",
            key,
            f"{index.name} constituents",
            raw,
            url=_PRICE_URL.format(ticker=ticker),
        ),
        reuse_policy="licensed_shared",
    )
    return IngestBatch(
        actor_kind=actor_kind,
        summary=f"Index roster for {key}",
        coverage=CoverageWindow(
            provider="borsapy",
            data_family="index_roster",
            subject_key=key,
            covered_from=_stamp(as_of_date),
            covered_through=checked_at,
        ),
        checked_at=checked_at,
        entities=(index, *(entities[item] for item in active)),
        source_revisions=(source,),
        universe_memberships=tuple(
            UniverseMembershipInput(
                universe_key=key,
                member_key=item,
                effective_from=existing.get(item, as_of_date),
                effective_to=None if item in entities else as_of_date,
                source_key=source.key,
            )
            for item in sorted(entities.keys() | existing.keys())
        ),
    )


async def fetch_bist_index_roster_batch(
    index_symbol: str = "XIST:XU100",
    *,
    existing_members: Mapping[str, date] | None = None,
    fetch: Callable[[str], Awaitable[list[Row]]] | None = None,
) -> IngestBatch:
    key = bist_key(index_symbol)
    ticker = key.removeprefix("XIST:")
    checked_at = utc_now()

    def load(bp: Any) -> list[Row]:
        from borsapy._providers.bist_index import BistIndexProvider
        from borsapy.cache import Cache

        # The shared borsapy provider keeps its CSV for the life of the process.
        index = bp.Index(ticker)
        with BistIndexProvider() as provider:
            provider._cache = Cache()
            index._bist_index = provider
            return index.components

    try:
        members = (
            await fetch(key) if fetch is not None else await bist.run(key, "index roster", load)
        )
        return normalize_bist_index_roster(
            key, members, existing_members=existing_members, checked_at=checked_at
        )
    except ToolError:
        raise
    except Exception:
        raise _provider_failure("borsapy", "index roster") from None


async def fetch_istfin_kap_batch(
    symbol: str,
    *,
    fetch: Callable[[istfin.NewsRequest], Awaitable[istfin.NewsOutput]] | None = None,
    timeout_s: float = 8,
    cursor_state: Mapping[str, Any] | None = None,
) -> IngestBatch:
    fetch = fetch or istfin.fetch_news
    checked_at = utc_now()
    if (
        isinstance(cursor_state, Mapping)
        and cursor_state.get("next_cursor") is not None
        and cursor_state.get("start")
        and cursor_state.get("end")
    ):
        cursor: int | None = int(cursor_state["next_cursor"])
        start = date.fromisoformat(str(cursor_state["start"]))
        end = date.fromisoformat(str(cursor_state["end"]))
    else:
        end = checked_at.astimezone(bist.istanbul()).date()
        start = end - timedelta(days=29)
        cursor = None
    items, error = [], None
    more = False
    try:
        async with asyncio.timeout(timeout_s):
            for _ in range(3):
                page = await fetch(
                    istfin.NewsRequest(
                        symbols=[bist_key(symbol)], start=start, end=end, cursor=cursor, limit=100
                    )
                )
                items.extend(row.model_dump(mode="json") for row in page.items)
                more = page.next_cursor is not None
                if not more:
                    break
                if cursor == page.next_cursor:
                    raise ToolError("IstFin repeated a KAP page cursor.", code="wiki_partial")
                cursor = page.next_cursor
    except TimeoutError:
        error = ToolError("IstFin KAP refresh timed out.", code="wiki_timeout", retry="later")
    except Exception as exc:
        error = (
            exc if isinstance(exc, ToolError) else _provider_failure("IstFin", "KAP disclosures")
        )
    if error and not items:
        raise error from None
    if more and error is None:
        error = ToolError("The KAP page limit was reached.", code="wiki_partial")
    next_cursor_state = (
        {"next_cursor": cursor, "start": start.isoformat(), "end": end.isoformat()} if error else {}
    )
    completed_through: datetime | None = None
    if error is None:
        today_trt = checked_at.astimezone(bist.istanbul()).date()
        completed_through = (
            datetime.combine(end, time(23, 59, 59), bist.istanbul()).astimezone(UTC)
            if end < today_trt
            else checked_at
        )
    try:
        batch = normalize_istfin_disclosures(
            symbol,
            items,
            covered_from=_stamp(start) if error is None else None,
            covered_through=completed_through,
            cursor_state=next_cursor_state,
            checked_at=checked_at,
        )
    except (KeyError, TypeError, ValueError):
        raise _provider_failure("IstFin", "KAP disclosures") from None
    return (
        replace(
            batch,
            coverage=replace(
                batch.coverage,
                error_code=error.code or "wiki_provider_error",
                error_message=str(error),
            ),
        )
        if error
        else batch
    )


async def fetch_istfin_ratios_batch(
    symbol: str,
    *,
    fetch: Callable[[istfin.RatiosRequest], Awaitable[istfin.RatiosOutput]] | None = None,
) -> IngestBatch:
    fetch = fetch or istfin.fetch_ratios
    checked_at = utc_now()
    end = _latest_close(checked_at.astimezone(bist.istanbul())).date()
    try:
        req = istfin.RatiosRequest(
            symbol=bist_key(symbol),
            start=end - timedelta(days=7),
            end=end,
            metrics=list(_RATIO_KEYS),
        )
        out = await fetch(req)
        batch = normalize_istfin_ratios(
            symbol,
            [row.model_dump(mode="json") for row in out.rows],
            covered_from=_stamp(out.coverage.queried_from),
            covered_through=_stamp(out.coverage.queried_to),
            checked_at=checked_at,
        )
        if batch.observations:
            latest_day = max(obs.period_end for obs in batch.observations)
            coverage = replace(batch.coverage, covered_through=_stamp(latest_day))
            if latest_day < end:
                coverage = replace(
                    coverage,
                    error_code="missing_latest_session",
                    error_message=(
                        f"Latest BIST ratios for {end.isoformat()} are not yet available from "
                        "IstFin."
                    ),
                )
            return replace(batch, coverage=coverage)
    except ToolError:
        raise
    except Exception:
        raise _provider_failure("IstFin", "daily ratios") from None
    raise ToolError(f"IstFin returned no supported daily ratios for {req.symbol}.")


async def _fetch_statements(
    key: str,
    financial_group: str | None,
    sector: str | None,
    *,
    explicit_group: bool = False,
) -> tuple[list[Row], list[Row], list[Row], str | None, str | None]:
    ticker = key.removeprefix("XIST:")

    def load(bp: Any) -> tuple[list[Row], list[Row], list[Row], str | None, str | None]:
        from borsapy._providers.isyatirim import get_isyatirim_provider
        from borsapy._providers.kap import get_kap_provider

        def financial_members() -> list[str]:
            members: list[str] = []
            for index_code in ("XBANK", "XSGRT"):
                try:
                    members.extend(bp.Index(index_code).component_symbols)
                except Exception:
                    continue
            return members

        group, resolved_sector = resolve_bist_reporting_group(
            ticker,
            financial_group=financial_group,
            sector=sector,
            explicit_group=explicit_group,
            get_info=lambda sym: bp.Ticker(sym).info.todict(),
            get_kap_details=lambda sym: get_kap_provider().get_company_details(sym),
            get_financial_index_members=financial_members,
        )
        provider = get_isyatirim_provider()
        periods = provider._get_periods(utc_now().year, True, count=8)

        def read_group(candidate: str) -> tuple[list[Row], list[Row], list[Row]]:
            income, balance, cash_flow = [], [], []
            statement_types = (
                (("income_stmt", income), ("balance_sheet", balance))
                if candidate == "UFRS"
                else (("income_stmt", income), ("balance_sheet", balance), ("cashflow", cash_flow))
            )
            # Each request can hold four quarters. Include the prior-year comparison periods.
            for offset in range(0, len(periods), 4):
                args = {
                    "symbol": ticker,
                    "financial_group": candidate,
                    "periods": periods[offset : offset + 4],
                    "quarterly": True,
                }
                # Direct requests recheck statements after filing invalidation.
                for statement_type, rows in statement_types:
                    frame = provider._fetch_financial_table(**args, statement_type=statement_type)
                    rows.extend(bist_data._rows(frame))
            return income, balance, cash_flow

        if group is None:
            available = {}
            for candidate in ("XI_29", "UFRS"):
                rows = read_group(candidate)
                if any(rows):
                    available[candidate] = rows
            if not available:
                raise ToolError(
                    f"No financial statement rows are available for {key}.",
                    code="wiki_statements_unavailable",
                )
            if len(available) > 1:
                raise ToolError(
                    f"Both reporting groups contain statements for {key}. Specify financial_group.",
                    code="wiki_ambiguous_reporting_group",
                )
            group, (income, balance, cash_flow) = available.popitem()
        else:
            income, balance, cash_flow = read_group(group)
        return income, balance, cash_flow, group, resolved_sector

    return await bist.run(key, "financial statements", load)


async def fetch_bist_statements_batch(
    symbol: str,
    *,
    financial_group: str | None = None,
    sector: str | None = None,
    explicit_group: bool = False,
    fetch: Callable[
        [str, str | None, str | None],
        Awaitable[
            tuple[list[Row], list[Row], list[Row], str | None, str | None]
            | tuple[list[Row], list[Row], str | None, str | None]
        ],
    ]
    | None = None,
) -> IngestBatch:
    checked_at = utc_now()
    key = bist_key(symbol)
    try:
        fetched = (
            await fetch(key, financial_group, sector)
            if fetch is not None
            else await _fetch_statements(
                key, financial_group, sector, explicit_group=explicit_group
            )
        )
        if len(fetched) == 5:
            income, balance, cash_flow, group, sector = fetched
        else:
            income, balance, group, sector = fetched
            cash_flow = []
        quarterly = normalize_bist_statements(
            key,
            financial_group=group,
            sector=sector,
            income_rows=income,
            balance_rows=balance,
            cash_flow_rows=cash_flow,
            checked_at=checked_at,
        )
        # The provider's December statements contain full-year figures.
        annual_income, annual_balance, annual_cash_flow = (
            [
                {"period_end": day, **values}
                for day, values in _statement_values(rows).items()
                if day.month == 12 and values
            ]
            for rows in (income, balance, cash_flow)
        )
        annual = normalize_bist_statements(
            key,
            financial_group=group,
            sector=sector,
            income_rows=annual_income,
            balance_rows=annual_balance,
            cash_flow_rows=annual_cash_flow,
            cadence="annual",
            checked_at=checked_at,
        )
        observations = quarterly.observations + annual.observations
        if observations:
            entities = quarterly.entities or annual.entities
            source_revisions = tuple(
                {s.key: s for s in (*quarterly.source_revisions, *annual.source_revisions)}.values()
            )
            return replace(
                quarterly,
                entities=entities,
                observations=observations,
                source_revisions=source_revisions,
            )
    except ToolError:
        raise
    except Exception:
        raise _provider_failure("borsapy", "financial statements") from None
    raise ToolError(f"borsapy returned no supported financial statement metrics for {key}.")


async def fetch_bist_prices_batch(
    symbol: str,
    *,
    fetch: Callable[[str, date, date], Awaitable[tuple[list[Row], bool]]] | None = None,
) -> IngestBatch:
    fetch = fetch or bist.fetch_daily
    checked_at = utc_now()
    key = bist_key(symbol)
    end = _latest_close(checked_at.astimezone(bist.istanbul())).date()
    try:
        rows, is_index = await fetch(key.removeprefix("XIST:"), end - timedelta(days=7), end)
        if rows and not is_index:
            batch = normalize_bist_prices(key, rows, checked_at=checked_at)
            latest_day = max(obs.period_end for obs in batch.observations)
            if latest_day < end:
                return replace(
                    batch,
                    coverage=replace(
                        batch.coverage,
                        covered_through=_stamp(latest_day),
                        error_code="missing_latest_session",
                        error_message=(
                            f"Latest BIST close for {end.isoformat()} is not yet available from "
                            "borsapy."
                        ),
                    ),
                )
            return batch
    except ToolError:
        raise
    except Exception:
        raise _provider_failure("borsapy", "daily prices") from None
    raise ToolError(f"borsapy returned no company price bars for {key}.")
