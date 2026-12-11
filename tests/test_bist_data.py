# SPDX-License-Identifier: Apache-2.0

import datetime as dt
import json
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
import pandas as pd
from pydantic import ValidationError

from trading_r1.contract.spec import ToolError
from trading_r1.tools.data.equity import EQUITY_DATA_SPECS, fundamentals
from trading_r1.tools.data.market import bist_data


class BistProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_financial_formats_do_not_share_cached_rows(self) -> None:
        from borsapy._providers.isyatirim import IsYatirimProvider
        from borsapy.cache import Cache

        def respond(request: httpx.Request) -> httpx.Response:
            params = request.url.params
            slots = [(params.get(f"year{i}"), params.get(f"period{i}")) for i in range(1, 5)]
            if slots != [("2025", "9"), ("2025", "6"), ("2025", "6"), ("2025", "6")]:
                return httpx.Response(200, json={"ok": False, "errorCode": "SYS0000"})
            group = params["financialGroup"]
            total = {"XI_29": 1200, "UFRS": 2400}[group]
            return httpx.Response(
                200,
                json={
                    "value": [
                        {"itemCode": "1000", "itemDescTr": "Toplam Varlıklar", "value1": total},
                        {"itemCode": "1100", "itemDescTr": "Nakit", "value2": 50},
                        {"itemCode": "3000", "itemDescTr": "Gelir", "value1": 80},
                    ]
                },
            )

        with (
            IsYatirimProvider() as provider,
            httpx.Client(transport=httpx.MockTransport(respond)) as client,
            patch.object(provider, "_client", client),
            patch.object(provider, "_cache", Cache()),
            patch.object(provider, "_get_periods", return_value=[(2025, 9), (2025, 6)]),
            patch("borsapy._providers.isyatirim.get_isyatirim_provider", return_value=provider),
        ):
            for group, total in (("XI_29", 1200), ("UFRS", 2400), ("XI_29", 1200)):
                with self.subTest(group=group):
                    result = await bist_data.SPEC.handler(
                        bist_data.BistDataRequest(
                            symbol="AKBNK.IS",
                            dataset="balance_sheet",
                            cadence="quarterly",
                            financial_group=group,
                            periods=2,
                        )
                    )
                    self.assertEqual(
                        result.payload["rows"],
                        [
                            {"Item": "Toplam Varlıklar", "2025Q3": total, "2025Q2": None},
                            {"Item": "Nakit", "2025Q3": None, "2025Q2": 50},
                        ],
                    )

    async def test_corporate_actions_use_istanbul_dates_on_a_utc_host(self) -> None:
        from borsapy._providers.isyatirim import IsYatirimProvider
        from borsapy.cache import Cache

        class UTCClock(dt.datetime):
            @classmethod
            def fromtimestamp(cls, timestamp: float, tz: dt.tzinfo | None = None) -> dt.datetime:
                result = super().fromtimestamp(timestamp, tz or dt.UTC)
                return result if tz else result.replace(tzinfo=None)

        # 2024-06-02 21:00 UTC is midnight on the next day in Istanbul.
        stamp = int(dt.datetime(2024, 6, 2, 21, tzinfo=dt.UTC).timestamp() * 1000)
        raw = {
            "d": json.dumps(
                [
                    {
                        "SHT_KODU": "03",
                        "SHHE_TARIH": stamp,
                        "SHHE_BDLI_ORAN": 50,
                        "SHHE_BDSZ_IK_ORAN": 25,
                        "SHHE_BDSZ_TM_ORAN": 0,
                        "HSP_BOLUNME_SONRASI_SERMAYE": 1000,
                    },
                    {
                        "SHT_KODU": "04",
                        "SHHE_TARIH": stamp,
                        "SHHE_NAKIT_TM_ORAN": 225,
                        "SHHE_NAKIT_TM_ORAN_NET": 200,
                        "SHHE_NAKIT_TM_TUTAR": 1000,
                    },
                ]
            )
        }
        with (
            IsYatirimProvider() as provider,
            patch.object(provider, "_cache", Cache()),
            patch.object(provider, "_fetch_sermaye_data", return_value=raw) as fetch,
            patch("borsapy._providers.isyatirim.get_isyatirim_provider", return_value=provider),
            patch("borsapy._providers.isyatirim.datetime", UTCClock),
        ):
            actions = await bist_data.SPEC.handler(
                bist_data.BistDataRequest(symbol="XIST:THYAO", dataset="capital_changes")
            )
            dividends = await bist_data.SPEC.handler(
                bist_data.BistDataRequest(symbol="THYAO.IS", dataset="dividends")
            )
            fetch.reset_mock()
            combined = await bist_data.SPEC.handler(
                bist_data.BistDataRequest(symbol="XIST:THYAO", dataset="corporate_actions")
            )
            fetch.assert_called_once_with("THYAO")
        (action,) = actions.payload["rows"]
        (dividend,) = dividends.payload["rows"]
        self.assertEqual(action["Date"][:10], "2024-06-03")
        self.assertEqual((action["RightsIssue"], action["BonusFromCapital"]), (50, 25))
        self.assertEqual((dividend["Date"][:10], dividend["Amount"]), ("2024-06-03", 2.25))
        self.assertEqual(
            combined.payload["rows"],
            [dividend | {"action": "dividend"}, action | {"action": "capital_change"}],
        )
        self.assertIn("exclude cash dividends", combined.text)

    async def test_corporate_actions_does_not_treat_upstream_failure_as_empty(self) -> None:
        from borsapy._providers.isyatirim import IsYatirimProvider
        from borsapy.exceptions import APIError

        request = bist_data.BistDataRequest(symbol="XIST:THYAO", dataset="corporate_actions")
        with (
            IsYatirimProvider() as provider,
            patch.object(provider, "_fetch_sermaye_data", side_effect=APIError("outage")) as fetch,
            patch("borsapy._providers.isyatirim.get_isyatirim_provider", return_value=provider),
        ):
            with self.assertRaisesRegex(ToolError, "could not fetch corporate_actions"):
                await bist_data.SPEC.handler(request)
            fetch.assert_called_once()
            fetch.side_effect = None
            for body in ({"error": "unavailable"}, {"d": "bad"}, {"d": [{"error": "unavailable"}]}):
                with (
                    self.subTest(body=body),
                    self.assertRaisesRegex(ToolError, "invalid corporate actions"),
                ):
                    fetch.return_value = body
                    await bist_data.SPEC.handler(request)
            fetch.return_value = {"d": "[]"}
            with self.assertRaisesRegex(ToolError, "No corporate_actions available"):
                await bist_data.SPEC.handler(request)

    async def test_malformed_corporate_event_does_not_return_partial_results(self) -> None:
        stamp = 1738587600000
        cap = {"SHT_KODU": "01", "SHHE_TARIH": stamp, "SHHE_BDLI_ORAN": 100}
        dividend = {"SHT_KODU": "04", "SHHE_TARIH": stamp, "SHHE_NAKIT_TM_ORAN": 225}
        provider = SimpleNamespace(_fetch_sermaye_data=Mock())
        request = bist_data.BistDataRequest(symbol="XIST:THYAO", dataset="corporate_actions")
        with patch("borsapy._providers.isyatirim.get_isyatirim_provider", return_value=provider):
            for row in (
                {"SHT_KODU": "04", "SHHE_TARIH": stamp},
                dividend | {"SHHE_NAKIT_TM_ORAN": "N/A"},
                dividend | {"SHHE_NAKIT_TM_ORAN": "NaN"},
                dividend | {"SHHE_TARIH": None},
                cap | {"SHHE_BDLI_ORAN": None},
                {"SHT_KODU": "02", "SHHE_TARIH": stamp},
            ):
                provider._fetch_sermaye_data.return_value = {"d": [cap, row]}
                with (
                    self.subTest(row=row),
                    self.assertRaisesRegex(ToolError, "Could not parse event"),
                ):
                    await bist_data.SPEC.handler(request)
            provider._fetch_sermaye_data.return_value = {"d": [cap, {"SHT_KODU": "99"}, dividend]}
            result = await bist_data.SPEC.handler(request)
        payout, rights = result.payload["rows"]
        self.assertEqual(payout["Amount"], 2.25)
        self.assertIsNone(payout["NetRate"])
        self.assertEqual(rights["RightsIssue"], 100)

    async def test_corporate_actions_disclose_known_incomplete_provider_rows(self) -> None:
        # Public İş Yatırım row shapes, with synthetic dates/amounts. KAP 1681093 is a
        # capital action, while KAP 1641922 distinguishes dividend installments and dates.
        known_date = 1754254800000
        default_date = -62135596800000  # .NET DateTime.MinValue, not an event date
        valid_cash = {"SHT_KODU": "04", "SHHE_TARIH": known_date, "SHHE_NAKIT_TM_ORAN": 175}
        rows = [
            valid_cash,
            valid_cash | {"SHHE_TARIH": default_date},
            {"SHT_KODU": "02", "SHHE_TARIH": default_date, "SHHE_BDSZ_IK_ORAN": 200},
            valid_cash | {"SHHE_NAKIT_TM_ORAN": 0, "SHHE_BDSZ_IK_ORAN": 500},
            {
                "SHT_KODU": "02",
                "SHHE_TARIH": known_date,
                "SHHE_BDSZ_IK_ORAN": 200,
                "HSP_BOLUNME_SONRASI_SERMAYE": -100,
            },
        ]
        provider = SimpleNamespace(_fetch_sermaye_data=Mock(return_value={"d": rows}))
        with patch("borsapy._providers.isyatirim.get_isyatirim_provider", return_value=provider):
            result = await bist_data.SPEC.handler(
                bist_data.BistDataRequest(symbol="XIST:TEST", dataset="corporate_actions")
            )
        cash, capital = result.output.rows
        self.assertAlmostEqual(cash["Amount"], 1.75)  # % of TRY 1 nominal -> TRY per share
        self.assertEqual(cash["Date"][:10], "2025-08-04")
        self.assertEqual(capital["BonusFromCapital"], 200)
        self.assertIsNone(capital["Capital"])
        notes = " ".join(result.output.notes)
        for issue in ("date unknown", "type 04", "capital amount unknown", "Verify with KAP"):
            self.assertIn(issue, notes)

    async def test_disclosure_uses_id_without_a_ticker(self) -> None:
        content = Mock(return_value="<header>Site menu</header><main><p>Pay alımı</p></main>")
        with (
            patch("borsapy.Ticker", side_effect=AssertionError("not a ticker lookup")),
            patch(
                "borsapy._providers.kap.get_kap_provider",
                return_value=SimpleNamespace(get_disclosure_content=content),
            ),
        ):
            result = await bist_data.SPEC.handler(
                bist_data.BistDataRequest(dataset="disclosure", disclosure_id=1530826)
            )
        content.assert_called_once_with(1530826)
        self.assertIsNone(result.output.symbol)
        self.assertEqual(result.provenance.subject, "KAP 1530826")
        self.assertEqual(result.payload["rows"][0]["text"], "Pay alımı")

    async def test_disclosure_extracts_next_rsc_body_and_rejects_shell_only_html(self) -> None:
        shell_html = (
            "<main>Tüm Kategoriler Özel Durum Açıklaması "
            "Daha geniş dönemli arama detaylı sorgulama sayfasından yapılmalıdır. "
            "Bildirim İçeriklerinde ve Eklerinde Ara</main>"
        )
        cookie_chunk = "<div>Cookie settings</div>"
        body_html = (
            '<table><tr><td><div class="content-tr">01.01.2026 - 30.09.2026 Faaliyet Raporu</div>'
            '<div class="content-en" style="display: none;">Hidden EN</div></td></tr></table>'
        )
        rsc_payload = (
            '35:{"attachments":[{"fileName":"NTGAZ_9M2026.pdf"}]}\n'
            f"99:T{len(cookie_chunk.encode('utf-8')):x},{cookie_chunk}\n"
            f"43:T{len(body_html.encode('utf-8')):x},{body_html}\n"
            '38:{"disclosureBody":["$43"]}'
        )
        rsc_html = f"{shell_html}<script>self.__next_f.push([1,{json.dumps(rsc_payload)}])</script>"
        unrelated_payload = f"99:T{len(cookie_chunk.encode('utf-8')):x},{cookie_chunk}"
        shell_with_unrelated_chunk = (
            f"{shell_html}<script>self.__next_f.push([1,{json.dumps(unrelated_payload)}])</script>"
        )
        content = Mock(side_effect=[rsc_html, shell_html, shell_with_unrelated_chunk])
        with patch(
            "borsapy._providers.kap.get_kap_provider",
            return_value=SimpleNamespace(get_disclosure_content=content),
        ):
            parsed = await bist_data.SPEC.handler(
                bist_data.BistDataRequest(dataset="disclosure", disclosure_id=1691846)
            )
            for _ in range(2):
                with self.assertRaisesRegex(ToolError, "contained no disclosure body"):
                    await bist_data.SPEC.handler(
                        bist_data.BistDataRequest(dataset="disclosure", disclosure_id=1691846)
                    )
        row = parsed.payload["rows"][0]
        self.assertIn("01.01.2026 - 30.09.2026 Faaliyet Raporu", row["text"])
        self.assertNotIn("Hidden EN", row["text"])
        self.assertNotIn("Cookie settings", row["text"])
        self.assertEqual(row["attachments"], ["NTGAZ_9M2026.pdf"])


class BistDataTests(unittest.IsolatedAsyncioTestCase):
    async def test_legacy_bist_datasets_exclude_analyst_targets(self) -> None:
        bp = SimpleNamespace(
            Ticker=Mock(
                return_value=SimpleNamespace(
                    recommendations={
                        "recommendation": "AL",
                        "target_price": 150,
                        "upside_potential": 50,
                    }
                )
            ),
            screen_stocks=Mock(
                return_value=pd.DataFrame(
                    [{"symbol": "THYAO", "criteria_28": 8, "criteria_51": 150, "criteria_61": 50}]
                )
            ),
        )
        with patch.dict(sys.modules, {"borsapy": bp}):
            recommendation = await bist_data.SPEC.handler(
                bist_data.BistDataRequest(dataset="recommendation", symbol="XIST:THYAO")
            )
            screen = await bist_data.SPEC.handler(bist_data.BistDataRequest(dataset="screener"))
        self.assertEqual(recommendation.payload["rows"], [{"recommendation": "AL"}])
        self.assertEqual(screen.payload["rows"], [{"symbol": "THYAO", "criteria_28": 8}])
        with self.assertRaises(ValidationError):
            bist_data.BistDataRequest(dataset="analyst_targets", symbol="XIST:THYAO")

    async def test_rejects_missing_and_irrelevant_inputs_before_fetching(self) -> None:
        cases = [
            ({"dataset": "screener", "symbol": "XIST:THYAO"}, "does not support: symbol"),
            (
                {"dataset": "dividends", "symbol": "THYAO.IS", "periods": 2},
                "does not support: periods",
            ),
            ({"dataset": "profile"}, "qualified BIST symbol"),
            ({"dataset": "disclosure"}, "Provide a numeric KAP disclosure_id"),
        ]
        with patch.object(bist_data.bist, "run") as fetch:
            for args, error in cases:
                with self.subTest(args=args), self.assertRaisesRegex(ToolError, error):
                    await bist_data.SPEC.handler(bist_data.BistDataRequest(**args))
        fetch.assert_not_called()

    async def test_screener_does_not_drop_failed_index_filter(self) -> None:
        bp = SimpleNamespace(
            Index=Mock(return_value=SimpleNamespace(component_symbols=[])), screen_stocks=Mock()
        )
        with (
            patch.dict(sys.modules, {"borsapy": bp}),
            self.assertRaisesRegex(ToolError, "No BIST index constituents for XU100"),
        ):
            await bist_data.SPEC.handler(
                bist_data.BistDataRequest(dataset="screener", index="XIST:XU100")
            )
        bp.screen_stocks.assert_not_called()

    async def test_qualified_stock_never_reaches_tauric_equity_tools(self) -> None:
        cases = {"data_equity_comps": {"peers": ["AAPL"]}}
        for spec in EQUITY_DATA_SPECS:
            with self.subTest(tool=spec.name):
                args = {"symbol": "XIST:THYAO", **cases.get(spec.name, {})}
                with self.assertRaisesRegex(ToolError, "does not serve BIST"):
                    await spec.handler(spec.request_schema(**args))
        comp = next(s for s in EQUITY_DATA_SPECS if s.name == "data_equity_comps")
        with self.assertRaisesRegex(ToolError, "does not serve BIST"):
            await comp.handler(comp.request_schema(symbol="AAPL", peers=["THYAO.IS"]))

    async def test_legacy_fundamentals_still_calls_tauric_for_aapl(self) -> None:
        spec = next(s for s in EQUITY_DATA_SPECS if s.name == fundamentals.SPEC.name)
        with (
            patch.object(fundamentals, "Tauric", side_effect=ToolError("Tauric fixture")) as api,
            self.assertRaisesRegex(ToolError, "Tauric fixture"),
        ):
            await spec.handler(spec.request_schema(symbol="AAPL"))
        api.assert_called_once()
