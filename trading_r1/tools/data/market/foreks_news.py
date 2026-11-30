# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""data.market.foreks_news: recent Turkish market news from the public Foreks RSS feed.

Headline, publisher, time, link and the feed's short summary for each article. The feed has
no sentiment, impact or event-type tags, and it covers roughly the last twelve hours. A BIST
symbol keeps articles that mention the exact ticker; company names are not matched.
"""

from __future__ import annotations

import datetime as dt
import html
import re
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from typing import Annotated

import httpx
from pydantic import BaseModel, Field, StringConstraints

from trading_r1 import USER_AGENT
from trading_r1.contract.spec import Output, Provenance, Result, ToolError, ToolSpec, hint
from trading_r1.contract.units import Code
from trading_r1.tools.data import articles, bist
from trading_r1.tools.data.articles import NEWS_PAGE, Article
from trading_r1.tools.data.common import Symbol
from trading_r1.tools.data.tauric import provenance

_FEED_URL = "https://www.foreks.com/rss"
_MAX_BYTES = 1024 * 1024
_TAG_RE = re.compile(r"<[^>]+>")
_TR_FOLD = str.maketrans(
    {
        "İ": "i",
        "I": "i",
        "ı": "i",
        "Ş": "s",
        "ş": "s",
        "Ğ": "g",
        "ğ": "g",
        "Ü": "u",
        "ü": "u",
        "Ö": "o",
        "ö": "o",
        "Ç": "c",
        "ç": "c",
    }
)

_DESCRIPTION = (
    "Recent Turkish market news from the public Foreks RSS feed: Borsa İstanbul, economy, "
    "FX, gold and crypto headlines with a short summary and link. Each article is a numbered "
    "source [N]. The feed holds roughly the last 12 hours and has no sentiment, impact or "
    "event-type tags. `symbol` (XIST:THYAO or THYAO.IS) keeps articles that mention that exact "
    "ticker; company names are not matched. `query` filters title and summary text. For KAP "
    "company disclosures or global news, use `data.market.news`."
)


class ForeksNewsRequest(BaseModel):
    """Input for Foreks news."""

    symbol: Symbol | None = Field(None, description="BIST ticker, as XIST:THYAO or THYAO.IS.")
    query: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=120)]
        | None
    ) = Field(None, description="Text to match in the title or summary.")
    start: dt.date | None = Field(None, description="Articles from this date (UTC).")
    end: dt.date | None = Field(None, description="Articles up to this date, inclusive (UTC).")
    limit: int = Field(10, ge=1, le=NEWS_PAGE, description="Articles to return.")


class ForeksNewsOutput(Output):
    """The scope and its articles, newest first."""

    symbol: Code = None
    query: Code = None
    items: Annotated[list[Article], hint(rows=NEWS_PAGE)]


def _clean_text(raw: str | None) -> str:
    """The feed's HTML description as plain text."""
    if not raw:
        return ""
    return " ".join(_TAG_RE.sub(" ", html.unescape(raw)).split())


def _published(raw: str | None) -> dt.datetime | None:
    """A feed date in UTC; a date without a time zone is Istanbul time."""
    if not raw or not raw.strip():
        return None
    try:
        parsed = parsedate_to_datetime(raw.strip())
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=bist.istanbul())
    return parsed.astimezone(dt.UTC)


def _parse_feed(xml_text: str) -> list[dict]:
    """The feed's items as article rows."""
    try:
        root = ET.fromstring(xml_text.strip())
    except ET.ParseError as exc:
        raise ToolError(
            "Foreks RSS returned malformed XML.", code="foreks_feed_parse_failed"
        ) from exc
    channel = root.find("channel")
    if channel is None:
        raise ToolError("Foreks RSS is not an RSS feed.", code="foreks_feed_parse_failed")
    items: list[dict] = []
    seen: set[str] = set()
    for node in channel.findall("item"):
        title = _clean_text(node.findtext("title"))
        link = (node.findtext("link") or "").strip()
        published = _published(node.findtext("pubDate"))
        if not title or not link or published is None or link in seen:
            continue
        seen.add(link)
        items.append(
            {
                "title": title,
                "url": link,
                "published": published.isoformat().replace("+00:00", "Z"),
                "publisher": "Foreks",
                "time_basis": "published",
                "summary": _clean_text(node.findtext("description")) or None,
            }
        )
    return items


async def _fetch_feed() -> str:
    """The Foreks RSS document, bounded and decoded."""
    try:
        async with (
            httpx.AsyncClient(timeout=15.0, follow_redirects=True, trust_env=False) as client,
            client.stream("GET", _FEED_URL, headers={"User-Agent": USER_AGENT}) as response,
        ):
            if not (200 <= response.status_code < 300):
                raise ToolError(
                    f"Foreks RSS returned HTTP {response.status_code}.",
                    code="foreks_feed_fetch_failed",
                )
            chunks: list[bytes] = []
            total = 0
            async for chunk in response.aiter_bytes():
                total += len(chunk)
                if total > _MAX_BYTES:
                    raise ToolError(
                        "Foreks RSS response exceeded the size limit.",
                        code="foreks_feed_fetch_failed",
                    )
                chunks.append(chunk)
            encoding = response.encoding or "utf-8"
            return b"".join(chunks).decode(encoding, errors="replace")
    except ToolError:
        raise
    except httpx.HTTPError as exc:
        raise ToolError("Foreks RSS is unavailable.", code="foreks_feed_fetch_failed") from exc


def _fold(text: str) -> str:
    """Turkish-aware lowercase for substring matching."""
    return text.translate(_TR_FOLD).lower()


def _mentions(text: str, ticker: str) -> bool:
    """True when the text carries the ticker as its own token."""
    return re.search(rf"(?<![A-Z0-9]){re.escape(ticker)}(?![A-Z0-9])", text) is not None


def _requested_ticker(req: ForeksNewsRequest) -> str | None:
    """The BIST ticker for the request, or None for an unfiltered feed."""
    if req.symbol is None:
        return None
    ticker = bist.bist_ticker(req.symbol)
    if ticker is None:
        raise ToolError(
            "Foreks news matches BIST tickers only. Use XIST:THYAO or THYAO.IS; "
            "for global news use data.market.news."
        )
    return ticker


def _matched(items: list[dict], req: ForeksNewsRequest, ticker: str | None) -> list[dict]:
    """The items that pass the ticker, query and date filters."""
    query = _fold(req.query) if req.query else None
    out = []
    for item in items:
        text = f"{item['title']} {item['summary'] or ''}"
        if ticker and not _mentions(text, ticker):
            continue
        if query and query not in _fold(text):
            continue
        day = dt.date.fromisoformat(item["published"][:10])
        if (req.start and day < req.start) or (req.end and day > req.end):
            continue
        out.append(item)
    return out


async def _handler(req: ForeksNewsRequest) -> Result:
    if req.start and req.end and req.start > req.end:
        raise ToolError("Start must be on or before end.")
    ticker = _requested_ticker(req)
    items = _parse_feed(await _fetch_feed())
    items = _matched(items, req, ticker)
    items.sort(key=lambda item: item["published"], reverse=True)
    items = items[: req.limit]
    if not items:
        scope = f" for XIST:{ticker}" if ticker else ""
        matched = f" matched {req.query!r}" if req.query else ""
        raise ToolError(
            f"No recent Foreks articles{matched}{scope}. The feed covers about the last "
            "12 hours and `symbol` matches the literal ticker only. Use data.market.news "
            "for older or global coverage.",
            code="foreks_news_no_match",
        )
    articles.number(items)
    return Result(
        ForeksNewsOutput(
            symbol=f"XIST:{ticker}" if ticker else None,
            query=req.query,
            items=items,
        ),
        Provenance(
            **provenance(
                subject=f"XIST:{ticker}" if ticker else req.query or "market",
                as_of=items[0]["published"],
                source="Foreks RSS",
            )
        ),
    )


SPEC = ToolSpec(
    name="data_market_foreks_news",
    display_name="data.market.foreks_news",
    result_kind="data",
    tier="deferred",
    description=_DESCRIPTION,
    request_schema=ForeksNewsRequest,
    handler=_handler,
    output=ForeksNewsOutput,
    tags=("market", "news", "turkey", "headlines", "data"),
)
