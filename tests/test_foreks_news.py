# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx
from pydantic import ValidationError

from trading_r1.contract.spec import ToolError
from trading_r1.runtime.sources import source_batch, source_scope
from trading_r1.tools.data.market import foreks_news

RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <item>
      <title>THYAO yeni filo siparisi acikladi</title>
      <link>https://news.test/a</link>
      <pubDate>Fri, 28 Nov 2026 09:30:00 GMT</pubDate>
      <description><![CDATA[<img src="x.jpg"/><p>Turk Hava Yollari &amp; <strong>THYAO</strong>
        &lt;em&gt;yeni filo&lt;/em&gt; siparisi verdi.</p>]]></description>
    </item>
    <item>
      <title>Duplicate link</title>
      <link>https://news.test/a</link>
      <pubDate>Fri, 28 Nov 2026 09:31:00 GMT</pubDate>
      <description>Duplicate.</description>
    </item>
    <item>
      <title>Sektorel gelisme</title>
      <link>https://news.test/b</link>
      <pubDate>Fri, 28 Nov 2026 12:45:00</pubDate>
      <description>Ayrintilar yayimlandi.</description>
    </item>
    <item>
      <title>No date</title>
      <link>https://news.test/c</link>
      <description>No date.</description>
    </item>
    <item>
      <title>XTHYAO token</title>
      <link>https://news.test/d</link>
      <pubDate>Fri, 28 Nov 2026 13:00:00 GMT</pubDate>
      <description>XTHYAO is not the ticker.</description>
    </item>
    <item>
      <title>Şirket kâr açıkladı</title>
      <link>https://news.test/e</link>
      <pubDate>Fri, 28 Nov 2026 14:00:00 GMT</pubDate>
      <description>Şirket kârını artırdı.</description>
    </item>
    <item>
      <title>Eski haber</title>
      <link>https://news.test/f</link>
      <pubDate>Thu, 27 Nov 2026 10:00:00 GMT</pubDate>
      <description>Eski.</description>
    </item>
  </channel>
</rss>
"""


class _Response:
    def __init__(self, status: int = 200, chunks: tuple[bytes, ...] = (b"",)) -> None:
        self.status_code = status
        self.encoding = "utf-8"
        self._chunks = chunks

    async def aiter_bytes(self):
        for chunk in self._chunks:
            yield chunk


class _Stream:
    def __init__(self, response: _Response) -> None:
        self._response = response

    async def __aenter__(self) -> _Response:
        return self._response

    async def __aexit__(self, *args) -> bool:
        return False


class _Client:
    def __init__(self, response: _Response | None = None, error: Exception | None = None) -> None:
        self._response = response or _Response()
        self._error = error

    async def __aenter__(self):
        if self._error is not None:
            raise self._error
        return self

    async def __aexit__(self, *args) -> bool:
        return False

    def stream(self, *args, **kwargs) -> _Stream:
        return _Stream(self._response)


class ForeksNewsTests(unittest.IsolatedAsyncioTestCase):
    def test_parse_cleans_html_and_drops_duplicates_and_undated_items(self) -> None:
        items = foreks_news._parse_feed(RSS)
        self.assertEqual(len(items), 5)
        thyao = next(item for item in items if item["url"].endswith("/a"))
        self.assertEqual(thyao["summary"], "Turk Hava Yollari & THYAO yeni filo siparisi verdi.")
        sektorel = next(item for item in items if item["url"].endswith("/b"))
        self.assertEqual(sektorel["published"], "2026-11-28T09:45:00Z")

    async def test_handler_sorts_and_maps_articles(self) -> None:
        with patch.object(foreks_news, "_fetch_feed", AsyncMock(return_value=RSS)):
            result = await foreks_news.SPEC.handler(foreks_news.ForeksNewsRequest(limit=3))
        self.assertEqual(
            [item.title for item in result.output.items],
            ["Şirket kâr açıkladı", "XTHYAO token", "Sektorel gelisme"],
        )
        first = result.output.items[0]
        self.assertEqual(first.publisher, "Foreks")
        self.assertEqual(first.time_basis, "published")
        self.assertEqual(result.provenance.source, "Foreks RSS")
        self.assertEqual(result.provenance.as_of, "2026-11-28")

    async def test_query_folds_turkish_text(self) -> None:
        for query in ("sirket", "ŞİRKET", "artirdi", "ARTIRDI"):
            with patch.object(foreks_news, "_fetch_feed", AsyncMock(return_value=RSS)):
                result = await foreks_news.SPEC.handler(foreks_news.ForeksNewsRequest(query=query))
            self.assertEqual([item.url for item in result.output.items], ["https://news.test/e"])

    async def test_symbol_matches_the_exact_ticker_only(self) -> None:
        for symbol in ("XIST:THYAO", "THYAO.IS"):
            with patch.object(foreks_news, "_fetch_feed", AsyncMock(return_value=RSS)):
                result = await foreks_news.SPEC.handler(
                    foreks_news.ForeksNewsRequest(symbol=symbol)
                )
            self.assertEqual([item.url for item in result.output.items], ["https://news.test/a"])
            self.assertEqual(result.output.symbol, "XIST:THYAO")

    async def test_plain_or_global_symbol_is_rejected_before_fetch(self) -> None:
        fetch = AsyncMock()
        with (
            patch.object(foreks_news, "_fetch_feed", fetch),
            self.assertRaisesRegex(ToolError, "data.market.news"),
        ):
            await foreks_news.SPEC.handler(foreks_news.ForeksNewsRequest(symbol="THYAO"))
        fetch.assert_not_awaited()

    async def test_date_window_is_inclusive(self) -> None:
        with patch.object(foreks_news, "_fetch_feed", AsyncMock(return_value=RSS)):
            result = await foreks_news.SPEC.handler(
                foreks_news.ForeksNewsRequest(start="2026-11-28", end="2026-11-28", limit=20)
            )
        self.assertEqual(len(result.output.items), 4)
        self.assertNotIn("https://news.test/f", [item.url for item in result.output.items])

    async def test_reversed_dates_fail_before_fetch(self) -> None:
        fetch = AsyncMock()
        with (
            patch.object(foreks_news, "_fetch_feed", fetch),
            self.assertRaisesRegex(ToolError, "Start must be on or before end"),
        ):
            await foreks_news.SPEC.handler(
                foreks_news.ForeksNewsRequest(start="2026-11-29", end="2026-11-28")
            )
        fetch.assert_not_awaited()

    async def test_no_match_and_limit_validation(self) -> None:
        with (
            patch.object(foreks_news, "_fetch_feed", AsyncMock(return_value=RSS)),
            self.assertRaisesRegex(ToolError, "12 hours") as ctx,
        ):
            await foreks_news.SPEC.handler(foreks_news.ForeksNewsRequest(query="zzz"))
        self.assertEqual(ctx.exception.code, "foreks_news_no_match")
        with self.assertRaises(ValidationError):
            foreks_news.ForeksNewsRequest(limit=foreks_news.NEWS_PAGE + 1)

    async def test_articles_are_numbered_as_run_sources(self) -> None:
        bibliography = Mock(add_citation=Mock(side_effect=[4, 5]))
        with (
            patch.object(foreks_news, "_fetch_feed", AsyncMock(return_value=RSS)),
            source_scope(bibliography),
            source_batch() as cited,
        ):
            result = await foreks_news.SPEC.handler(foreks_news.ForeksNewsRequest(limit=2))
        self.assertEqual([item.source for item in result.output.items], [4, 5])
        self.assertEqual(cited, [(bibliography, 4), (bibliography, 5)])

    async def test_fetch_errors_are_explicit(self) -> None:
        cases = (
            (_Client(response=_Response(status=503)), "HTTP 503"),
            (
                _Client(response=_Response(chunks=(b"x" * (foreks_news._MAX_BYTES + 1),))),
                "size limit",
            ),
            (_Client(error=httpx.ConnectError("no route")), "unavailable"),
        )
        for client, pattern in cases:
            with (
                patch.object(foreks_news.httpx, "AsyncClient", Mock(return_value=client)),
                self.assertRaisesRegex(ToolError, pattern) as ctx,
            ):
                await foreks_news._fetch_feed()
            self.assertEqual(ctx.exception.code, "foreks_feed_fetch_failed")

    async def test_malformed_xml_is_explicit(self) -> None:
        with (
            patch.object(foreks_news, "_fetch_feed", AsyncMock(return_value="<rss>")),
            self.assertRaisesRegex(ToolError, "malformed XML") as ctx,
        ):
            await foreks_news.SPEC.handler(foreks_news.ForeksNewsRequest())
        self.assertEqual(ctx.exception.code, "foreks_feed_parse_failed")
