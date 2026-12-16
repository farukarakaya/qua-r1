# SPDX-License-Identifier: Apache-2.0

import datetime as dt
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from trading_r1.contract.spec import ToolError
from trading_r1.runtime.sources import source_batch, source_scope
from trading_r1.tools.data import bist
from trading_r1.tools.data.market import news, quotes, symbol_search


def _borsapy(**methods: object) -> SimpleNamespace:
    return SimpleNamespace(indices=lambda: ["XU100"], **methods)


class BistMarketTests(unittest.IsolatedAsyncioTestCase):
    async def test_quotes_deduplicate_bist_aliases(self) -> None:
        ticker = Mock(
            return_value=SimpleNamespace(
                info={
                    "last": 321.5,
                    "prev_close": 320,
                    "change": 1.5,
                    "change_percent": 0.46875,
                    "low": 319,
                    "high": 322,
                    "volume": 100,
                    "currency": "TRY",
                    "timestamp": None,
                }
            )
        )
        with patch.dict(sys.modules, {"borsapy": _borsapy(Ticker=ticker)}):
            req = quotes.MarketQuotesRequest(symbols=["thyao.is", "security:XIST:THYAO"])
            result = await quotes.SPEC.handler(req)
        ticker.assert_called_once_with("THYAO")
        self.assertEqual(list(result.output.quotes), ["XIST:THYAO"])
        quote = result.output.quotes["XIST:THYAO"]
        self.assertEqual((quote.price, quote.currency, quote.previous_close), (321.5, "TRY", 320))
        self.assertEqual((quote.change, quote.change_pct, quote.volume), (1.5, 0.46875, 100))
        self.assertEqual((quote.day_low, quote.day_high), (319, 322))
        self.assertIsNone(quote.as_of)
        self.assertIsNone(quote.session_date)
        self.assertIsNone(result.provenance.as_of)
        self.assertEqual(result.provenance.source, bist.SOURCE)

    async def test_bist_index_uses_index_info_and_does_not_assume_currency(self) -> None:
        index = Mock(return_value=SimpleNamespace(info={"last": 10000, "prev_close": 9900}))
        with patch.dict(sys.modules, {"borsapy": _borsapy(Index=index)}):
            result = await quotes.SPEC.handler(quotes.MarketQuotesRequest(symbols=["XIST:XU100"]))
        index.assert_called_once_with("XU100")
        quote = result.output.quotes["XIST:XU100"]
        self.assertEqual((quote.price, quote.previous_close), (10000, 9900))
        self.assertIsNone(quote.currency)

    async def test_quotes_isolate_bist_failures_and_report_unsupported_symbols(self) -> None:
        stamp = dt.datetime(2024, 6, 3, 9, 8, 7, tzinfo=dt.UTC).timestamp()

        def ticker(symbol: str) -> SimpleNamespace:
            if symbol == "GARAN":
                raise RuntimeError("private provider details")
            return SimpleNamespace(info={"last": 50, "timestamp": stamp})

        with patch.dict(sys.modules, {"borsapy": _borsapy(Ticker=ticker)}):
            req = quotes.MarketQuotesRequest(symbols=["XIST:THYAO", "AAPL", "GARAN.IS"])
            result = await quotes.SPEC.handler(req)
        self.assertEqual(list(result.output.quotes), ["XIST:THYAO"])
        self.assertEqual(result.output.quotes["XIST:THYAO"].as_of, "2024-06-03T09:08:07Z")
        self.assertIn("BIST", result.output.left_out["AAPL"])
        self.assertIn("XIST:GARAN", result.output.left_out["GARAN.IS"])
        self.assertNotIn("private provider details", result.output.left_out["GARAN.IS"])
        self.assertEqual(result.provenance.as_of, "2024-06-03")
        self.assertEqual(result.provenance.source, bist.SOURCE)

    async def test_news_uses_utc_dates_and_registers_kap_links(self) -> None:
        dates = [
            "10.06.2024 03:00:00",
            "10.06.2024 02:59:59",
            "11.06.2024 03:00:00",
            "11.06.2024 02:59:59",
            "invalid",
            "10.06.2024 19:00:00",
        ]
        url = "https://www.kap.org.tr/tr/Bildirim/"
        frame = Mock()
        frame.to_dict.return_value = [
            {
                "Date": date,
                "Title": f"Pay alımı {i}" if i != 5 else "Finansal rapor",
                "URL": url + str(i),
            }
            for i, date in enumerate(dates)
        ]
        frame.to_dict.return_value.extend(
            [
                frame.to_dict.return_value[0].copy(),
                {"Date": dates[0], "Title": "Pay alımı", "URL": "https://example.org/9"},
            ]
        )
        ticker = Mock(return_value=SimpleNamespace(news=frame))
        bibliography = Mock(add_citation=Mock(side_effect=[12, 13]))
        with (
            patch.dict(sys.modules, {"borsapy": SimpleNamespace(Ticker=ticker)}),
            source_scope(bibliography),
            source_batch() as cited,
        ):
            req = news.NewsRequest(
                symbol="THYAO.IS", start="2024-06-10", end="2024-06-10", query="pay"
            )
            result = await news.SPEC.handler(req)
        ticker.assert_called_once_with("THYAO")
        frame.to_dict.assert_called_once_with("records")
        items = result.output.items
        self.assertEqual(result.output.symbol, "XIST:THYAO")
        self.assertEqual(
            [x.published for x in items], ["2024-06-10T23:59:59Z", "2024-06-10T00:00:00Z"]
        )
        self.assertEqual([x.time_basis for x in items], ["published", "published"])
        self.assertEqual([x.publisher for x in items], ["KAP", "KAP"])
        self.assertEqual([x.source for x in items], [12, 13])
        self.assertEqual([x.url for x in items], [url + "3", url + "0"])
        self.assertEqual(
            [c.args[0] for c in bibliography.add_citation.call_args_list], [x.url for x in items]
        )
        self.assertEqual(cited, [(bibliography, 12), (bibliography, 13)])
        self.assertEqual(result.provenance.as_of, "2024-06-10")

    async def test_news_rejects_non_bist_symbol_before_fetching(self) -> None:
        ticker = Mock(side_effect=AssertionError("unexpected BIST call"))
        with (
            patch.dict(sys.modules, {"borsapy": SimpleNamespace(Ticker=ticker)}),
            self.assertRaisesRegex(ToolError, "BIST"),
        ):
            await news.SPEC.handler(news.NewsRequest(symbol="AAPL"))
        ticker.assert_not_called()

    async def test_explicit_bist_search_matches_kap_stock_names_and_tickers(self) -> None:
        companies = Mock()
        companies.return_value.to_dict.return_value = [
            {"ticker": "THYAO", "name": "TÜRK HAVA YOLLARI A.O.", "city": "İSTANBUL"},
            {"ticker": "THYAO", "name": "TÜRK HAVA YOLLARI A.O.", "city": "İSTANBUL"},
        ]
        with patch.dict(sys.modules, {"borsapy": SimpleNamespace(search_companies=companies)}):
            for alias, expected in [("xist:Türk Hava", "Türk Hava"), ("THY.is", "THY")]:
                result = await symbol_search.SPEC.handler(
                    symbol_search.SymbolSearchRequest(query=alias)
                )
                companies.assert_called_with(expected)
                (match,) = result.output.matches
                self.assertEqual(match.symbol, "XIST:THYAO")
                self.assertEqual(match.key, "security:XIST:THYAO")
                self.assertEqual(
                    (match.name, match.instrument_type), ("TÜRK HAVA YOLLARI A.O.", "stock")
                )
                self.assertIn("KAP", result.provenance.source)

    async def test_explicit_bist_index_search_is_filtered_by_exchange(self) -> None:
        search = Mock(
            return_value=[
                {"symbol": "XU100", "description": "Foreign match", "exchange": "CBOE"},
                {"symbol": "XU099", "description": "Unsupported BIST index", "exchange": "BIST"},
                {"symbol": "XU100", "description": "BIST 100", "exchange": "BIST"},
            ]
        )
        with patch.dict(sys.modules, {"borsapy": _borsapy(search=search)}):
            req = symbol_search.SymbolSearchRequest(query="XIST:XU", asset_type="index")
            result = await symbol_search.SPEC.handler(req)
        search.assert_called_once_with(
            "XU", type="index", exchange="BIST", limit=req.limit, full_info=True
        )
        (match,) = result.output.matches
        self.assertEqual(
            (match.symbol, match.name, match.instrument_type), ("XIST:XU100", "BIST 100", "index")
        )
        self.assertEqual(result.provenance.source, bist.SOURCE)

    async def test_missing_borsapy_fails_explicitly(self) -> None:
        cases = [
            (quotes, quotes.MarketQuotesRequest(symbols=["THYAO.IS"])),
            (news, news.NewsRequest(symbol="THYAO.IS")),
            (symbol_search, symbol_search.SymbolSearchRequest(query="THYAO.IS")),
        ]
        for tool, req in cases:
            with (
                self.subTest(tool=tool.SPEC.name),
                patch.dict(sys.modules, {"borsapy": None}),
                self.assertRaisesRegex(ToolError, "Could not import borsapy"),
            ):
                await tool.SPEC.handler(req)
