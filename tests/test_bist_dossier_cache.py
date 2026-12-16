# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import unittest
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from sqlalchemy.dialects import postgresql

from trading_r1.assembly import catalog_tool_registry
from trading_r1.contract.spec import ToolError
from trading_r1.runtime.dispatch import dispatch
from trading_r1.runtime.prompts import build_system_prompt
from trading_r1.runtime.sources import source_scope
from trading_r1.runtime.tool_registry import ToolRegistry, ToolSessionState
from trading_r1.saas.config import HostedConfig
from trading_r1.saas.wiki import adapters, ingestion, jobs, query, service
from trading_r1.saas.wiki.freshness import is_coverage_fresh
from trading_r1.saas.wiki.service import WikiService
from trading_r1.tools.core.evidence import build_evidence_spec
from trading_r1.tools.data.market import bist_data, istfin, wiki
from trading_r1.tools.data.wiki_port import WikiPort, wiki_scope


class _Bibliography:
    def __init__(self) -> None:
        self.items: list[dict] = []

    def add_citation(self, url, title=None, **pin):
        self.items.append({"url": url, "title": title, **pin})
        return len(self.items)

    def link(self, index, record):
        pass


class _ConnectionContext:
    async def __aenter__(self):
        return object()

    async def __aexit__(self, *_):
        return False


class _ToolCachePort:
    def __init__(self) -> None:
        self.rows: dict[tuple[tuple[str, str, str], str], dict] = {}

    async def read_cached_fetch(self, tool_name, args):
        target = service._cache_target(tool_name, args, {})
        if target is None:
            return None
        return self.rows.get((target, query.params_hash(args)))

    async def record_tool_fetch(self, tool_name, args, result_payload, *, as_of=None):
        target = service._cache_target(tool_name, args, result_payload)
        if target is not None:
            self.rows[(target, query.params_hash(args))] = result_payload


class BistCacheToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_cache_hit_returns_payload_without_a_provider_call(self) -> None:
        request = bist_data.BistDataRequest(symbol="THYAO.IS", dataset="profile")
        payload = {
            "dataset": "profile",
            "symbol": "XIST:THYAO",
            "rows": [{"longName": "Turkish Airlines"}],
            "notes": [],
        }
        port = AsyncMock(spec=WikiPort)
        port.read_cached_fetch.return_value = payload
        with (
            patch.object(bist_data.bist, "run", side_effect=AssertionError("provider called")),
            wiki_scope(port),
        ):
            result = await bist_data._handler(request)

        self.assertEqual(result.payload, payload)
        self.assertEqual(result.provenance.source, "borsapy BIST profile")
        port.read_cached_fetch.assert_awaited_once_with(
            "data.market.bist", request.model_dump(mode="json")
        )
        port.record_tool_fetch.assert_not_awaited()

    async def test_cache_miss_fetches_live_and_writes_through(self) -> None:
        request = bist_data.BistDataRequest(symbol="THYAO.IS", dataset="income_statement")
        rows = [{"Item": "Hasılat", "2026Q2": 100}]
        port = AsyncMock(spec=WikiPort)
        port.read_cached_fetch.return_value = None
        with (
            patch.object(bist_data.bist, "run", return_value=(rows, "Provider")),
            wiki_scope(port),
        ):
            result = await bist_data._handler(request)

        self.assertEqual(result.payload["rows"], rows)
        port.record_tool_fetch.assert_awaited_once_with(
            "data.market.bist", request.model_dump(mode="json"), result.payload
        )

    async def test_equivalent_symbol_spellings_share_a_cache_row(self) -> None:
        rows = [{"longName": "Lila Kağıt"}]
        port = _ToolCachePort()
        with (
            patch.object(bist_data.bist, "run", return_value=(rows, "Provider")),
            wiki_scope(port),
        ):
            live = await bist_data._handler(
                bist_data.BistDataRequest(symbol="LILAK.IS", dataset="profile")
            )

        requests = {
            symbol: bist_data.BistDataRequest(symbol=symbol, dataset="profile").model_dump(
                mode="json"
            )
            for symbol in ("LILAK", "LILAK.IS", "XIST:LILAK")
        }
        self.assertEqual(
            {query.params_hash(args) for args in requests.values()},
            {query.params_hash(requests["LILAK.IS"])},
        )
        for symbol, args in requests.items():
            with self.subTest(symbol=symbol):
                self.assertEqual(
                    service._cache_target("data.market.bist", args, {}),
                    ("borsapy", "profile", "XIST:LILAK"),
                )
                self.assertEqual(
                    await port.read_cached_fetch("data.market.bist", args), live.payload
                )

        with (
            patch.object(bist_data.bist, "run", side_effect=AssertionError("provider called")),
            wiki_scope(port),
        ):
            for symbol in ("LILAK.IS", "XIST:LILAK"):
                result = await bist_data._handler(
                    bist_data.BistDataRequest(symbol=symbol, dataset="profile")
                )
                self.assertEqual(result.payload, live.payload)

    async def test_live_error_does_not_return_a_stale_cache_entry(self) -> None:
        request = bist_data.BistDataRequest(symbol="THYAO.IS", dataset="profile")
        port = AsyncMock(spec=WikiPort)
        port.read_cached_fetch.return_value = None
        with (
            patch.object(bist_data.bist, "run", side_effect=ToolError("provider down")),
            wiki_scope(port),
            self.assertRaisesRegex(ToolError, "provider down"),
        ):
            await bist_data._handler(request)

        port.record_tool_fetch.assert_not_awaited()


class IstfinCacheToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_live_disclosure_write_through_does_not_double_prefix_cached_symbols(
        self,
    ) -> None:
        request = istfin.DisclosureRequest(disclosure_id=42)
        detail = istfin.DisclosureDetail(
            id=42,
            title="Quarterly report",
            type="FR",
            symbols=["THYAO"],
            published_at="2026-11-01T10:00:00+03:00",
            is_update=False,
            is_correction=False,
            content=[],
            attachments=[],
        )
        stored: dict = {}
        port = AsyncMock(spec=WikiPort)

        async def read_cached(_tool_name, _args):
            return stored.get("payload")

        async def record(_tool_name, _args, result_payload, *, as_of=None):
            del as_of
            stored["payload"] = result_payload

        port.read_cached_fetch.side_effect = read_cached
        port.record_tool_fetch.side_effect = record
        fetch = AsyncMock(return_value=detail)
        with (
            patch.object(istfin, "fetch_disclosure", fetch),
            wiki_scope(port),
            source_scope(_Bibliography()),
        ):
            live = await istfin._disclosure(request)
            cached = await istfin._disclosure(request)

        self.assertEqual(stored["payload"]["disclosure"]["symbols"], ["XIST:THYAO"])
        self.assertEqual(live.payload["disclosure"]["symbols"], ["XIST:THYAO"])
        self.assertEqual(cached.payload["disclosure"]["symbols"], ["XIST:THYAO"])
        self.assertEqual(fetch.await_count, 1)

    def test_disclosure_cache_freshness_is_immutable_until_invalidated(self) -> None:
        now = datetime(2026, 12, 2, tzinfo=UTC)
        old = now - timedelta(days=30)
        self.assertTrue(is_coverage_fresh("istfin_disclosure", old, now=now).fresh)
        self.assertFalse(
            is_coverage_fresh(
                "istfin_disclosure", old, now=now, invalidated_at=now - timedelta(minutes=1)
            ).fresh
        )

    async def test_kap_corrections_and_updates_invalidate_the_cached_disclosure(self) -> None:
        filing = {
            "id": 912345,
            "title": "Quarterly report",
            "type": "FR",
            "symbols": ["THYAO"],
            "published_at": "2026-10-15T14:00:00+03:00",
        }
        corrected = adapters.normalize_istfin_disclosures(
            "THYAO", [{**filing, "is_correction": True}]
        )
        changes = ingestion._Changes()
        ingestion._flag_kap_disclosure_cache(
            changes, corrected.source_revisions[0], prior_exists=False
        )
        self.assertIn(("istfin", "istfin_disclosure", "KAP:912345"), changes.cache_invalidations)
        conn = AsyncMock()
        await query.invalidate_dataset_cache(conn, changes.cache_invalidations, datetime.now(UTC))
        where_clause = conn.execute.call_args.args[0].whereclause
        self.assertEqual(
            str(
                where_clause.compile(
                    dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
                )
            ),
            "wiki.dataset_cache.provider = 'istfin' AND "
            "wiki.dataset_cache.dataset = 'istfin_disclosure' AND "
            "wiki.dataset_cache.canonical_key = 'KAP:912345'",
        )

        revised = adapters.normalize_istfin_disclosures("THYAO", [filing])
        prior_changes = ingestion._Changes()
        ingestion._flag_kap_disclosure_cache(
            prior_changes, revised.source_revisions[0], prior_exists=True
        )
        self.assertIn(
            ("istfin", "istfin_disclosure", "KAP:912345"), prior_changes.cache_invalidations
        )

        fresh_changes = ingestion._Changes()
        ingestion._flag_kap_disclosure_cache(
            fresh_changes, revised.source_revisions[0], prior_exists=False
        )
        self.assertEqual(fresh_changes.cache_invalidations, set())

    def test_list_and_empty_detail_produce_distinct_disclosure_revisions(self) -> None:
        filing = {
            "id": 912345,
            "title": "Quarterly report",
            "type": "FR",
            "symbols": ["THYAO"],
            "published_at": "2026-10-15T14:00:00+03:00",
        }
        (listed,) = adapters.normalize_istfin_disclosures("THYAO", [filing]).source_revisions
        (detail,) = adapters.normalize_istfin_disclosures(
            "THYAO", [{**filing, "content": []}]
        ).source_revisions
        self.assertTrue(adapters.is_material_kap_disclosure(listed.raw_payload))
        self.assertNotIn("body", listed.raw_payload)
        self.assertEqual(detail.raw_payload["body"], "")
        self.assertNotEqual(listed.revision_key, detail.revision_key)
        self.assertNotEqual(listed.content_sha256, detail.content_sha256)


class DatasetFreshnessTests(unittest.TestCase):
    def test_core_datasets_expire_after_seven_days(self) -> None:
        now = datetime(2026, 12, 2, tzinfo=UTC)
        for dataset in (
            "profile",
            "isin",
            "holders",
            "dividends",
            "capital_changes",
            "corporate_actions",
            "income_statement",
            "balance_sheet",
            "cash_flow",
        ):
            with self.subTest(dataset=dataset):
                self.assertTrue(is_coverage_fresh(dataset, now - timedelta(days=6), now=now).fresh)
                self.assertFalse(is_coverage_fresh(dataset, now - timedelta(days=8), now=now).fresh)

    def test_invalidated_dataset_is_stale_even_inside_its_ttl(self) -> None:
        now = datetime(2026, 12, 2, tzinfo=UTC)
        checked = now - timedelta(hours=1)
        decision = is_coverage_fresh(
            "balance_sheet", checked, now=now, invalidated_at=now - timedelta(minutes=5)
        )
        self.assertFalse(decision.fresh)
        self.assertEqual(decision.reason, "invalidated")

    def test_istfin_ratios_cached_before_the_close_expire_after_it(self) -> None:
        row = {
            "fetched_at": datetime(2026, 12, 2, 15, 0, tzinfo=UTC),
            "invalidated_at": None,
            "as_of": "2026-12-02",
        }
        before_close = service._cache_fresh(
            row, "istfin_ratios", datetime(2026, 12, 2, 15, 0, tzinfo=UTC)
        )
        after_close = service._cache_fresh(
            row, "istfin_ratios", datetime(2026, 12, 2, 15, 30, tzinfo=UTC)
        )
        self.assertTrue(before_close.fresh)
        self.assertFalse(after_close.fresh)


class DisclosureInvalidationTests(unittest.TestCase):
    def test_fr_and_ca_disclosures_invalidate_the_matching_datasets(self) -> None:
        now_changes = ingestion._Changes()
        ingestion._flag_disclosure(now_changes, {"XIST:THYAO": uuid4()}, {"FR"}, False)
        self.assertEqual(
            now_changes.dataset_invalidations,
            {
                ("XIST:THYAO", "income_statement"),
                ("XIST:THYAO", "balance_sheet"),
                ("XIST:THYAO", "cash_flow"),
            },
        )

        cash_changes = ingestion._Changes()
        ingestion._flag_disclosure(cash_changes, {"XIST:THYAO": uuid4()}, {"CA"}, False)
        self.assertEqual(
            cash_changes.dataset_invalidations,
            {("XIST:THYAO", "dividends"), ("XIST:THYAO", "corporate_actions")},
        )


class BistDossierTests(unittest.IsolatedAsyncioTestCase):
    async def test_notes_only_actions_are_cached_and_shown_in_the_dossier(self) -> None:
        key = "XIST:LILAK"
        entity = {"id": uuid4(), "canonical_key": key}
        now = datetime(2026, 12, 2, 12, tzinfo=UTC)
        bundle = {
            dataset: {"payload": {"rows": []}, "fetched_at": now, "invalidated_at": None}
            for dataset in query.dossier_params_hashes(key, entity)
            if dataset != "corporate_actions"
        }
        conn = Mock(execute=AsyncMock(return_value=Mock(mappings=Mock(return_value=[]))))

        @asynccontextmanager
        async def connect():
            yield conn

        conn.begin = connect
        dossier = WikiService(Mock(connect=connect, begin=connect), enable_istfin=False)

        @asynccontextmanager
        async def lock(_key, _deadline):
            yield conn

        async def read_bundle(_conn, _key, *, expected_hashes):
            return {dataset: bundle[dataset] for dataset in expected_hashes if dataset in bundle}

        async def write_cache(_conn, *, dataset, payload, fetched_at, **_kwargs):
            bundle[dataset] = {
                "payload": payload,
                "fetched_at": fetched_at,
                "invalidated_at": None,
            }

        fresh_coverage = [
            {
                "provider": "borsapy",
                "data_family": "financial_statements",
                "status": "ok",
                "last_checked_at": now,
                "covered_through": now,
                "invalidated_at": None,
            },
            {
                "provider": "borsapy",
                "data_family": "daily_prices",
                "status": "ok",
                "last_checked_at": now,
                "covered_through": now,
                "invalidated_at": None,
            },
        ]
        note = "The provider omitted an action with an unresolved date."
        request = bist_data.BistDataRequest(dataset="corporate_actions", symbol=key)
        with (
            patch.object(service, "utc_now", return_value=now),
            patch.object(query, "resolve_entity_key", AsyncMock(return_value=(key, entity))),
            patch.object(query, "fetch_coverage", AsyncMock(return_value=fresh_coverage)),
            patch.object(
                query, "read_entity_cache_bundle", AsyncMock(side_effect=read_bundle)
            ) as read,
            patch.object(
                query, "upsert_dataset_cache", AsyncMock(side_effect=write_cache)
            ) as write,
            patch.object(dossier.sources, "refresh_lock", lock),
            patch.object(bist_data.bist, "run", AsyncMock(return_value=([], [note]))),
        ):
            direct = await bist_data.SPEC.handler(request)
            with wiki_scope(dossier):
                result = await wiki.WIKI_SPECS[0].handler(wiki.DossierRequest(symbol=key))
            view = result.payload

        self.assertEqual(view["corporate_actions"], [])
        self.assertEqual(view["corporate_action_notes"], direct.payload["notes"])
        self.assertIn(note, view["corporate_action_notes"])
        self.assertTrue(view["freshness"]["corporate_actions"]["fresh"])
        self.assertEqual(view["refresh_errors"], {})
        self.assertEqual(write.await_args.kwargs["payload"], direct.payload)
        self.assertIsNone(write.await_args.kwargs["as_of"])
        self.assertEqual(read.await_count, 3)  # Two refresh checks and one final read.

    async def test_dossier_tool_pins_citations_and_resolves_bare_tickers(self) -> None:
        self.assertEqual(adapters.bist_key("LILAK"), "XIST:LILAK")
        self.assertEqual(adapters.bist_key("LILAK.IS"), "XIST:LILAK")
        financial_revision = uuid4()
        event_revision = str(uuid4())
        revisions = [
            {
                "id": str(financial_revision),
                "url": "https://www.kap.org.tr/tr/Bildirim/1",
                "title": "Financial report",
                "revision_key": "2026-11-01",
            },
            {
                "id": event_revision,
                "url": "https://www.kap.org.tr/tr/Bildirim/2",
                "title": "KAP disclosure",
            },
        ]
        view = {
            "entity": {"canonical_key": "XIST:LILAK", "name": "Lila Kağıt"},
            "profile": {"longName": "Lila Kağıt", "industry": "Paper", "ask_size": 1234},
            "key_metrics": [{"metric_key": "revenue", "source_revision_id": financial_revision}],
            "income_statement": [],
            "balance_sheet": [{"Item": "Nakit ve nakit benzerleri", "2025": 125000000}],
            "cash_flow": [],
            "corporate_actions": [],
            "holders": [],
            "events": [
                {
                    "title": "Finansal Rapor",
                    "source_revision_id": str(financial_revision),
                    "source_revision_ids": [event_revision],
                },
                {
                    "title": "Özel Durum Açıklaması",
                    "source_revision_ids": [str(uuid4()), event_revision, str(financial_revision)],
                },
                {"title": "Genel Kurul", "source_revision_id": str(uuid4())},
                *[{"title": "Pay Alım Satım Bildirimi"}] * 5,
                {"title": "Previous filing"},
            ],
            "source_revisions": revisions,
            "freshness": {},
            "refresh_errors": {},
        }
        port = AsyncMock(spec=WikiPort)
        port.read_bist_dossier.return_value = view
        spec = wiki.WIKI_SPECS[0]
        registry = ToolRegistry()
        state = ToolSessionState()
        registry.register(spec)
        registry.register(build_evidence_spec(state.evidence))
        with wiki_scope(port), source_scope(_Bibliography()):
            result = await dispatch(
                spec.name, {"symbol": "LILAK"}, registry=registry, session_state=state
            )

        self.assertTrue(result.ok, result.text)
        port.read_bist_dossier.assert_awaited_once_with("LILAK", force_refresh=False)
        self.assertEqual(result.meta["subject"], "XIST:LILAK")
        payload = result.payload
        self.assertEqual(
            payload["source_revisions"],
            [{**revision, "citation": i} for i, revision in enumerate(revisions, 1)],
        )
        self.assertEqual(payload["key_metrics"][0]["citation"], 1)
        self.assertEqual(
            [event.get("citation") for event in payload["events"]], [1, 2] + [None] * 7
        )
        self.assertEqual(payload["red_flag_signals"], [])
        self.assertIn("industry=Paper", result.text)
        self.assertIn("metric_key=revenue | citation=1", result.text)
        self.assertIn("title=Finansal Rapor | citation=1", result.text)
        self.assertIn("balance_sheet: 1 items, not shown", result.text)
        self.assertNotIn("source_revision_id", result.text)
        self.assertNotIn("ask_size", result.text)
        self.assertNotIn("Nakit ve nakit benzerleri", result.text)
        self.assertNotIn("Previous filing", result.text)
        self.assertEqual(payload["profile"]["ask_size"], 1234)
        self.assertEqual(payload["events"][0]["source_revision_ids"], [event_revision])
        self.assertEqual(payload["events"][8]["title"], "Previous filing")
        lookup = await dispatch(
            "evidence",
            {"id": result.evidence_id, "path": "balance_sheet[0].2025"},
            registry=registry,
            session_state=state,
        )
        self.assertTrue(lookup.ok, lookup.text)
        self.assertEqual(lookup.payload["value"], '"125.00M TRY"')

    async def test_dossier_tool_flags_cash_conversion_free_float_and_kap_events(self) -> None:
        revision = str(uuid4())
        view = {
            "entity": {"canonical_key": "XIST:LILAK"},
            "profile": {"floatShares": 10.1},
            "key_metrics": [
                {
                    "metric_key": key,
                    "period_type": "annual",
                    "period_end": "2025-12-31",
                    "value_numeric": value,
                }
                for key, value in (("net_income", 100), ("operating_cash_flow", 32))
            ],
            "income_statement": [],
            "balance_sheet": [],
            "cash_flow": [],
            "corporate_actions": [],
            "holders": [],
            "events": [
                {"title": "Finansal Rapor", "event_at": "2026-11-29"},
                {
                    "title": "Özel Durum Açıklaması",
                    "headline": "Yönetim Kurulu Üyesinin İSTİFASI",
                    "event_at": "2026-11-28T14:00:00+03:00",
                    "source_revision_ids": [revision],
                },
                {"title": "İDARİ PARA CEZASI", "date": "2026-11-27"},
                {"title": "GÖREVDEN ALMA", "event_at": "2026-11-26"},
                {"title": "Toplantı Ertelendi", "event_at": "2026-11-25"},
                {"title": "Devre Kesici Uygulaması", "event_at": "2026-11-24"},
                {"title": "Temerrüt Açıklaması", "event_at": "2026-11-23"},
            ],
            "source_revisions": [
                {"id": revision, "url": "https://www.kap.org.tr/tr/Bildirim/1"},
            ],
            "freshness": {},
            "refresh_errors": {},
        }
        port = AsyncMock(spec=WikiPort)
        port.read_bist_dossier.return_value = view
        handler = wiki.WIKI_SPECS[0].handler
        with wiki_scope(port), source_scope(_Bibliography()):
            result = await handler(wiki.DossierRequest(symbol="LILAK"))

        self.assertEqual(
            result.payload["red_flag_signals"],
            [
                "Low cash conversion in FY2025 (OCF / net income = 0.32x).",
                "Low free float (10.1%).",
                "2026-11-28 - Yönetim Kurulu Üyesinin İSTİFASI [1]",
                "2026-11-27 - İDARİ PARA CEZASI",
                "2026-11-26 - GÖREVDEN ALMA",
                "2026-11-25 - Toplantı Ertelendi",
                "2026-11-24 - Devre Kesici Uygulaması",
            ],
        )

        view["key_metrics"][0]["period_end"] = "2024-12-31"
        view["profile"]["floatShares"] = 15
        view["events"] = view["events"][-1:]
        with wiki_scope(port):
            result = await handler(wiki.DossierRequest(symbol="LILAK"))
        self.assertEqual(result.payload["red_flag_signals"], ["2026-11-23 - Temerrüt Açıklaması"])

    def test_cash_conversion_uses_matching_annual_statement_rows(self) -> None:
        income_statement = [{"Item": "Net Dönem Kârı (Zararı)", "2025": 200, "2026Q3": 1000}]
        cash_flow = [{"Item": "İşletme Faaliyetlerinden Nakit Akışları", "2025": -50}]
        self.assertEqual(
            wiki._cash_conversion_flag([], income_statement, cash_flow),
            "Low cash conversion in FY2025 (OCF / net income = -0.25x).",
        )
        for income, ocf in ((0, -50), (-200, -50), (200, 100)):
            with self.subTest(income=income, ocf=ocf):
                income_statement[0]["2025"] = income
                cash_flow[0]["2025"] = ocf
                self.assertIsNone(wiki._cash_conversion_flag([], income_statement, cash_flow))

    async def test_dossier_tool_formats_try_scale_and_computes_ttm_dividend_yield(self) -> None:
        view = {
            "entity": {"canonical_key": "XIST:TUPRS", "name": "TUPRAS", "financial_group": "XI_29"},
            "profile": {
                "marketCap": 668_000_000_000.0,
                "netDebt": 14_555_600_000.0,
                "netDebtDisplay": "14.56B TRY",
                "last": 346.75,
            },
            "key_metrics": [
                {
                    "id": str(uuid4()),
                    "entity_id": str(uuid4()),
                    "commit_seq": 100,
                    "metric_key": "close_price_adj",
                    "period_type": "instant",
                    "period_end": "2026-12-01",
                    "status": "available",
                    "value_numeric": "346.75",
                    "unit": "TRY",
                    "currency": "TRY",
                    "inapplicable_reason": None,
                    "superseded_by": None,
                },
                {
                    "id": str(uuid4()),
                    "entity_id": str(uuid4()),
                    "commit_seq": 101,
                    "metric_key": "net_income",
                    "period_type": "quarter",
                    "period_start": "2026-01-01",
                    "period_end": "2026-09-30",
                    "status": "available",
                    "value_numeric": "121300937000.0",
                    "unit": "TRY",
                    "currency": "TRY",
                    "inapplicable_reason": None,
                },
                {
                    "id": str(uuid4()),
                    "entity_id": str(uuid4()),
                    "commit_seq": 102,
                    "metric_key": "operating_cash_flow",
                    "period_type": "annual",
                    "period_start": "2025-01-01",
                    "period_end": "2025-12-31",
                    "status": "available",
                    "value_numeric": "-620000000.0",
                    "unit": "TRY",
                    "currency": "TRY",
                    "inapplicable_reason": None,
                },
                {
                    "id": str(uuid4()),
                    "entity_id": str(uuid4()),
                    "commit_seq": 103,
                    "metric_key": "operating_margin",
                    "period_type": "quarter",
                    "period_end": "2026-06-30",
                    "status": "inapplicable",
                    "value_numeric": None,
                    "unit": "ratio",
                    "currency": None,
                    "inapplicable_reason": "UFRS financial institution",
                },
            ],
            "income_statement": [
                {"Item": "Satis Gelirleri", "2025": 1_032_275_630_748.0, "2024": 890_000_000.0}
            ],
            "balance_sheet": [
                {"Item": "Dönen Varlıklar", "2024": 9e9, "2025": 15e9},
                {"Item": "  Nakit ve Nakit Benzerleri", "2024": 1e9, "2025": 10e9},
                {"Item": "  Finansal Yatırımlar", "2024": 0, "2025": 2e9},
                {"Item": "Duran Varlıklar", "2024": 5e9, "2025": 7e9},
                {"Item": "  Finansal Yatırımlar", "2024": 3e9, "2025": 4e9},
                {"Item": "Kısa Vadeli Yükümlülükler", "2024": 4e9, "2025": 6e9},
                {"Item": "  Finansal Borçlar", "2024": 2e9, "2025": 3e9},
                {"Item": "Uzun Vadeli Yükümlülükler", "2024": 6e9, "2025": 8e9},
                {"Item": "  Finansal Borçlar", "2024": 4e9, "2025": 5e9},
            ],
            "cash_flow": [{"Item": "Isletme Nakit Akisi", "2025": -6_200_000_000.0}],
            "corporate_actions": [
                {
                    "Date": "2026-09-30T00:00:00.000",
                    "action": "dividend",
                    "Amount": 6.747,
                    "TotalDividend": 13_000_000_000.0,
                },
                {
                    "Date": "2026-05-01T00:00:00.000",
                    "action": "capital_change",
                    "BonusFromCapital": 100.0,
                },
                {
                    "Date": "2026-03-16T00:00:00.000",
                    "action": "dividend",
                    "Amount": 10.3799,
                    "TotalDividend": 20_000_000_000.0,
                },
                {
                    "Date": "2025-09-30T00:00:00.000",
                    "action": "dividend",
                    "Amount": 7.4216,
                    "TotalDividend": 14_300_000_000.0,
                },
            ],
            "holders": [],
            "events": [
                {"title": "Genel Kurul Bilgilendirme", "event_at": "2026-12-01"},
                {"title": "Finansal Rapor", "event_at": "2027-02-15T09:00:00+03:00"},
            ],
            "source_revisions": [],
            "freshness": {},
            "refresh_errors": {},
        }
        port = AsyncMock(spec=WikiPort)
        port.read_bist_dossier.return_value = view
        handler = wiki.WIKI_SPECS[0].handler
        with wiki_scope(port), source_scope(_Bibliography()):
            result = await handler(wiki.DossierRequest(symbol="TUPRS"))

        payload = result.payload
        self.assertEqual(payload["profile"]["marketCapDisplay"], "668.00B TRY")
        self.assertNotIn("netDebt", payload["profile"])
        self.assertNotIn("netDebtDisplay", payload["profile"])
        metrics = {m["metric_key"]: m for m in payload["key_metrics"]}
        self.assertNotIn("id", metrics["close_price_adj"])
        self.assertNotIn("commit_seq", metrics["close_price_adj"])
        self.assertNotIn("display", metrics["close_price_adj"])
        self.assertNotIn("period_label", metrics["close_price_adj"])
        self.assertEqual(metrics["net_income"]["display"], "121.30B TRY")
        self.assertEqual(metrics["net_income"]["period_start"], "2026-01-01")
        self.assertEqual(metrics["net_income"]["period_label"], "9M2026")
        self.assertEqual(metrics["operating_cash_flow"]["display"], "-620.00M TRY")
        self.assertEqual(metrics["operating_cash_flow"]["period_label"], "FY2025")
        self.assertEqual(
            metrics["operating_margin"]["inapplicable_reason"], "UFRS financial institution"
        )
        self.assertEqual(payload["income_statement"][0]["2025"], "1032.28B TRY")
        self.assertEqual(payload["income_statement"][0]["2024"], "890.00M TRY")
        self.assertEqual(payload["cash_flow"][0]["2025"], "-6.20B TRY")
        self.assertEqual(payload["corporate_actions"][0]["TotalDividendDisplay"], "13.00B TRY")
        self.assertEqual(
            payload["net_debt_summary"],
            {
                "net_debt_try": -4e9,
                "net_debt_display": "-4.00B TRY",
                "position": "net_cash",
                "period": "2025",
                "cash_display": "12.00B TRY",
                "borrowings_display": "8.00B TRY",
                "lag_note": (
                    "Balance sheet net debt is from 2025 (2025-12-31), older than the latest "
                    "statement period (2026-09-30). State the balance sheet date when citing."
                ),
            },
        )
        self.assertIn("2027-02-15", payload["filing_lag_note"])
        self.assertIn("2026-09-30", payload["filing_lag_note"])
        self.assertIn("structured feed lag, not a late company filing", payload["filing_lag_note"])
        self.assertEqual(payload["period_freshness"]["status"], "feed_behind_kap")
        self.assertEqual(
            payload["period_freshness"]["income_statement_period"], "9M2026 (2026-09-30)"
        )
        self.assertEqual(payload["period_freshness"]["cash_flow_period"], "FY2025 (2025-12-31)")
        self.assertEqual(payload["period_freshness"]["balance_sheet_period"], "2025 (2025-12-31)")
        self.assertEqual(payload["period_freshness"]["latest_kap_financial_report"], "2027-02-15")

        ttm = payload["ttm_dividend_yield"]
        self.assertEqual(ttm["payout_count"], 2)
        self.assertEqual(ttm["ttm_dividend_per_share_try"], 17.1269)
        self.assertEqual(ttm["gross_yield_pct"], 4.94)
        self.assertIn("capital change", ttm["note"])
        self.assertNotIn("extra dividend cycle", ttm["note"])

        # Corporate actions refresh error suppresses TTM yield instead of reporting 0%.
        port.read_bist_dossier.return_value = {
            **view,
            "entity": {**view["entity"], "financial_group": "UFRS"},
            "refresh_errors": {"corporate_actions": "timeout"},
        }
        with wiki_scope(port), source_scope(_Bibliography()):
            errored = await handler(wiki.DossierRequest(symbol="TUPRS"))
        self.assertIsNone(errored.payload["ttm_dividend_yield"])
        self.assertIsNone(errored.payload["net_debt_summary"])

    def test_period_labels_distinguish_cumulative_and_standalone_quarters(self) -> None:
        for start, end, label in (
            ("2026-01-01", "2026-03-31", "3M2026"),
            ("2026-01-01", "2026-06-30", "6M2026"),
            ("2025-10-01", "2025-12-31", "Q4 2025"),
        ):
            with self.subTest(label=label):
                (metric,) = wiki._clean_key_metrics([{"period_start": start, "period_end": end}])
                self.assertEqual(metric["period_start"], start)
                self.assertEqual(metric["period_label"], label)

    def test_net_debt_uses_only_cash_and_borrowings_from_the_latest_period(self) -> None:
        rows = [
            {"Item": "Nakit ve Nakit Benzerleri", "2026Q2": 10e9, "2026Q3": 1e9},
            {"Item": "Kısa Vadeli Borçlanmalar", "2026Q2": 1e9, "2026Q3": 2e9},
            {"Item": "Uzun Vadeli Finansal Borçlar", "2026Q2": 1e9, "2026Q3": 3e9},
        ]
        self.assertEqual(
            wiki._compute_net_debt(rows, date(2026, 9, 30)),
            {
                "net_debt_try": 4e9,
                "net_debt_display": "4.00B TRY",
                "position": "net_debt",
                "period": "2026Q3",
                "cash_display": "1.00B TRY",
                "borrowings_display": "5.00B TRY",
            },
        )
        for row in rows[1:]:
            row["2026Q3"] = None
        self.assertIsNone(wiki._compute_net_debt(rows))
        rows = [{key: value for key, value in row.items() if key != "2026Q3"} for row in rows]
        summary = wiki._compute_net_debt(rows, date(2026, 9, 30))
        self.assertIn("2026Q2 (2026-06-30)", summary["lag_note"])

    def test_dividend_calendar_shift_warns_for_three_payouts_or_a_330_day_span(self) -> None:
        metrics = [
            {
                "metric_key": "close_price_adj",
                "period_end": "2026-12-01",
                "status": "available",
                "value_numeric": 100,
            },
        ]
        for payout_dates in (
            ("2025-12-16", "2026-04-24", "2026-10-30"),
            ("2026-01-04", "2026-11-30"),
        ):
            with self.subTest(payout_dates=payout_dates):
                actions = [{"Date": day, "action": "dividend", "Amount": 5} for day in payout_dates]
                actions.append({"Date": "2026-06-01", "action": "capital_change"})
                result = wiki._compute_ttm_dividend_yield(metrics, actions, {})
                self.assertEqual(result["payout_count"], len(payout_dates))
                self.assertIn("extra dividend cycle", result["note"])
                self.assertIn("annual run-rate payout", result["note"])
                self.assertIn("capital change", result["note"])

    def test_filing_lag_compares_reported_periods_before_falling_back_to_75_days(self) -> None:
        metrics = [
            {"period_type": "quarter", "period_end": "2026-06-30"},
            {"period_type": "quarter", "period_end": "2026-09-30"},
            {"period_type": "instant", "period_end": "2026-12-15", "metric_key": "pe"},
        ]
        statement_end = wiki._latest_statement_end(metrics)
        # Same-period correction published >75 days after quarter end is not feed lag.
        self.assertIsNone(
            wiki._filing_lag_note(
                statement_end, [{"headline": "3Q26 Finansal Rapor", "date": "2026-12-15"}]
            )
        )
        # Newer reported period triggers feed lag even within 75 days of its own period end.
        newer_note = wiki._filing_lag_note(
            date(2025, 12, 31),
            [
                {
                    "title": "Finansal Rapor",
                    "summary": "01.01.2026 - 30.09.2026 Dönemi Finansal Rapor",
                    "event_at": "2026-11-03",
                }
            ],
        )
        self.assertIn("2026-11-03", newer_note)
        self.assertIn("2026-09-30", newer_note)
        self.assertIn("structured feed lag, not a late company filing", newer_note)
        # Without a parseable period, fall back to the >75-day threshold.
        self.assertIsNone(
            wiki._filing_lag_note(
                statement_end, [{"title": "Finansal Rapor", "date": "2026-12-14"}]
            )
        )
        fallback_note = wiki._filing_lag_note(
            statement_end, [{"title": "Finansal Rapor", "date": "2026-12-15"}]
        )
        self.assertIn("2026-12-15", fallback_note)
        self.assertIn("Reconcile against the newer KAP filing", fallback_note)

    def test_period_freshness_and_quarterly_net_debt_distinguish_mixed_incomplete_and_ufrs(
        self,
    ) -> None:
        partial_bs = [
            {"Item": "Dönen Varlıklar", "2025": 50e9},
            {"Item": "  Nakit ve Nakit Benzerleri", "2025": 50e9},
            {"Item": "Kısa Vadeli Yükümlülükler", "2025": 10e9},
            {"Item": "  Finansal Borçlar", "2025": 10e9},
        ]
        self.assertIsNone(wiki._compute_net_debt(partial_bs, date(2025, 12, 31)))

        annual_bs = [
            {"Item": "Dönen Varlıklar", "2025": 50e9},
            {"Item": "  Nakit ve Nakit Benzerleri", "2025": 10e9},
            {"Item": "Kısa Vadeli Yükümlülükler", "2025": 20e9},
            {"Item": "  Finansal Borçlar", "2025": 10e9},
            {"Item": "Uzun Vadeli Yükümlülükler", "2025": 30e9},
            {"Item": "  Finansal Borçlar", "2025": 20e9},
        ]
        quarterly_obs = [
            {
                "metric_key": "net_debt",
                "period_type": "quarter",
                "period_end": "2026-09-30",
                "status": "available",
                "value_numeric": "50000000000",
            }
        ]
        summary = wiki._compute_net_debt(annual_bs, date(2026, 9, 30), quarterly_obs)
        self.assertEqual(summary["period"], "2026Q3")
        self.assertEqual(summary["net_debt_display"], "50.00B TRY")
        self.assertNotIn("lag_note", summary)

        # Income-only data must not report "aligned".
        income_only = [
            {"metric_key": "revenue", "period_end": "2026-09-30", "period_label": "9M2026"}
        ]
        self.assertEqual(
            wiki._period_freshness(income_only, [], None, None, {})["status"], "incomplete"
        )
        # UFRS uses balance_sheet directly even when net_debt_summary is suppressed.
        ufrs_aligned = wiki._period_freshness(
            [{"metric_key": "net_income", "period_end": "2025-12-31", "period_label": "FY2025"}],
            [],
            None,
            None,
            {},
            balance_sheet=[{"Item": "Krediler", "2025": 100}],
            financial_group="UFRS",
        )
        self.assertEqual(ufrs_aligned["status"], "aligned")
        self.assertEqual(ufrs_aligned["balance_sheet_period"], "2025 (2025-12-31)")

        metrics = [
            {"metric_key": "revenue", "period_end": "2026-09-30", "period_label": "9M2026"},
            {
                "metric_key": "operating_cash_flow",
                "period_end": "2025-12-31",
                "period_label": "FY2025",
            },
        ]
        mixed = wiki._period_freshness(metrics, [], summary, None, {})
        self.assertEqual(mixed["status"], "mixed_periods")
        failed = wiki._period_freshness(
            metrics, [], None, None, {"balance_sheet": "borsapy failed"}
        )
        self.assertEqual(failed["status"], "refresh_failed")
        self.assertEqual(failed["failed_statement_sources"], ["balance_sheet"])

    def test_missing_datasets_include_core_and_enabled_istfin_families(self) -> None:
        now = datetime(2026, 12, 2, tzinfo=UTC)
        fresh = {"fetched_at": now, "invalidated_at": None}
        bundle = {dataset: fresh for dataset in ("income_statement", "balance_sheet")}
        service = WikiService(Mock())
        expected_hashes = query.dossier_params_hashes("XIST:LILAK", {})
        missing = service._missing_datasets(bundle, {}, now, False, expected_hashes)
        self.assertIn("profile", missing)
        self.assertIn("cash_flow", missing)
        self.assertNotIn("income_statement", missing)
        self.assertIn("financial_statements", missing)
        self.assertIn("daily_prices", missing)
        self.assertIn("daily_ratios", missing)
        self.assertIn("kap_disclosures", missing)

    async def test_cold_profile_fetch_holds_refresh_lock_and_respects_deadline(self) -> None:
        key = "XIST:LILAK"
        worker_db = Mock()
        worker_db.connect = lambda: _ConnectionContext()
        wiki = WikiService(worker_db, enable_istfin=False)
        locked = False
        profile_started = False
        profile_cancelled = False
        entered_deadline = None
        loop = asyncio.get_running_loop()
        timeout_at = asyncio.timeout_at

        @asynccontextmanager
        async def lock(lock_key: str, deadline: float):
            nonlocal locked, entered_deadline
            self.assertEqual(lock_key, key)
            entered_deadline = deadline
            locked = True
            try:
                yield Mock(begin=_ConnectionContext)
            finally:
                locked = False

        async def refresh(refresh_key: str, dataset: str) -> None:
            nonlocal profile_started, profile_cancelled
            self.assertTrue(locked)
            self.assertEqual((refresh_key, dataset), (key, "profile"))
            profile_started = True
            try:
                await asyncio.Event().wait()
            finally:
                profile_cancelled = True

        def short_timeout(deadline: float):
            self.assertEqual(deadline, entered_deadline)
            return timeout_at(loop.time() + 0.01)

        with (
            patch.object(
                query, "resolve_entity_key", AsyncMock(return_value=(key, None))
            ) as resolve,
            patch.object(wiki.sources, "refresh_lock", lock),
            patch.object(wiki, "_refresh_bist_dataset", side_effect=refresh),
            patch.object(service.asyncio, "timeout_at", side_effect=short_timeout),
            self.assertRaisesRegex(
                ToolError, f"Timed out waiting for company profile for {key}"
            ) as raised,
        ):
            await asyncio.wait_for(wiki.read_bist_dossier("LILAK"), timeout=1)

        self.assertEqual(raised.exception.code, "wiki_timeout")
        self.assertEqual(resolve.await_count, 2)
        self.assertTrue(profile_started)
        self.assertTrue(profile_cancelled)
        self.assertFalse(locked)

    async def test_dossier_refreshes_missing_datasets_in_parallel_and_reports_errors(self) -> None:
        key = "XIST:LILAK"
        entity = {"id": uuid4(), "canonical_key": key}
        refreshed: list[str] = []
        parallel = 0
        max_parallel = 0

        async def refresh(_key: str, dataset: str, _deadline: float) -> None:
            nonlocal parallel, max_parallel
            refreshed.append(dataset)
            parallel += 1
            max_parallel = max(max_parallel, parallel)
            await asyncio.sleep(0)
            parallel -= 1
            if dataset == "profile":
                raise ToolError("profile unavailable", code="wiki_provider_error")

        @asynccontextmanager
        async def lock(_key: str, _deadline: float):
            yield Mock(begin=_ConnectionContext)

        view = {
            "entity": {"canonical_key": key},
            "profile": None,
            "key_metrics": [],
            "income_statement": [],
            "balance_sheet": [],
            "cash_flow": [],
            "corporate_actions": [],
            "holders": [],
            "events": [],
            "source_revisions": [],
            "freshness": {},
            "refresh_errors": {},
        }
        worker_db = Mock()
        worker_db.connect = lambda: _ConnectionContext()
        service = WikiService(worker_db, enable_istfin=False)
        with (
            patch.object(query, "resolve_entity_key", AsyncMock(return_value=(key, entity))),
            patch.object(query, "read_entity_cache_bundle", AsyncMock(return_value={})),
            patch.object(query, "fetch_coverage", AsyncMock(return_value=[])),
            patch.object(query, "fetch_dossier_view", AsyncMock(return_value=view)),
            patch.object(service.sources, "refresh_lock", lock),
            patch.object(service, "_refresh_dataset", side_effect=refresh),
        ):
            result = await service.read_bist_dossier("LILAK")

        self.assertCountEqual(
            refreshed,
            (
                "profile",
                "income_statement",
                "balance_sheet",
                "cash_flow",
                "corporate_actions",
                "holders",
                "financial_statements",
                "daily_prices",
            ),
        )
        self.assertGreater(max_parallel, 1)
        self.assertEqual(result["refresh_errors"]["profile"], "profile unavailable")

    async def test_ambiguous_ufrs_entity_revalidates_before_statement_cache_refresh(self) -> None:
        key = "XIST:BASGZ"
        now = datetime(2026, 12, 8, 12, tzinfo=UTC)
        entity = {
            "id": uuid4(),
            "canonical_key": key,
            "financial_group": "UFRS",
            "sector": "MALİ KURULUŞLAR",
            "metadata": {},
        }
        order: list[tuple[str, str | None]] = []
        cache: dict[tuple[str, str], dict] = {}

        async def resolve(_conn, _key):
            return key, dict(entity)

        async def read_bundle(_conn, _key, *, expected_hashes):
            return {
                dataset: cache[(dataset, digest)]
                for dataset, digest in expected_hashes.items()
                if (dataset, digest) in cache
            }

        async def refresh(_key: str, dataset: str, _deadline: float) -> None:
            order.append((dataset, entity["financial_group"]))
            if dataset == "financial_statements":
                entity["financial_group"] = "XI_29"
                return
            req = query.dossier_dataset_request(key, dataset, entity)
            if req is not None:
                digest = query.params_hash(req.model_dump(mode="json"))
                cache[(dataset, digest)] = {
                    "payload": {"rows": [{"Item": "Hasılat", "2025": 100}]},
                    "fetched_at": now,
                    "invalidated_at": None,
                }

        @asynccontextmanager
        async def lock(_key: str, _deadline: float):
            yield Mock(begin=_ConnectionContext)

        fresh_coverage = [
            {
                "provider": "borsapy",
                "data_family": "financial_statements",
                "status": "ok",
                "last_checked_at": now,
                "covered_through": now,
                "invalidated_at": None,
            },
            {
                "provider": "borsapy",
                "data_family": "daily_prices",
                "status": "ok",
                "last_checked_at": now,
                "covered_through": now,
                "invalidated_at": None,
            },
        ]
        worker_db = Mock()
        worker_db.connect = lambda: _ConnectionContext()
        wiki_service = WikiService(worker_db, enable_istfin=False)
        with (
            patch.object(service, "utc_now", return_value=now),
            patch.object(query, "resolve_entity_key", AsyncMock(side_effect=resolve)),
            patch.object(query, "read_entity_cache_bundle", AsyncMock(side_effect=read_bundle)),
            patch.object(query, "fetch_coverage", AsyncMock(return_value=fresh_coverage)),
            patch.object(
                query,
                "fetch_dossier_view",
                AsyncMock(
                    side_effect=lambda _conn, ent, bdl: {
                        "entity": ent,
                        "income_statement": (bdl.get("income_statement") or {})
                        .get("payload", {})
                        .get("rows", []),
                        "cash_flow": (bdl.get("cash_flow") or {})
                        .get("payload", {})
                        .get("rows", []),
                    }
                ),
            ),
            patch.object(wiki_service.sources, "refresh_lock", lock),
            patch.object(wiki_service, "_refresh_dataset", side_effect=refresh),
        ):
            view = await wiki_service.read_bist_dossier("BASGZ")

        self.assertEqual(order[0], ("financial_statements", "UFRS"))
        self.assertIn(("cash_flow", "XI_29"), order[1:])
        self.assertIn(("income_statement", "XI_29"), order[1:])
        self.assertEqual(view["entity"]["financial_group"], "XI_29")
        self.assertTrue(view["income_statement"])
        self.assertTrue(view["cash_flow"])

    async def test_ufrs_bank_statements_use_the_entity_reporting_group(self) -> None:
        key = "XIST:GARAN"
        entity = {"financial_group": "UFRS", "sector": "Banking"}
        requests = []

        def fetch(_bp, req, _ticker):
            requests.append(req)
            return ([{"Item": "Krediler", "2026Q3": 100}], "Provider")

        async def run(_subject, _dataset, load):
            return load(object())

        worker_db = Mock()
        worker_db.connect = lambda: _ConnectionContext()
        wiki = WikiService(worker_db)
        persist = AsyncMock()
        with (
            patch.object(query, "resolve_entity_key", AsyncMock(return_value=(key, entity))),
            patch.object(wiki, "_persist_tool_fetch", persist),
            patch.object(bist_data, "_fetch", side_effect=fetch),
            patch.object(service.bist, "run", side_effect=run),
        ):
            await wiki._refresh_bist_dataset(key, "income_statement")
            await wiki._refresh_bist_dataset(key, "cash_flow")
        self.assertEqual(len(requests), 1)
        request = requests[0]
        self.assertEqual(
            (request.cadence, request.periods, request.financial_group), ("annual", 4, "UFRS")
        )
        persisted_params = persist.await_args.args[1]
        self.assertEqual(persisted_params["financial_group"], "UFRS")
        self.assertEqual(
            query.dossier_params_hashes(key, entity)["income_statement"],
            query.params_hash(persisted_params),
        )

    async def test_dossier_refresh_preserves_bist_notes_for_cache_hits(self) -> None:
        key = "XIST:LILAK"
        entity = {"financial_group": "XI_29", "sector": "Paper"}
        rows = [{"Item": "Hasılat", "2026Q3": 100}]

        def fetch(_bp, _req, _ticker):
            return rows, "Provider"

        async def run(_subject, _dataset, load):
            return load(object())

        worker_db = Mock()
        worker_db.connect = lambda: _ConnectionContext()
        wiki = WikiService(worker_db)
        persist = AsyncMock()
        with (
            patch.object(query, "resolve_entity_key", AsyncMock(return_value=(key, entity))),
            patch.object(wiki, "_persist_tool_fetch", persist),
            patch.object(bist_data, "_fetch", side_effect=fetch),
            patch.object(service.bist, "run", side_effect=run),
        ):
            await wiki._refresh_bist_dataset(key, "income_statement")
        payload = persist.await_args.args[2]

        with patch.object(bist_data.bist, "run", return_value=(rows, "Provider")):
            live = await bist_data._handler(
                bist_data.BistDataRequest(symbol="LILAK.IS", dataset="income_statement")
            )
        self.assertEqual(payload["notes"], live.payload["notes"])

        port = AsyncMock(spec=WikiPort)
        port.read_cached_fetch.return_value = payload
        with wiki_scope(port):
            cached = await bist_data._handler(
                bist_data.BistDataRequest(symbol="LILAK.IS", dataset="income_statement")
            )
        self.assertEqual(cached.payload["notes"], live.payload["notes"])


class IstfinPacingTests(unittest.IsolatedAsyncioTestCase):
    def test_material_disclosure_filter_and_body_condensing(self) -> None:
        self.assertTrue(adapters.is_material_kap_disclosure({"type": "FR"}))
        self.assertTrue(adapters.is_material_kap_disclosure({"type": "CA"}))
        self.assertTrue(
            adapters.is_material_kap_disclosure(
                {"type": "ODA", "title": "Yeni İş İlişkisi Hakkında"}
            )
        )
        self.assertFalse(
            adapters.is_material_kap_disclosure(
                {"type": "ODA", "title": "Genel Kurul Bilgilendirme"}
            )
        )
        text = adapters.condense_disclosure_content(
            [
                {"label": "Başlık", "value": "Sözleşme"},
                {"label": "Detay", "value": "x" * 3000},
            ],
            limit=20,
        )
        self.assertLessEqual(len(text), 20)
        self.assertTrue(text.startswith("Başlık Sözleşme"))

    def test_retry_after_above_the_retry_window_is_not_retried_early(self) -> None:
        self.assertIsNone(
            jobs._retry_after_seconds(
                ToolError("IstFin rate limit reached. Retry after 9 seconds.")
            )
        )
        self.assertEqual(
            jobs._retry_after_seconds(
                ToolError("IstFin rate limit reached. Retry after 4 seconds.")
            ),
            4.0,
        )
        self.assertEqual(jobs._retry_after_seconds(ToolError("rate limited")), 1.1)

    async def _run_refresh(self, family: str, responses: list) -> tuple:
        registered = {}

        def register(**options):
            def decorate(function):
                registered[options["name"]] = function
                return function

            return decorate

        @asynccontextmanager
        async def lock(_self, _key, _deadline):
            yield Mock(begin=_ConnectionContext)

        fetch = AsyncMock(side_effect=responses)
        record = AsyncMock()
        ingest = AsyncMock()
        database = Mock(dispose=AsyncMock())
        fetch_name = "fetch_news" if family == "kap_disclosures" else "fetch_ratios"
        with (
            patch.object(jobs.DBOS, "step", side_effect=register),
            patch.object(jobs.DBOS, "workflow", side_effect=register),
            patch.object(jobs, "create_hosted_async_engine", return_value=database),
            patch.object(service.SourceRefresher, "refresh_lock", lock),
            patch.object(service.SourceRefresher, "coverage", AsyncMock(return_value={})),
            patch.object(service.IngestionService, "ingest_batch", ingest),
            patch.object(service.IngestionService, "record_coverage_failure", record),
            patch.object(query, "resolve_entity_key", AsyncMock(return_value=("XIST:TEST", None))),
            patch.object(istfin, fetch_name, fetch),
            patch.object(jobs, "_refresh_material_bodies", AsyncMock(return_value=0)),
            patch.object(jobs.asyncio, "sleep", AsyncMock()) as sleep,
        ):
            jobs.register_refresh_workflow(
                HostedConfig(database_url="postgresql://test", enable_istfin=True)
            )
            count = await registered["qua_wiki_refresh_sources"](["XIST:TEST"], family)
        database.dispose.assert_awaited_once()
        return count, fetch, sleep, record, ingest

    @staticmethod
    def _kap_page(disclosure_id: int, next_cursor: int | None) -> istfin.NewsOutput:
        return istfin.NewsOutput(
            items=[
                istfin.Disclosure(
                    id=disclosure_id,
                    title="Company disclosure",
                    type="ODA",
                    published_at="2026-12-02",
                    symbols=["XIST:TEST"],
                    is_update=False,
                    is_correction=False,
                )
            ],
            next_cursor=next_cursor,
            coverage=istfin.Coverage(narrowed=False),
        )

    async def test_istfin_retries_the_rate_limited_kap_page_with_its_cursor(self) -> None:
        rate_limit = ToolError("Retry after 2 seconds.", code="istfin_rate_limit")
        count, fetch, sleep, record, ingest = await self._run_refresh(
            "kap_disclosures", [self._kap_page(101, 10), rate_limit, self._kap_page(102, None)]
        )

        self.assertEqual(count, 1)
        self.assertEqual([call.args[0].cursor for call in fetch.await_args_list], [None, 10, 10])
        self.assertEqual(sleep.await_count, 2)
        self.assertAlmostEqual(sleep.await_args_list[0].args[0], 1.1, delta=0.1)
        self.assertAlmostEqual(sleep.await_args_list[1].args[0], 2.0, delta=0.1)
        record.assert_not_awaited()
        ingest.assert_awaited_once()
        batch = ingest.await_args.args[1]
        self.assertEqual({r.external_id for r in batch.source_revisions}, {"101", "102"})
        self.assertIsNone(batch.coverage.error_code)

    async def test_istfin_keeps_partial_kap_pages_when_a_rate_limit_cannot_be_retried(self) -> None:
        rate_limit = ToolError("Retry after 9 seconds.", code="istfin_rate_limit")
        count, fetch, sleep, record, ingest = await self._run_refresh(
            "kap_disclosures", [self._kap_page(101, 10), rate_limit]
        )

        self.assertEqual(count, 0)
        self.assertEqual([call.args[0].cursor for call in fetch.await_args_list], [None, 10])
        sleep.assert_awaited_once()  # Pacing between pages, without a rate-limit retry.
        record.assert_not_awaited()
        ingest.assert_awaited_once()
        batch = ingest.await_args.args[1]
        self.assertEqual([r.external_id for r in batch.source_revisions], ["101"])
        self.assertEqual(batch.coverage.cursor_state["next_cursor"], 10)
        self.assertEqual(batch.coverage.error_code, "istfin_rate_limit")

    async def test_istfin_persists_final_ratios_failure_once(self) -> None:
        for code, message, attempts in (
            ("istfin_rate_limit", "Retry after 9 seconds.", 1),
            ("istfin_quota", "Retry after 2 seconds.", 1),
            ("istfin_rate_limit", "Rate limited.", 2),
        ):
            with self.subTest(code=code, message=message):
                count, fetch, sleep, record, ingest = await self._run_refresh(
                    "daily_ratios", [ToolError(message, code=code) for _ in range(attempts)]
                )

                self.assertEqual(count, 0)
                self.assertEqual(fetch.await_count, attempts)
                self.assertEqual(sleep.await_count, attempts - 1)
                if attempts > 1:
                    self.assertAlmostEqual(sleep.await_args.args[0], 1.1, delta=0.1)
                record.assert_awaited_once()
                self.assertEqual(record.await_args.kwargs["error_code"], code)
                ingest.assert_not_awaited()

    def test_hosted_config_accepts_retired_wiki_keys(self) -> None:
        cfg = HostedConfig.from_env(
            {
                "QUA_SAAS_WIKI_BRIEFS_QUEUE": "old",
                "QUA_SAAS_WIKI_NEWS_TIER2_ENABLED": "true",
            }
        )
        self.assertNotIn("wiki_briefs_queue", cfg.model_dump())
        self.assertNotIn("wiki_news_tier2_enabled", cfg.model_dump())

    async def test_refresh_lock_bounds_concurrent_connections(self) -> None:
        pool_sem = asyncio.Semaphore(4)
        active_locks = 0
        max_active_locks = 0

        class _Tx:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class _Conn:
            def begin(self):
                return _Tx()

            async def scalar(self, *_args, **_kwargs):
                return True

            async def execute(self, *_args, **_kwargs):
                return None

            async def invalidate(self):
                return None

        class _BoundedPoolEngine:
            @asynccontextmanager
            async def connect(self):
                await asyncio.wait_for(pool_sem.acquire(), timeout=1.0)
                try:
                    yield _Conn()
                finally:
                    pool_sem.release()

        db = _BoundedPoolEngine()
        refresher = service.SourceRefresher(db, max_concurrent_locks=2)
        deadline = asyncio.get_running_loop().time() + 5.0

        async def hold_and_query(symbol: str) -> None:
            nonlocal active_locks, max_active_locks
            async with refresher.refresh_lock(symbol, deadline) as conn:
                self.assertIsNotNone(conn)
                active_locks += 1
                max_active_locks = max(max_active_locks, active_locks)
                try:
                    await asyncio.sleep(0.02)
                    async with db.connect():
                        await asyncio.sleep(0.01)
                finally:
                    active_locks -= 1

        await asyncio.gather(*(hold_and_query(f"XIST:SYM{i}") for i in range(5)))
        self.assertLessEqual(max_active_locks, 2)


class PromptTests(unittest.TestCase):
    def test_dossier_prompt_appears_only_when_the_tool_is_registered(self) -> None:
        without = build_system_prompt(catalog_tool_registry())
        with_wiki = build_system_prompt(catalog_tool_registry(use_wiki=True))
        self.assertNotIn("BIST company dossier", without)
        self.assertIn("data_market_bist_dossier", with_wiki)
