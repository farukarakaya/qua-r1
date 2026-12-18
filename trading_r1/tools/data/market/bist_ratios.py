# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Point-in-time multiples for supported public TRY statements."""

import asyncio
from contextlib import suppress
from datetime import date, datetime, time

import httpx

from trading_r1.contract.spec import ToolError
from trading_r1.tools.compute.valuation.historical import MarketValue, multiples
from trading_r1.tools.data import bist
from trading_r1.tools.data.market.bist_schemas import RatiosRequest, ticker, window
from trading_r1.tools.data.market.kap_financials import comparative_filing_from_kap, filing_from_kap

_HISTORY = "https://www.isyatirim.com.tr/_layouts/15/IsYatirim.Website/Common/Data.aspx/HisseTekil"
_MAX_REPORTS = 24
_DETAIL_CONCURRENCY = 4


async def _market_values(code: str, start: date, end: date) -> list[MarketValue]:
    params = {
        "hisse": code,
        "startdate": start.strftime("%d-%m-%Y"),
        "enddate": end.strftime("%d-%m-%Y"),
    }
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.get(_HISTORY, params=params)
            response.raise_for_status()
            data = response.json()
        if not data["ok"] or not isinstance(data["value"], list):
            raise ValueError
        prices = {}
        now = datetime.now(bist.istanbul())
        for row in data["value"]:
            day = datetime.strptime(row["HGDG_TARIH"], "%d-%m-%Y").date()
            if row["HGDG_HS_KODU"] != code or not start <= day <= end or day in prices:
                raise ValueError
            at = datetime.combine(day, time(18, 15), bist.istanbul())
            if at <= now:
                prices[day] = MarketValue(
                    at=at,
                    market_cap_try=row["PD"],
                    source=f"{_HISTORY}?hisse={code}&startdate={day:%d-%m-%Y}&enddate={day:%d-%m-%Y}",
                )
        return [prices[d] for d in sorted(prices)]
    except (KeyError, TypeError, ValueError, httpx.HTTPError):
        raise ToolError("İş Yatırım historical market values unavailable or invalid.") from None


def _select_reports(reports: list[dict], first_at: datetime, *, need_peg: bool) -> list[dict]:
    """Select only the KAP reports whose periods can affect the requested trading window."""
    if not reports:
        return []
    in_window = [r for r in reports if datetime.fromisoformat(r["published_at"]) > first_at]
    before_window = [r for r in reports if datetime.fromisoformat(r["published_at"]) <= first_at]
    active_periods: set[tuple[int, int]] = set()
    for r in in_window:
        if r.get("year") and r.get("quarter") in (1, 2, 3, 4):
            active_periods.add((int(r["year"]), int(r["quarter"])))
    if before_window:
        # Include the latest period visible at first_at (all scopes/revisions for that period).
        lead = before_window[0]
        if lead.get("year") and lead.get("quarter") in (1, 2, 3, 4):
            active_periods.add((int(lead["year"]), int(lead["quarter"])))

    if not active_periods:
        return reports[:_MAX_REPORTS]

    needed_periods = set(active_periods)
    for year, quarter in list(active_periods):
        if quarter != 4:
            needed_periods.add((year - 1, 4))
            if need_peg:
                needed_periods.add((year - 1, quarter))
                needed_periods.add((year - 2, 4))

    selected = [
        r
        for r in reports
        if r.get("year")
        and r.get("quarter") in (1, 2, 3, 4)
        and (int(r["year"]), int(r["quarter"])) in needed_periods
    ]
    return selected[:_MAX_REPORTS]


async def calculate(req: RatiosRequest, *, fetch_detail=None) -> list[dict]:
    code = ticker(req.symbol)
    start, end = window(req.start, req.end, 120, 366)
    values = (await _market_values(code, start, end))[-req.limit :]
    if not values:
        raise ToolError("No completed trading sessions with market values in this window.")

    oldest_day = values[0].at.date()
    need_peg = "peg" in req.metrics
    report_start = date(oldest_day.year - (3 if need_peg else 2), 1, 1)

    def list_reports(bp):
        return bp.kap_financial_reports(code, start=report_start, end=end)

    raw_reports = await bist.run(code, "financial reports", list_reports)
    reports = sorted(
        (
            r
            for r in raw_reports
            if r["title"] == "Finansal Rapor"
            and code in r["symbols"]
            and datetime.fromisoformat(r["published_at"]) <= values[-1].at
        ),
        key=lambda r: (r["published_at"], r["id"]),
        reverse=True,
    )
    selected = _select_reports(reports, values[0].at, need_peg=need_peg)

    sem = asyncio.Semaphore(_DETAIL_CONCURRENCY)

    async def load_detail(disclosure_id: int) -> dict:
        async with sem:
            if fetch_detail is not None:
                return await fetch_detail(disclosure_id)
            return await bist.run(
                str(disclosure_id), "KAP disclosure", lambda bp: bp.kap_disclosure(disclosure_id)
            )

    details = await asyncio.gather(*(load_detail(report["id"]) for report in selected))

    filings = []
    first_error: ToolError | None = None
    for report, detail in zip(selected, details, strict=True):
        if (
            detail["id"] != report["id"]
            or code not in detail["symbols"]
            or datetime.fromisoformat(detail["published_at"])
            != datetime.fromisoformat(report["published_at"])
        ):
            raise ToolError("KAP report identity or publication time changed.")
        # Keep each publication vintage distinct; interim rebasing uses point-in-time data only.
        try:
            filing = filing_from_kap(detail, basis=detail["url"])
        except (KeyError, TypeError, ValueError):
            if first_error is None:
                first_error = ToolError(
                    "Unsupported KAP statement period, format or reporting basis."
                )
            continue
        if filing.equity is None and filing.earnings is None:
            if first_error is None:
                first_error = ToolError("No supported attributable TRY statement values.")
            continue
        filings.append(filing)
        with suppress(ValueError):
            filings.append(
                comparative_filing_from_kap(detail, basis=filing.basis, sector=filing.sector)
            )

    if not filings:
        if first_error is not None:
            raise first_error
        raise ToolError("No supported KAP statement published by the requested closes.")
    return [multiples(value, filings, []) for value in values]
