# SPDX-License-Identifier: Apache-2.0

import json
import unittest
from unittest.mock import patch

import borsapy
import httpx

from trading_r1.assembly import catalog_tool_registry
from trading_r1.contract.spec import ToolError
from trading_r1.saas.wiki import adapters
from trading_r1.tools.data.market import kap


def member(key, kind="CA"):
    return dict(
        disclosureIndex=key,
        subject="İşlem",
        publishDate="03.11.2025 00:01:00",
        stockCodes="XYZ",
        relatedStocks="ABC",
        disclosureClass="ODA",
        disclosureType=kind,
        summary=None,
        modifyStatus=None,
        attachmentCount=0,
    )


class PublicKapTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.registry = catalog_tool_registry()
        self.calls = []
        self.status = 200
        self.body = []
        client = httpx.AsyncClient

        def handle(request):
            self.calls.append(request)
            return httpx.Response(self.status, json=self.body)

        self.enterContext(
            patch.object(
                httpx,
                "AsyncClient",
                side_effect=lambda **kw: client(transport=httpx.MockTransport(handle), **kw),
            )
        )

    async def call(self, name, **kw):
        spec = self.registry.get("data_market_" + name)
        return (await spec.handler(spec.request_schema(**kw))).output

    async def test_market_cursor_and_native_type_filter(self):
        self.body = [member(4), member(7, "ODA"), member(5)]
        args = dict(start="2025-11-03", end="2025-11-03", query="işlem", types=["CA"], limit=1)
        first = await self.call("kap_news", **args)
        self.assertEqual(first.next_cursor, 5)
        self.assertEqual(first.items[0].symbols, ["XIST:ABC", "XIST:XYZ"])
        self.assertIsNone(first.items[0].is_update)
        self.assertEqual(json.loads(self.calls[0].content)["memberType"], "")
        last = await self.call("kap_news", cursor=first.next_cursor, **args)
        self.assertEqual([r.id for r in last.items], [4])
        self.assertIsNone(last.next_cursor)

    async def test_bad_ranges_and_unresolved_companies_never_issue_market_queries(self):
        with self.assertRaises(ToolError):
            await self.call("kap_news", start="2025-11-01", end="2025-11-03")
        with patch("borsapy._providers.kap.get_kap_provider") as provider:
            provider.return_value.get_member_oid.side_effect = ["known", None]
            with self.assertRaises(ToolError):
                await self.call("kap_news", symbols=["ABC.IS", "XYZ.IS"])
        self.assertEqual(self.calls, [])

    async def test_bad_results_do_not_become_empty_market_days(self):
        for status, body in [(429, {}), (200, {}), (200, [member(2)]), (503, {"error": "private"})]:
            self.status, self.body = status, body
            with self.assertRaises(ToolError) as caught:
                await self.call("kap_news", start="2025-11-04", end="2025-11-04")
            self.assertNotIn("private", str(caught.exception))
        self.assertEqual([r.url.host for r in self.calls], ["www.kap.org.tr"] * 4)

    async def test_detail_answers_and_native_type(self):
        row = dict(
            id=123,
            symbols=["ABC"],
            type="ODA",
            disclosure_type="CA",
            title="Buyback",
            published_at="2025-11-03T00:01:00+03:00",
            attachments=[],
            content=[dict(type="row", label="Yapılan Açıklama Güncelleme mi ?", value="Evet")],
        )
        with patch.object(borsapy, "kap_disclosure", return_value=row):
            result = await self.call("kap_disclosure", disclosure_id=123)
            with self.assertRaises(ToolError):
                await self.call("kap_disclosure", disclosure_id=456)
        d = result.disclosure
        self.assertEqual(
            (d.type, d.disclosure_class, d.is_update, d.is_correction), ("CA", "ODA", True, None)
        )

    async def test_market_value_at_close_and_annual_to_interim_transition(self):
        self.body = {
            "ok": True,
            "value": [
                dict(HGDG_HS_KODU="ABC", HGDG_TARIH=f"0{day}-05-2025", PD=1000) for day in [6, 5]
            ],
        }

        def report(key, year, quarter, stamp, period):
            return dict(
                id=key,
                title="Finansal Rapor",
                symbols=["ABC"],
                type="FR",
                year=year,
                quarter=quarter,
                published_at=stamp,
                url=f"https://www.kap.org.tr/tr/Bildirim/{key}",
                content=[
                    dict(type="row", label="Sunum Para Birimi", value="TL"),
                    dict(type="row", label="Finansal Tablo Niteliği", value="Konsolide Olmayan"),
                    dict(type="row", label="", value=f"Cari Dönem 01.01.{year} - {period}"),
                    dict(
                        type="fact",
                        role="general_role_210015",
                        label="ifrs-full_Equity",
                        value=str(key * 100),
                    ),
                    dict(
                        type="fact",
                        role="general_role_310000",
                        label="ifrs-full_ProfitLoss",
                        value="50",
                    ),
                ],
            )

        reports = {
            1: report(1, 2024, 4, "2025-02-20T18:30:00+03:00", "31.12.2024"),
            2: report(2, 2025, 1, "2025-05-05T18:16:00+03:00", "31.03.2025"),
        }
        reports[1]["content"].extend(
            [
                dict(type="row", label="", value="Önceki Dönem 01.01.2023 - 31.12.2023"),
                dict(
                    type="fact",
                    role="general_role_310000",
                    label="ifrs-full_BasicEarningsLossPerShareFromContinuingOperations",
                    value="2",
                    previous="1",
                ),
            ]
        )
        with (
            patch.object(
                borsapy,
                "kap_disclosures",
                return_value=dict(items=list(reports.values()), next_cursor=None),
            ),
            patch.object(borsapy, "kap_disclosure", side_effect=reports.__getitem__),
        ):
            result = await self.call(
                "bist_ratios",
                symbol="ABC.IS",
                metrics=["pe", "pb", "peg"],
                start="2025-05-05",
                end="2025-05-06",
            )
        self.assertEqual(result.rows[0].values, {"pe": 20, "pb": 10, "peg": 0.2})
        self.assertEqual(result.rows[1].values, {"pe": None, "pb": 5, "peg": None})
        self.assertEqual(result.rows[1].as_of_quarter, "2025-03")
        self.assertEqual(self.calls[0].url.host, "www.isyatirim.com.tr")

    async def test_dossier_refresh_uses_one_bounded_company_request(self):
        with patch.object(kap, "fetch_members", return_value=[]) as fetch:
            batch = await adapters.fetch_kap_batch("XIST:ABC")
        codes, start, end = fetch.await_args.args
        self.assertEqual((codes, (end - start).days), (["ABC"], 29))
        self.assertEqual(batch.coverage.provider, "kap")
