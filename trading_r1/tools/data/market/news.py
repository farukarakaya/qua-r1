# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""data.market.news: recent KAP company disclosures for BIST stocks via borsapy."""

from __future__ import annotations

import datetime as dt
import re
from typing import Annotated, Any

from pydantic import BaseModel, Field, StringConstraints

from trading_r1.contract.spec import Output, Provenance, Result, ToolError, ToolSpec, hint
from trading_r1.contract.units import Code
from trading_r1.tools.data import articles, bist
from trading_r1.tools.data.articles import NEWS_PAGE, Article
from trading_r1.tools.data.common import Symbol, provenance

_DESCRIPTION = (
    "Recent KAP company disclosures for a BIST stock (XIST:THYAO or THYAO.IS) via borsapy. "
    "Dates and optional title text filter the recent feed. Each disclosure is a numbered "
    "source [N] (`source`): cite it by that number, and open it with `visit` or "
    "`data.market.bist` (`dataset='disclosure'`) when full text is needed. For Turkish market "
    "news and wire coverage, use `data.market.foreks_news` or `data.market.news_radar`."
)
_KAP_LINK = re.compile(r"https://www\.kap\.org\.tr/tr/Bildirim/[0-9]+")


class NewsRequest(BaseModel):
    """Input for BIST KAP disclosures."""

    symbol: Symbol = Field(..., description="BIST symbol (e.g. XIST:THYAO or THYAO.IS).")
    query: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=120)]
        | None
    ) = Field(None, description="Optional title filter.")
    start: dt.date | None = Field(None, description="Disclosures from this date (UTC).")
    end: dt.date | None = Field(None, description="Disclosures up to this date, inclusive (UTC).")
    limit: int = Field(10, ge=1, le=NEWS_PAGE, description="Disclosures to return.")


class NewsOutput(Output):
    """Matching recent KAP disclosures, newest first."""

    symbol: Code = None
    query: Code = None
    items: Annotated[list[Article], hint(rows=NEWS_PAGE)]


def _disclosures(bp: Any, ticker: str, req: NewsRequest) -> list[dict[str, Any]]:
    zone = bist.istanbul()
    query = req.query.casefold() if req.query else None
    items = []
    seen: set[str] = set()
    for row in bp.Ticker(ticker).news.to_dict("records"):
        title, url = row.get("Title"), row.get("URL")
        if (
            not isinstance(title, str)
            or not title.strip()
            or (query and query not in title.casefold())
        ):
            continue
        if not isinstance(url, str) or url in seen or not _KAP_LINK.fullmatch(url):
            continue
        try:
            local = dt.datetime.strptime(row.get("Date"), "%d.%m.%Y %H:%M:%S")
        except (TypeError, ValueError):
            continue
        published = local.replace(tzinfo=zone).astimezone(dt.UTC)
        day = published.date()
        if (req.start and day < req.start) or (req.end and day > req.end):
            continue
        seen.add(url)
        items.append(
            {
                "title": title,
                "url": url,
                "published": published.isoformat().replace("+00:00", "Z"),
                "publisher": "KAP",
                "time_basis": "published",
            }
        )
    items.sort(key=lambda item: item["published"], reverse=True)
    return items[: req.limit]


async def _handler(req: NewsRequest) -> Result:
    ticker = bist.bist_ticker(req.symbol)
    if not ticker:
        raise ToolError(
            "data.market.news serves BIST KAP disclosures; supply a BIST symbol such as "
            "XIST:THYAO or THYAO.IS, or use `data.market.foreks_news` / `search`."
        )
    if req.start and req.end and req.start > req.end:
        raise ToolError("Start must be on or before end.")
    subject = f"XIST:{ticker}"
    items = await bist.run(subject, "KAP disclosures", lambda bp: _disclosures(bp, ticker, req))
    if not items:
        raise ToolError(
            f"No matching recent KAP disclosures for {subject}. The KAP feed is not a "
            "historical archive; try `search` for older disclosures."
        )
    articles.number(items)
    return Result(
        NewsOutput(symbol=subject, query=req.query, items=items),
        Provenance(
            **provenance(
                subject=subject,
                as_of=items[0]["published"],
                source="KAP (via borsapy)",
            )
        ),
    )


SPEC = ToolSpec(
    name="data_market_news",
    display_name="data.market.news",
    result_kind="data",
    tier="deferred",
    description=_DESCRIPTION,
    request_schema=NewsRequest,
    handler=_handler,
    output=NewsOutput,
    tags=("market", "news", "kap", "bist", "disclosures", "data"),
)
