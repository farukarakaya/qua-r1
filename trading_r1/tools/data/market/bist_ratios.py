# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Point-in-time multiples for supported public TRY statements."""

from contextlib import suppress
from datetime import date, datetime, time

import httpx

from trading_r1.contract.spec import ToolError
from trading_r1.tools.compute.valuation.historical import MarketValue, multiples
from trading_r1.tools.data import bist
from trading_r1.tools.data.market.bist_schemas import RatiosRequest, ticker, window
from trading_r1.tools.data.market.kap_financials import comparative_filing_from_kap, filing_from_kap

_HISTORY = "https://www.isyatirim.com.tr/_layouts/15/IsYatirim.Website/Common/Data.aspx/HisseTekil"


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


async def calculate(req: RatiosRequest) -> list[dict]:
    code = ticker(req.symbol)
    start, end = window(req.start, req.end, 120, 366)
    values = (await _market_values(code, start, end))[-req.limit :]
    if not values:
        raise ToolError("No completed trading sessions with market values in this window.")

    def statements(bp):
        page = bp.kap_disclosures([code], types=["FR"], limit=100)
        if page["next_cursor"]:
            raise ToolError("Incomplete KAP statement history.")
        reports = sorted(
            (
                r
                for r in page["items"]
                if r["title"] == "Finansal Rapor"
                and code in r["symbols"]
                and datetime.fromisoformat(r["published_at"]) <= values[-1].at
            ),
            key=lambda r: r["published_at"],
            reverse=True,
        )
        filings = []
        for report in reports[:5]:
            detail = bp.kap_disclosure(report["id"])
            if (
                detail["id"] != report["id"]
                or code not in detail["symbols"]
                or detail["published_at"] != report["published_at"]
            ):
                raise ToolError("KAP report identity or publication time changed.")
            if not any(row.get("role") == "general_role_210015" for row in detail["content"]):
                raise ToolError("Only general corporate KAP balance sheets are supported.")
            # A publication's measurement basis cannot be assumed to match a different vintage.
            try:
                filing = filing_from_kap(detail, basis=detail["url"], sector="industrial")
            except (KeyError, TypeError, ValueError):
                raise ToolError(
                    "Unsupported KAP statement period, format or reporting basis."
                ) from None
            if filing.equity is None and filing.earnings is None:
                raise ToolError("No supported attributable TRY statement values.")
            filings.append(filing)
            if filing.period.month == 12 and filing.eps is not None:
                # Only the same annual report can establish comparable prior-year EPS.
                with suppress(ValueError):
                    filings.append(
                        comparative_filing_from_kap(
                            detail, basis=filing.basis, sector=filing.sector
                        )
                    )
            if filing.published_at <= values[0].at:
                break
        return filings

    filings = await bist.run(code, "financial reports", statements)
    if not filings:
        raise ToolError("No supported KAP statement published by the requested closes.")
    return [multiples(value, filings, []) for value in values]
