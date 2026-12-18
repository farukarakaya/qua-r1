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
from trading_r1.tools.data.wiki_port import wiki_scope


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
                "kap_financial_reports",
                return_value=list(reports.values()),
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

    async def test_interim_point_in_time_rebasing_and_bank_taxonomy(self):
        self.body = {
            "ok": True,
            "value": [dict(HGDG_HS_KODU="BNK", HGDG_TARIH="10-12-2026", PD=2_000_000)],
        }
        reports = {
            10: dict(
                id=10,
                title="Finansal Rapor",
                symbols=["BNK"],
                type="FR",
                year=2025,
                quarter=4,
                published_at="2026-02-20T18:30:00+03:00",
                url="https://www.kap.org.tr/tr/Bildirim/10",
                content=[
                    dict(type="row", label="Sunum Para Birimi", value="1.000 TL"),
                    dict(type="row", label="Finansal Tablo Niteliği", value="Konsolide"),
                    dict(type="row", label="", value="Cari Dönem 01.01.2025 - 31.12.2025"),
                    dict(
                        type="fact",
                        role="banks_role_210011",
                        label="ifrs-full_Equity",
                        value="1100",
                    ),
                    dict(
                        type="fact",
                        role="banks_role_210011",
                        label="ifrs-full_NoncontrollingInterests",
                        value="100",
                    ),
                    dict(
                        type="fact",
                        role="banks_role_310017",
                        label="ifrs-full_ProfitLossAttributableToOwnersOfParent",
                        value="400",
                    ),
                ],
            ),
            11: dict(
                id=11,
                title="Finansal Rapor",
                symbols=["BNK"],
                type="FR",
                year=2026,
                quarter=3,
                published_at="2026-11-03T18:20:00+03:00",
                url="https://www.kap.org.tr/tr/Bildirim/11",
                content=[
                    dict(type="row", label="Sunum Para Birimi", value="1.000 TL"),
                    dict(type="row", label="Finansal Tablo Niteliği", value="Konsolide"),
                    dict(
                        type="row",
                        label="",
                        value="Cari Dönem 30.09.2026 | Önceki Dönem 31.12.2025",
                    ),
                    dict(
                        type="row",
                        label="",
                        value=(
                            "Cari Dönem 01.01.2026 - 30.09.2026"
                            " | Önceki Dönem 01.01.2025 - 30.09.2025"
                        ),
                    ),
                    dict(
                        type="fact",
                        role="banks_role_210011",
                        label="ifrs-full_Equity",
                        value="1350",
                        previous="1100",
                    ),
                    dict(
                        type="fact",
                        role="banks_role_210011",
                        label="ifrs-full_NoncontrollingInterests",
                        value="100",
                        previous="100",
                    ),
                    dict(
                        type="fact",
                        role="banks_role_310017",
                        label="ifrs-full_ProfitLossAttributableToOwnersOfParent",
                        value="400",
                        previous="300",
                    ),
                ],
            ),
            # Standalone published 20 seconds later must not overwrite consolidated.
            12: dict(
                id=12,
                title="Finansal Rapor",
                symbols=["BNK"],
                type="FR",
                year=2026,
                quarter=3,
                published_at="2026-11-03T18:20:20+03:00",
                url="https://www.kap.org.tr/tr/Bildirim/12",
                content=[
                    dict(type="row", label="Sunum Para Birimi", value="1.000 TL"),
                    dict(type="row", label="Finansal Tablo Niteliği", value="Konsolide Olmayan"),
                    dict(type="row", label="", value="Cari Dönem 01.01.2026 - 30.09.2026"),
                    dict(
                        type="fact", role="banks_role_210011", label="ifrs-full_Equity", value="500"
                    ),
                    dict(
                        type="fact",
                        role="banks_role_310017",
                        label="ifrs-full_ProfitLoss",
                        value="100",
                    ),
                ],
            ),
        }
        with (
            patch.object(borsapy, "kap_financial_reports", return_value=list(reports.values())),
            patch.object(borsapy, "kap_disclosure", side_effect=reports.__getitem__),
        ):
            result = await self.call(
                "bist_ratios",
                symbol="BNK.IS",
                metrics=["pe", "pb", "evSales", "evEbitda"],
                start="2026-12-10",
                end="2026-12-10",
            )
        # Consolidated bank: attributable equity = 1250k TRY, TTM earnings = 500k TRY.
        self.assertEqual(
            result.rows[0].values, {"pe": 4.0, "pb": 1.6, "evSales": None, "evEbitda": None}
        )
        self.assertEqual(result.rows[0].as_of_source, "https://www.kap.org.tr/tr/Bildirim/11")

    async def test_dossier_refresh_uses_one_bounded_company_request(self):
        with patch.object(kap, "fetch_members", return_value=[]) as fetch:
            batch = await adapters.fetch_kap_batch("XIST:ABC")
        codes, start, end = fetch.await_args.args
        self.assertEqual((codes, (end - start).days), (["ABC"], 29))
        self.assertEqual(batch.coverage.provider, "kap")

    async def test_kap_reports_financial_and_specialized_archives_write_through(self):
        recorded = []

        class StubWiki:
            async def read_cached_fetch(self, tool_name, args):
                return None

            async def record_tool_fetch(self, tool_name, args, result_payload, *, as_of=None):
                recorded.append((tool_name, args, result_payload))

        fin_rows = [
            dict(
                id=1352326,
                title="Finansal Rapor",
                type="FR",
                disclosure_class="FR",
                published_at="2024-10-31T18:18:37+03:00",
                symbols=["NTGAZ"],
                summary="",
                change="DUZENLENEN",
                attachment_count=1,
                year=2024,
                quarter=3,
                url="https://www.kap.org.tr/tr/Bildirim/1352326",
            ),
            dict(
                id=1351689,
                title="Finansal Rapor",
                type="FR",
                disclosure_class="FR",
                published_at="2024-10-30T18:19:17+03:00",
                symbols=["NTGAZ"],
                summary="",
                change="DUZELTILEN",
                attachment_count=1,
                year=2024,
                quarter=3,
                url="https://www.kap.org.tr/tr/Bildirim/1351689",
            ),
        ]
        act_rows = [
            dict(
                id=1691846,
                title="Faaliyet Raporu (Konsolide)",
                type="FR",
                disclosure_class="FR",
                published_at="2026-11-03T18:21:03+03:00",
                symbols=["NTGAZ"],
                summary="",
                change=None,
                attachment_count=1,
                year=2026,
                quarter=3,
                period="3AB",
                url="https://www.kap.org.tr/tr/Bildirim/1691846",
            )
        ]
        with (
            wiki_scope(StubWiki()),
            patch.object(borsapy, "kap_financial_reports", return_value=fin_rows) as fin_mock,
            patch.object(borsapy, "kap_company_reports", return_value=act_rows) as rep_mock,
        ):
            page1 = await self.call(
                "kap_reports",
                symbol="NTGAZ.IS",
                report_type="financial",
                years=3,
                limit=1,
            )
            page2 = await self.call(
                "kap_reports",
                symbol="NTGAZ.IS",
                report_type="financial",
                years=3,
                cursor=page1.next_cursor,
                limit=1,
            )
            activity = await self.call(
                "kap_reports",
                symbol="XIST:NTGAZ",
                report_type="activity",
            )
        self.assertEqual(fin_mock.call_count, 2)
        rep_mock.assert_called_once_with("NTGAZ", "activity")
        self.assertEqual([i.id for i in page1.items], [1352326])
        self.assertTrue(page1.items[0].is_correction)
        self.assertEqual(page1.next_cursor, 1352326)
        self.assertEqual([i.id for i in page2.items], [1351689])
        self.assertIsNone(page2.next_cursor)
        self.assertEqual((activity.items[0].id, activity.items[0].period), (1691846, "3AB"))
        self.assertEqual([r[0] for r in recorded], ["data.market.kap_reports"] * 3)

    async def test_cached_kap_disclosure_reused_by_disclosure_and_ratios_without_refetch(self):
        stored = {
            10: dict(
                id=10,
                title="Finansal Rapor",
                symbols=["ABC"],
                type="FR",
                year=2025,
                quarter=4,
                published_at="2026-02-20T18:30:00+03:00",
                url="https://www.kap.org.tr/tr/Bildirim/10",
                attachments=[
                    {"name": "report.pdf", "url": "https://www.kap.org.tr/tr/api/file/download/a1"}
                ],
                content=[
                    dict(type="row", label="Sunum Para Birimi", value="TL"),
                    dict(type="row", label="Finansal Tablo Niteliği", value="Konsolide Olmayan"),
                    dict(type="row", label="", value="Cari Dönem 01.01.2025 - 31.12.2025"),
                    dict(
                        type="fact",
                        role="general_role_210015",
                        label="ifrs-full_Equity",
                        value="500",
                    ),
                    dict(
                        type="fact",
                        role="general_role_310000",
                        label="ifrs-full_ProfitLoss",
                        value="100",
                    ),
                ],
            )
        }
        self.body = {
            "ok": True,
            "value": [dict(HGDG_HS_KODU="ABC", HGDG_TARIH="25-02-2026", PD=1000)],
        }

        class CachedWiki:
            async def read_cached_fetch(self, tool_name, args):
                if tool_name == "data.market.kap_disclosure":
                    return stored.get(args["disclosure_id"])
                return None

            async def record_tool_fetch(self, tool_name, args, result_payload, *, as_of=None):
                return None

        with (
            wiki_scope(CachedWiki()),
            patch.object(borsapy, "kap_financial_reports", return_value=[stored[10]]),
            patch.object(borsapy, "kap_disclosure", side_effect=AssertionError("must not refetch")),
        ):
            detail = await self.call("kap_disclosure", disclosure_id=10)
            ratios = await self.call(
                "bist_ratios",
                symbol="ABC.IS",
                metrics=["pe", "pb"],
                start="2026-02-25",
                end="2026-02-25",
            )
        self.assertEqual(detail.disclosure.id, 10)
        self.assertEqual(detail.disclosure.attachments[0].name, "report.pdf")
        self.assertEqual(ratios.rows[0].values, {"pe": 10.0, "pb": 2.0})
