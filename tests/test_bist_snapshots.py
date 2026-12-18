# SPDX-License-Identifier: Apache-2.0

import tempfile
import unittest
from datetime import date
from pathlib import Path
from uuid import uuid4

import sqlalchemy as sa
from pydantic import ValidationError

from scripts.bist_snapshots import compare_ratios
from trading_r1.contract.spec import ToolError
from trading_r1.saas.db import create_hosted_async_engine
from trading_r1.saas.wiki import ingestion
from trading_r1.saas.wiki.adapters import (
    is_kap_corporate_action,
    is_material_kap_disclosure,
    normalize_istfin_disclosures,
    normalize_kap_disclosures,
)
from trading_r1.saas.wiki.snapshots import SnapshotWiki, ValuationSnapshot
from trading_r1.tools.data.market.istfin import RatiosOutput
from trading_r1.tools.data.market.kap_financials import (
    comparative_filing_from_kap,
    filing_from_kap,
)
from trading_r1.tools.data.market.snapshots import Search, snapshot_specs


def statement(period, published, earnings, **fields):
    return {
        "period": period,
        "published_at": published,
        "earnings": earnings,
        "source": published,
        "basis": "nominal",
        "scope": "consolidated",
        "sector": "industrial",
        "sales": earnings * 10,
        "ebitda": earnings * 2,
        "net_debt": 100,
        "equity": 500,
        **fields,
    }


def snapshot():
    return ValuationSnapshot.model_validate(
        {
            "symbol": "TEST.IS",
            "filings": [
                statement("2023-03-31", "2023-05-02T12:00Z", 10, eps=0.1),
                statement("2023-12-31", "2024-02-01T12:00Z", 70, eps=1),
                statement("2024-03-31", "2024-05-01T12:00Z", 20, eps=0.1),
                statement("2024-12-31", "2025-02-01T12:00Z", 80, eps=0.8),
                statement("2025-03-31", "2025-05-02T15:01Z", 40, eps=0.5),
            ],
            "capital": [
                {
                    "effective": "2023-01-01",
                    "published_at": "2023-01-01T00:00Z",
                    "shares": 100,
                    "source": "initial",
                },
                {
                    "Date": "2025-05-06",
                    "published_at": "2025-04-30T00:00Z",
                    "Capital": 100,
                    "nominal_try": 0.5,
                    "treasury_shares": 0,
                    "source": "bonus",
                },
            ],
            "closes": [
                {"at": f"2025-05-{day}T18:00:00+03:00", "source": "raw", "unadjusted_try": price}
                for day, price in [("02", 10), ("05", 10), ("06", 5)]
            ],
        }
    )


def disclosure(key):
    return {
        "id": key,
        "title": "Finansal Rapor",
        "type": "FR",
        "symbols": ["TEST", "ABC"],
        "summary": "Annual",
        "published_at": "2025-05-03T00:10:00+03:00",
        "attachment_count": 0,
    }


class HistoricalTests(unittest.TestCase):
    def test_publication_cutoff_ttm_and_ex_date(self):
        first, second, third = snapshot().calculate()
        self.assertEqual(first["as_of_quarter"], "2024-12")
        self.assertEqual(first["values"]["pe"], 12.5)
        self.assertEqual(second["values"], third["values"])
        self.assertEqual(second["values"]["pe"], 10)
        self.assertEqual(second["values"]["pb"], 2)
        self.assertEqual(second["values"]["evSales"], 1.1)
        self.assertEqual(second["values"]["evEbitda"], 5.5)
        self.assertAlmostEqual(second["values"]["peg"], 0.5)
        self.assertEqual(third["inputs"][1]["source"], "bonus")

    def test_incompatible_inflation_dates_and_restatements(self):
        data = snapshot()
        original = next(filing for filing in data.filings if filing.period == date(2024, 3, 31))
        original.basis = "2024-03"
        values = data.calculate()[1]["values"]
        self.assertEqual(
            values, {"pe": None, "pb": 2, "evSales": None, "evEbitda": None, "peg": None}
        )
        revised = original.model_dump()
        revised.update(
            basis="nominal", published_at="2025-05-05T15:30:00Z", earnings=10, source="restated"
        )
        data = ValuationSnapshot.model_validate(
            {**data.model_dump(by_alias=True), "filings": [*data.filings, revised]}
        )
        _, before, after = data.calculate()
        self.assertIsNone(before["values"]["pe"])
        self.assertAlmostEqual(after["values"]["pe"], 1000 / 110)
        self.assertEqual(after["inputs"][-1]["source"], "restated")

    def test_financial_and_unknown_capital(self):
        data = snapshot()
        for filing in data.filings:
            filing.sector = "financial"
        data.capital[1].nominal_try = 3
        _, bank, unknown = data.calculate()
        self.assertIsNone(bank["values"]["evSales"])
        self.assertEqual(bank["values"]["pe"], 10)
        self.assertTrue(all(v is None for v in unknown["values"].values()))
        with self.assertRaises(ValidationError):
            ValuationSnapshot.model_validate(
                {**data.model_dump(by_alias=True), "closes": data.closes * 2}
            )

    def test_kap_attributable_values_and_unsupported_units(self):
        rows = [
            {"type": "row", "label": "Sunum Para Birimi", "value": "TL"},
            {"type": "row", "label": "Finansal Tablo Niteliği", "value": "Konsolide"},
            {"type": "row", "label": "", "value": "Cari Dönem 01.01.2025 - 03.03.2025"},
            {
                "type": "fact",
                "role": "general_role_210015",
                "label": "ifrs-full_EquityAttributableToOwnersOfParent",
                "value": "125",
            },
            {
                "type": "fact",
                "role": "general_role_610000",
                "label": "ifrs-full_EquityAttributableToOwnersOfParent",
                "value": "300",
            },
        ]
        detail = {**disclosure(7), "year": 2025, "quarter": 1, "content": rows, "url": "KAP:7"}
        with self.assertRaisesRegex(ValueError, "period"):
            filing_from_kap(detail, basis="2025-03", sector="industrial")
        rows[2]["value"] = "Cari Dönem 01.01.2025 - 31.03.2025"
        filing = filing_from_kap(detail, basis="2025-03", sector="industrial")
        self.assertEqual(filing.equity, 125)
        self.assertIsNone(filing.net_debt)
        self.assertIsNone(filing.eps)
        rows[0]["value"] = "USD"
        with self.assertRaisesRegex(ValueError, "currency"):
            filing_from_kap(detail, basis="2025-03", sector="industrial")

    def test_comparative_filing_uses_prior_income_column(self):
        rows = [
            {"type": "row", "label": "Sunum Para Birimi", "value": "TL"},
            {"type": "row", "label": "Finansal Tablo Niteliği", "value": "Konsolide"},
            {
                "type": "row",
                "label": "",
                "value": (
                    "Cari Dönem 01.01.2026 - 30.09.2026 | Önceki Dönem 01.01.2025 - 30.09.2025"
                ),
            },
            {
                "type": "fact",
                "role": "general_role_310000",
                "label": "ifrs-full_Revenue",
                "value": "1000",
                "previous": "900",
            },
            {
                "type": "fact",
                "role": "general_role_310000",
                "label": "ifrs-full_ProfitLossAttributableToOwnersOfParent",
                "value": "100",
                "previous": "80",
            },
            {
                "type": "fact",
                "role": "general_role_310000",
                "label": "ifrs-full_ProfitLossFromOperatingActivities",
                "value": "150",
                "previous": "120",
            },
            {
                "type": "fact",
                "role": "general_role_520003",
                "label": "ifrs-full_AdjustmentsForDepreciationAndAmortisationExpense",
                "value": "50",
                "previous": "40",
            },
            {
                "type": "fact",
                "role": "general_role_210015",
                "label": "ifrs-full_EquityAttributableToOwnersOfParent",
                "value": "500",
                "previous": "450",
            },
            {
                "type": "fact",
                "role": "general_role_310000",
                "label": "ifrs-full_BasicEarningsLossPerShareFromContinuingOperations",
                "value": "0.5",
                "previous": "0.4",
            },
        ]
        detail = {**disclosure(7), "year": 2026, "quarter": 3, "content": rows, "url": "KAP:7"}
        current = filing_from_kap(detail, basis="nominal", sector="industrial")
        comparative = comparative_filing_from_kap(detail, basis="nominal", sector="industrial")
        self.assertEqual(
            (current.period.isoformat(), current.earnings, current.equity),
            (
                "2026-09-30",
                100,
                500,
            ),
        )
        self.assertEqual(
            (
                comparative.period.isoformat(),
                comparative.earnings,
                comparative.sales,
                comparative.ebitda,
            ),
            ("2025-09-30", 80, 900, 160),
        )
        self.assertIsNone(comparative.equity)
        self.assertIsNone(comparative.net_debt)
        self.assertEqual((current.eps, comparative.eps), (0.5, 0.4))
        self.assertEqual(comparative.source, "KAP:7#comparative")
        self.assertEqual(comparative.published_at, current.published_at)
        rows[2]["value"] = "Cari Dönem 01.01.2026 - 30.09.2026"
        with self.assertRaisesRegex(ValueError, "period"):
            comparative_filing_from_kap(detail, basis="nominal", sector="industrial")
        rows[2]["value"] = (
            "Cari Dönem 01.01.2026 - 30.09.2026 | Önceki Dönem 01.01.2025 - 30.09.2025"
        )
        for row in rows:
            if row["type"] == "fact":
                row.pop("previous", None)
        with self.assertRaisesRegex(ValueError, "prior-period"):
            comparative_filing_from_kap(detail, basis="nominal", sector="industrial")

    def test_point_in_time_ias29_rebasing_and_correction_timeline(self):
        # Strictly point-in-time: Q2 uses its own 1.2x factor (not Q3's later 1.25x);
        # day before a correction sees the original filing and day after sees the correction.
        filings = [
            statement(
                "2025-12-31",
                "2026-02-25T19:00:00+03:00",
                100,
                basis="fy25",
                equity=500,
                sales=1000,
                ebitda=200,
                eps=1.0,
                source="KAP:1",
            ),
            statement(
                "2026-06-30",
                "2026-08-03T19:00:00+03:00",
                60,
                basis="q2_orig",
                equity=600,
                prior_year_end_equity=600,  # factor = 600 / 500 = 1.2
                sales=600,
                ebitda=120,
                net_debt=0,
                eps=0.6,
                source="KAP:2",
            ),
            statement(
                "2025-06-30",
                "2026-08-03T19:00:00+03:00",
                50,
                basis="q2_orig",
                equity=None,
                sales=500,
                ebitda=100,
                net_debt=None,
                eps=0.5,
                source="KAP:2#comparative",
            ),
            # Correction issued next day revises Q2 earnings from 60 to 80.
            statement(
                "2026-06-30",
                "2026-08-04T19:00:00+03:00",
                80,
                basis="q2_corr",
                equity=600,
                prior_year_end_equity=600,
                sales=600,
                ebitda=120,
                net_debt=0,
                eps=0.8,
                source="KAP:3",
            ),
            statement(
                "2025-06-30",
                "2026-08-04T19:00:00+03:00",
                50,
                basis="q2_corr",
                equity=None,
                sales=500,
                ebitda=100,
                net_debt=None,
                eps=0.5,
                source="KAP:3#comparative",
            ),
        ]
        snap = ValuationSnapshot.model_validate(
            {
                "symbol": "TEST.IS",
                "filings": filings,
                "capital": [
                    {
                        "effective": "2025-01-01",
                        "published_at": "2025-01-01T00:00Z",
                        "shares": 100,
                        "source": "cap",
                    }
                ],
                "closes": [
                    {"at": "2026-08-04T18:15:00+03:00", "source": "raw", "unadjusted_try": 13},
                    {"at": "2026-08-05T18:15:00+03:00", "source": "raw", "unadjusted_try": 15},
                ],
            }
        )
        before_corr, after_corr = snap.calculate()
        # Before correction: TTM earnings = 1.2 * 100 + 60 - 50 = 130 -> PE = 1300 / 130 = 10.
        self.assertAlmostEqual(before_corr["values"]["pe"], 10.0)
        self.assertAlmostEqual(before_corr["values"]["evSales"], 1.0)
        self.assertEqual(before_corr["as_of_source"], "KAP:2")
        # After correction: TTM earnings = 1.2 * 100 + 80 - 50 = 150 -> PE = 1500 / 150 = 10.
        self.assertAlmostEqual(after_corr["values"]["pe"], 10.0)
        self.assertEqual(after_corr["as_of_source"], "KAP:3")

    def test_multi_sector_scales_and_taxonomies(self):
        # Holding company in 1.000.000 TL scale and insurance company in TL scale.
        holding = {
            **disclosure(20),
            "year": 2026,
            "quarter": 3,
            "url": "KAP:20",
            "content": [
                {"type": "row", "label": "Sunum Para Birimi", "value": "1.000.000 TL"},
                {"type": "row", "label": "Finansal Tablo Niteliği", "value": "Konsolide"},
                {
                    "type": "row",
                    "label": "",
                    "value": "Cari Dönem 30.09.2026 | Önceki Dönem 31.12.2025",
                },
                {"type": "row", "label": "", "value": "Cari Dönem 01.01.2026 - 30.09.2026"},
                {
                    "type": "fact",
                    "role": "holding_role_210015",
                    "label": "ifrs-full_EquityAttributableToOwnersOfParent",
                    "value": "850",
                    "previous": "840",
                },
                {
                    "type": "fact",
                    "role": "holding_role_310004",
                    "label": "ifrs-full_ProfitLossAttributableToOwnersOfParent",
                    "value": "56",
                },
            ],
        }
        h = filing_from_kap(holding, basis="KAP:20")
        self.assertEqual(h.sector, "financial")
        self.assertEqual(h.equity, 850_000_000.0)
        self.assertEqual(h.prior_year_end_equity, 840_000_000.0)
        self.assertEqual(h.earnings, 56_000_000.0)

        insurer = {
            **disclosure(21),
            "year": 2026,
            "quarter": 3,
            "url": "KAP:21",
            "content": [
                {"type": "row", "label": "Sunum Para Birimi", "value": "TL"},
                {"type": "row", "label": "Finansal Tablo Niteliği", "value": "Konsolide"},
                {"type": "row", "label": "", "value": "Cari Dönem 01.01.2026 - 30.09.2026"},
                {
                    "type": "fact",
                    "role": "insurance_role_210004",
                    "label": "ifrs-full_Equity",
                    "value": "5000",
                },
                {
                    "type": "fact",
                    "role": "insurance_role_210004",
                    "label": "ifrs-full_NoncontrollingInterests",
                    "value": "500",
                },
                {
                    "type": "fact",
                    "role": "insurance_role_310010",
                    "label": "ifrs-full_ProfitLossAttributableToOwnersOfParent",
                    "value": "1200",
                },
            ],
        }
        ins = filing_from_kap(insurer, basis="KAP:21")
        self.assertEqual(ins.sector, "financial")
        self.assertEqual(ins.equity, 4500.0)
        self.assertEqual(ins.earnings, 1200.0)


class KapAdapterTests(unittest.TestCase):
    def test_explicit_kap_answers_distinguish_updates_from_corrections(self):
        for key, update, correction in [(1712776, "Evet", "Hayır"), (1607068, "Hayır", "Evet")]:
            row = {
                **disclosure(key),
                "related_id": None,
                "content": [
                    {"type": "row", "label": "Yapılan Açıklama Güncelleme mi ?", "value": update},
                    {"type": "row", "label": "Yapılan Açıklama Düzeltme mi ?", "value": correction},
                ],
            }
            (source,) = normalize_kap_disclosures(None, [row], provider="kap").source_revisions
            self.assertEqual(
                (source.is_update, source.is_correction), (update == "Evet", correction == "Evet")
            )

    def test_kap_classes_corporate_actions_and_flags(self):
        rows = [
            {**disclosure(1), "type": "FR"},
            {
                **disclosure(2),
                "type": "ODA",
                "title": "Kar Payı Dağıtım İşlemlerine İlişkin Bildirim",
                "change": "DUZENLENEN",
                "related_id": None,
            },
            {
                **disclosure(3),
                "type": "DKB",
                "title": "SPK İşlem Yasağı Nedeniyle Pay Duyurusu",
                "related_id": 2,
            },
            {**disclosure(4), "type": "DG"},
            {
                **disclosure(6),
                "type": "DKB",
                "title": "Borsada İşlem Gören Tipe Dönüşüm Duyurusu",
            },
        ]
        batch = normalize_kap_disclosures(None, rows, provider="kap")
        sources = {source.external_id: source for source in batch.source_revisions}
        events = {event.primary_filing_key: event for event in batch.events}
        self.assertEqual(
            {key: source.raw_payload["type"] for key, source in sources.items()},
            {"1": "FR", "2": "ODA", "3": "DKB", "4": "DG", "6": "DKB"},
        )
        self.assertEqual(
            {key: source.disclosure_type for key, source in sources.items()},
            {"1": "FR", "2": "CA", "3": "DKB", "4": "DG", "6": "CA"},
        )
        self.assertEqual(
            {key: event.event_kind for key, event in events.items()},
            {
                "kap:1": "earnings",
                "kap:2": "corporate_action",
                "kap:3": "filing",
                "kap:4": "filing",
                "kap:6": "corporate_action",
            },
        )
        self.assertEqual(
            {key: (source.is_update, source.is_correction) for key, source in sources.items()},
            {
                "1": (False, False),
                "2": (False, True),
                "3": (False, False),
                "4": (False, False),
                "6": (False, False),
            },
        )
        self.assertEqual(sources["2"].raw_payload["change"], "DUZENLENEN")
        self.assertIsNone(sources["2"].raw_payload["is_update"])
        self.assertTrue(sources["2"].raw_payload["is_correction"])
        self.assertEqual(sources["3"].raw_payload["related_id"], 2)
        self.assertIsNone(sources["3"].raw_payload["is_correction"])
        changes = ingestion._Changes()
        ingestion._flag_disclosure(
            changes, {"XIST:TEST": uuid4()}, {sources["2"].disclosure_type}, False
        )
        self.assertIn(("borsapy", "daily_prices", "XIST:TEST"), changes.invalidations)
        self.assertEqual(
            changes.dataset_invalidations,
            {("XIST:TEST", "dividends"), ("XIST:TEST", "corporate_actions")},
        )

    def test_istfin_flags_and_material_kap_classes(self):
        rows = [
            {
                **disclosure(5),
                "type": "CA",
                "is_update": True,
                "is_correction": True,
            }
        ]
        (source,) = normalize_istfin_disclosures(None, rows).source_revisions
        self.assertEqual((source.is_update, source.is_correction), (True, True))
        self.assertEqual(
            normalize_istfin_disclosures(None, rows).events[0].event_kind, "corporate_action"
        )
        self.assertTrue(is_kap_corporate_action({"type": "ODA", "title": "Payların Geri Alınması"}))
        self.assertTrue(
            is_kap_corporate_action({"type": "ODA", "title": "Sermaye Artırımı - Azaltımı"})
        )
        self.assertFalse(
            is_kap_corporate_action(
                {"type": "DKB", "title": "SPK İşlem Yasağı Nedeniyle Pay Duyurusu"}
            )
        )
        self.assertFalse(is_kap_corporate_action({"type": "FR", "title": "Kar Payı Dağıtım"}))
        self.assertTrue(is_material_kap_disclosure({"type": "FR"}))
        self.assertTrue(
            is_material_kap_disclosure({"type": "DKB", "title": "Pay Alım Satım Bildirimi"})
        )
        self.assertTrue(
            is_material_kap_disclosure(
                {"type": "ODA", "title": "Kar Payı Dağıtım İşlemlerine İlişkin Bildirim"}
            )
        )
        self.assertFalse(
            is_material_kap_disclosure(
                {"type": "DKB", "title": "SPK İşlem Yasağı Nedeniyle Pay Duyurusu"}
            )
        )
        self.assertFalse(is_material_kap_disclosure({"type": "DG", "title": "Sözleşme"}))


class SnapshotIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        try:
            import pgserver
        except ImportError:
            self.skipTest("pgserver unavailable")
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        server = pgserver.get_server(Path(tmp) / "data")
        self.addCleanup(server.cleanup)
        engine = create_hosted_async_engine(str(server.get_uri()))
        self.addAsyncCleanup(engine.dispose)
        self.wiki = SnapshotWiki(engine)
        await self.wiki.initialize()
        self.tools = {spec.display_name: spec for spec in snapshot_specs(self.wiki)}

    async def call(self, name, **args):
        spec = self.tools[f"data.market.{name}"]
        return (await spec.handler(spec.request_schema(**args))).output

    async def test_import_resume_search_and_body_revisions(self):
        rows = [disclosure(i) for i in range(1, 102)]
        rows[-1]["symbols"] = ["bad symbol"]
        with self.assertRaises(ToolError):
            await self.wiki.import_kap(rows)
        page = await self.wiki.search(Search(limit=100))
        self.assertEqual(len(page.items), 100)
        rows[-1]["symbols"] = ["ABC"]
        await self.wiki.import_kap(rows + [rows[0]])
        await self.wiki.import_kap(rows)
        with self.assertRaises(ToolError):
            await self.call("kap_disclosure", disclosure_id=100)
        detail = {
            **rows[-2],
            "content": [{"type": "text", "value": "Sözleşme imzalandı"}],
            "attachments": [],
            "related_id": 15,
        }
        await self.wiki.import_kap([detail])
        await self.wiki.import_kap(rows)
        result = await self.call(
            "kap_news", symbols=["TEST.IS"], start="2025-05-03", query="sözleşme"
        )
        self.assertEqual([r.id for r in result.items], [100])
        self.assertEqual(
            (await self.call("kap_disclosure", disclosure_id=100)).disclosure.related_id, 15
        )
        result = await self.call("kap_news", symbols=["ABC.IS"], limit=1)
        self.assertEqual(result.next_cursor, 101)
        self.assertEqual((await self.call("kap_news", cursor=result.next_cursor)).items[0].id, 100)
        async with self.wiki.engine.connect() as conn:
            self.assertEqual(
                await conn.scalar(sa.text("select count(*) from wiki_validation.events")), 101
            )
            self.assertIsNone(await conn.scalar(sa.text("select to_regclass('wiki.events')")))

    async def test_corporate_action_filter_preserves_class_and_unknown_flags(self):
        row = {**disclosure(42), "type": "ODA", "title": "Payların Geri Alınması"}
        await self.wiki.import_kap([row])
        for kind in ("ODA", "CA"):
            result = await self.call("kap_news", types=[kind])
            (item,) = result.items
            self.assertEqual((item.type, item.event_type), ("ODA", "CA"))
            self.assertIsNone(item.is_update)
            self.assertIsNone(item.is_correction)

    async def test_native_type_survives_detail_and_overrides_title(self):
        row = {**disclosure(42), "type": "ODA", "title": "Payların Geri Alınması"}
        await self.wiki.import_kap([{**row, "disclosure_class": "DKB"}])
        await self.wiki.import_kap(
            [
                {
                    **row,
                    "type": "DKB",
                    "content": [{"type": "text", "value": "Body"}],
                    "attachments": [],
                }
            ]
        )
        detail = (await self.call("kap_disclosure", disclosure_id=42)).disclosure
        self.assertEqual(
            (detail.type, detail.disclosure_class, detail.event_type), ("ODA", "DKB", "ODA")
        )
        self.assertEqual((await self.call("kap_news", types=["CA"])).items, [])

    async def test_recalculation_and_comparison(self):
        data = snapshot()
        await self.wiki.import_ratios(data)
        args = {"symbol": "XIST:TEST", "limit": 1, "metrics": ["pe", "pb"]}
        output = await self.call("bist_ratios", **args)
        self.assertEqual(output.rows[0].values, {"pe": 10, "pb": 2})
        data.closes[-1].unadjusted_try = 6
        await self.wiki.import_ratios(data)
        revised = await self.call("bist_ratios", **args)
        self.assertEqual(revised.rows[0].values, {"pe": 12, "pb": 2.4})
        reference = RatiosOutput(
            symbol=output.symbol, rows=output.rows, coverage={"narrowed": False}
        )
        self.assertEqual(len(compare_ratios(revised, reference)), 2)
