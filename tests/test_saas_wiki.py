# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import unittest
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from trading_r1.contract.spec import ToolError
from trading_r1.providers import ModelProfile
from trading_r1.runtime.sources import cite_source, source_event_revision, source_scope
from trading_r1.runtime.tool_events import tool_event_scope
from trading_r1.saas.engine import EngineRunRequest, HostedResearchEngine
from trading_r1.saas.wiki import adapters, crawler, ingestion, models, scans
from trading_r1.saas.wiki.freshness import (
    is_coverage_fresh,
    is_coverage_usable,
    is_refresh_due,
    scan_coverage_freshness,
)
from trading_r1.saas.wiki.jobs import REFRESH_WORKFLOW_NAME, enqueue_refresh_batch
from trading_r1.saas.wiki.service import WikiService, should_refresh_family
from trading_r1.tools.data import bist
from trading_r1.tools.data.market import istfin, wiki
from trading_r1.tools.data.wiki_port import ScanDefinition, WikiPort, current_wiki_port, wiki_scope
from trading_r1.tools.web.cache import FetchCache


class WikiFreshnessTests(unittest.TestCase):
    def test_daily_coverage_expires_at_the_next_weekday_close(self) -> None:
        friday = datetime(2026, 11, 27, 15, 15, tzinfo=UTC)
        monday = friday + timedelta(days=3)
        for family in ("daily_prices", "daily_ratios"):
            with self.subTest(family=family):
                self.assertTrue(
                    is_coverage_fresh(
                        family, friday, now=monday - timedelta(seconds=1), covered_through=friday
                    ).fresh
                )
                self.assertFalse(
                    is_coverage_fresh(family, friday, now=monday, covered_through=friday).fresh
                )
                self.assertTrue(
                    is_coverage_fresh(family, monday, now=monday, covered_through=monday).fresh
                )
                behind = is_coverage_fresh(family, monday, now=monday, covered_through=friday)
                self.assertFalse(behind.fresh)
                self.assertEqual(behind.reason, "missing_latest_session")
                self.assertFalse(
                    is_coverage_fresh(
                        family, monday - timedelta(minutes=15), now=monday, intraday=True
                    ).fresh
                )

    def test_disclosure_window_switches_at_istanbul_market_hours(self) -> None:
        friday_open = datetime(2026, 11, 27, 7, tzinfo=UTC)
        for now, expected in (
            (friday_open - timedelta(seconds=1), True),
            (friday_open, False),
            (friday_open + timedelta(hours=8), True),
            (friday_open + timedelta(days=1), True),
        ):
            with self.subTest(now=now):
                self.assertEqual(
                    is_coverage_fresh(
                        "kap_disclosures", now - timedelta(minutes=20), now=now
                    ).fresh,
                    expected,
                )

    def test_recent_statements_are_stale_at_the_invalidation_boundary(self) -> None:
        checked = datetime(2026, 11, 27, tzinfo=UTC)
        now = checked + timedelta(seconds=10)
        invalidated = is_coverage_fresh(
            "financial_statements", checked, now=now, invalidated_at=checked
        )
        self.assertFalse(invalidated.fresh)
        self.assertEqual(invalidated.reason, "invalidated")
        self.assertEqual(invalidated.stale_age_s, 10)
        self.assertTrue(
            is_coverage_fresh(
                "financial_statements",
                checked,
                now=now,
                invalidated_at=checked - timedelta(seconds=1),
            ).fresh
        )

    def test_usability_and_refresh_due_separate_error_backoff(self) -> None:
        now = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
        cases = (
            (
                "five_day_old_error",
                {"status": "error", "last_checked_at": now - timedelta(days=5)},
                False,
                True,
                "error_retry_due",
            ),
            (
                "five_minute_old_error",
                {"status": "error", "last_checked_at": now - timedelta(minutes=5)},
                False,
                False,
                "error_backoff",
            ),
            (
                "five_day_old_ok",
                {"status": "ok", "last_checked_at": now - timedelta(days=5)},
                True,
                False,
                "fresh",
            ),
        )
        for name, row, usable_expected, due_expected, due_reason in cases:
            with self.subTest(case=name):
                self.assertEqual(
                    is_coverage_usable("financial_statements", row, now=now).fresh, usable_expected
                )
                due = is_refresh_due("financial_statements", row, now=now)
                self.assertEqual((due.due, due.reason), (due_expected, due_reason))


class WikiScanTests(unittest.IsolatedAsyncioTestCase):
    async def test_roster_keeps_start_dates_and_closes_removed_members(self) -> None:
        today = date(2026, 11, 28)
        original = today - timedelta(days=10)
        checked = datetime(2026, 11, 28, 9, tzinfo=UTC)
        prior = {"XIST:THYAO": original, "XIST:AKBNK": original}
        fetch = AsyncMock(return_value=[{"symbol": "THYAO"}, {"symbol": "SISE.IS"}])
        with patch.object(adapters, "utc_now", return_value=checked):
            batch = await adapters.fetch_bist_index_roster_batch(
                "XU100", existing_members=prior, fetch=fetch
            )
        fetch.assert_awaited_once_with("XIST:XU100")
        self.assertEqual(batch.entities[0].entity_kind, "index")
        self.assertEqual(batch.coverage.covered_through, checked)
        [source] = batch.source_revisions
        self.assertEqual(source.reuse_policy, "licensed_shared")
        self.assertEqual(
            {
                row.member_key: (row.effective_from, row.effective_to)
                for row in batch.universe_memberships
            },
            {
                "XIST:AKBNK": (original, today),
                "XIST:SISE": (today, None),
                "XIST:THYAO": (original, None),
            },
        )
        with self.assertRaises(ToolError):
            adapters.normalize_bist_index_roster("XU100", [])
        with self.assertRaises(ToolError):
            adapters.normalize_bist_index_roster(
                "XU100",
                fetch.return_value,
                as_of_date=original - timedelta(days=1),
                existing_members=prior,
            )

    async def test_scan_accounts_for_all_members_before_filters(self) -> None:
        now = datetime(2026, 11, 28, tzinfo=UTC)
        current_day, prior_day = date(2024, 2, 29), date(2023, 2, 28)
        keys = [f"XIST:T{num:02}" for num in range(100)]
        members = dict.fromkeys(keys, now.date())
        applicable = keys[:91]
        coverage = dict.fromkeys(applicable + keys[97:], {"status": "ok", "last_checked_at": now})
        coverage[keys[90]] = {"status": "partial", "last_checked_at": now, "error_message": "Gap."}
        self.assertTrue(
            scan_coverage_freshness("financial_statements", coverage[keys[90]], now).fresh
        )
        coverage[keys[91]] = {"status": "error", "last_checked_at": now - timedelta(days=8)}
        self.assertFalse(
            scan_coverage_freshness("financial_statements", coverage[keys[91]], now).fresh
        )

        def observation(key, day, number, **fields):
            return {
                "canonical_key": key,
                "period_end": day,
                "entity_id": uuid4(),
                "reporting_basis": "XI_29",
                "status": "available",
                "value_numeric": Decimal(number),
                "unit": "ratio",
                "currency": None,
                "source_revision_id": uuid4(),
                **fields,
            }

        current = {
            key: observation(key, current_day, "0.30" if i else "0.25")
            for i, key in enumerate(applicable)
        }
        current[keys[97]] = {
            **current[keys[0]],
            "status": "inapplicable",
            "inapplicable_reason": "Bank format.",
        }
        prior = [observation(key, prior_day, "0.20") for key in keys[:89]]
        conn = AsyncMock()
        conn.scalar.return_value = 42
        conn.execute.side_effect = (
            Mock(mappings=Mock(return_value=prior)),
            Mock(mappings=Mock(return_value=[{"id": prior[1]["source_revision_id"]}])),
        )
        with (
            patch.object(scans, "fetch_scan_coverage", return_value=coverage),
            patch.object(
                scans, "_latest_by_member", side_effect=[current, {keys[90]: current[keys[90]]}]
            ),
        ):
            result = await scans.read_scan(
                conn,
                ScanDefinition(min_change=Decimal(6), limit=1),
                members=members,
                membership_as_of=now.date(),
                provider="borsapy",
                now=now,
                queued=set(keys[91:97]),
                refresh_errors={},
                roster_error=None,
            )
        self.assertEqual(result["wiki_commit_seq"], 42)
        self.assertEqual(
            result["coverage_summary"],
            {
                "total_members": 100,
                "comparable": 89,
                "inapplicable": 1,
                "awaiting_filings": 3,
                "stale_refresh_queued": 6,
                "provider_error": 1,
            },
        )
        [match] = result["matches"]
        self.assertEqual(match["canonical_key"], keys[1])
        self.assertEqual(match["prior_period_end"], "2023-02-28")
        self.assertEqual(Decimal(match["change"]), 10)
        self.assertEqual(match["change_unit"], "pct_points")
        exclusions = {row["canonical_key"]: row for row in result["exclusions"]}
        self.assertEqual(exclusions[keys[90]]["last_known_period_end"], "2024-02-29")
        self.assertEqual(len(exclusions), 11)
        self.assertIn(
            (current[keys[1]]["entity_id"], prior_day, "XI_29"),
            next(
                value
                for value in conn.execute.await_args_list[0].args[0].compile().params.values()
                if isinstance(value, list) and value and isinstance(value[0], tuple)
            ),
        )

    async def test_refresh_split_at_five_and_durable_enqueue(self) -> None:
        enqueue = AsyncMock()
        wiki_service = WikiService(
            Mock(), workspace_id=uuid4(), user_id=uuid4(), enqueue_refresh=enqueue
        )
        keys = [f"XIST:T{num}" for num in range(6)]
        family = "financial_statements"
        with patch.object(
            wiki_service.sources, "refresh_subject", side_effect=[None] * 4 + ["Unavailable."]
        ) as refresh:
            queued, errors = await wiki_service._refresh_scan_members(keys[:5], family)
            self.assertEqual(queued, set())
            self.assertEqual(errors, {keys[4]: "Unavailable."})
            self.assertEqual(refresh.await_count, 5)
            enqueue.assert_not_awaited()
            queued, errors = await wiki_service._refresh_scan_members(keys, family)
            self.assertEqual(queued, set(keys))
            self.assertEqual(errors, {})
            self.assertEqual(refresh.await_count, 5)
        client = Mock(enqueue_async=AsyncMock())
        await enqueue_refresh_batch(client, "qua_wiki_refresh", **enqueue.await_args.kwargs)
        options, enqueued_keys, enqueued_family = client.enqueue_async.await_args.args
        self.assertEqual(enqueued_keys, keys)
        self.assertEqual(enqueued_family, family)
        self.assertEqual(options["workflow_name"], REFRESH_WORKFLOW_NAME)
        self.assertEqual(options["queue_name"], "qua_wiki_refresh")

    async def test_scan_tool_cites_revision_and_preserves_replay_overrides(self) -> None:
        port = AsyncMock(spec=WikiPort)
        revision = str(uuid4())
        port.run_scan.return_value = {
            "definition": ScanDefinition().model_dump(mode="json"),
            "membership_as_of": "2026-11-28",
            "wiki_commit_seq": 1,
            "comparable_count": 1,
            "coverage_summary": {
                "total_members": 1,
                "comparable": 1,
                "inapplicable": 0,
                "awaiting_filings": 0,
                "stale_refresh_queued": 0,
                "provider_error": 0,
            },
            "matches": [],
            "exclusions": [],
            "source_revisions": [
                {
                    "id": revision,
                    "url": "https://example.test/statement",
                    "title": "Statement",
                    "revision_key": "revision-1",
                }
            ],
        }
        scan_id = str(uuid4())
        with wiki_scope(port), patch.object(wiki, "cite_source", return_value=1) as cite:
            await wiki._scan(wiki.ScanRequest(scan_id=scan_id, limit=2))
        args, kwargs = port.run_scan.await_args
        self.assertEqual(args[0].model_dump(exclude_unset=True), {"limit": 2})
        self.assertEqual(kwargs["scan_id"], scan_id)
        self.assertEqual(
            cite.call_args.kwargs,
            {"revision_tag": "revision-1", "wiki_source_revision_id": revision},
        )

    def test_classify_scan_member_table(self) -> None:
        now = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
        target = date(2026, 6, 30)
        prior_day = date(2025, 6, 30)
        definition = ScanDefinition()
        ok_cov = {"status": "ok", "last_checked_at": now}
        avail = {
            "status": "available",
            "period_end": target,
            "value_numeric": Decimal("0.25"),
            "unit": "ratio",
            "currency": None,
        }
        prior = {**avail, "period_end": prior_day, "value_numeric": Decimal("0.18")}
        inapp = {"status": "inapplicable", "period_end": target, "inapplicable_reason": "Bank."}
        cases = (
            ("comparable", avail, prior, ok_cov, False, None, None, Decimal("7")),
            ("inapplicable", inapp, None, ok_cov, False, None, "inapplicable", None),
            (
                "awaiting_target_period",
                {**avail, "period_end": date(2026, 3, 31)},
                None,
                ok_cov,
                False,
                None,
                "awaiting_filings",
                None,
            ),
            (
                "queued_stale",
                avail,
                prior,
                {"status": "ok", "last_checked_at": now - timedelta(days=8)},
                True,
                None,
                "stale_refresh_queued",
                None,
            ),
            (
                "provider_error",
                avail,
                prior,
                {"status": "error", "last_checked_at": now, "error_message": "Timeout."},
                False,
                "Timeout.",
                "provider_error",
                None,
            ),
        )
        for name, cur, prev, cov, queued, err, expected_bucket, expected_change in cases:
            with self.subTest(case=name):
                result = scans.classify_scan_member(
                    definition,
                    current=cur,
                    prior=prev,
                    coverage_row=cov,
                    family="financial_statements",
                    now=now,
                    is_queued=queued,
                    refresh_error=err,
                    target_period_end=target,
                )
                self.assertEqual((result.bucket, result.change), (expected_bucket, expected_change))


class WikiCitationTests(unittest.IsolatedAsyncioTestCase):
    async def test_hosted_report_pins_each_revision_of_the_same_url(self) -> None:
        url = "https://example.test/filing"
        prior_revision, current_revision = str(uuid4()), str(uuid4())
        req = EngineRunRequest(
            workspace_id="workspace",
            session_id="session",
            run_id="run",
            question="Compare the filing revisions.",
            mode="auto",
            history=[],
            prior_evidence=[],
            next_evidence_num=1,
            prior_sources=[
                {
                    "source_index": 1,
                    "url": url,
                    "title": "Original filing",
                    "evidence_id": "e1",
                    "revision_tag": "original",
                    "wiki_source_revision_id": prior_revision,
                }
            ],
            decision_checkpoint=None,
            model_profile="gpt",
            reader_profile="gpt-reader",
            enable_istfin=False,
            allowed_tools=(),
            per_run_timeout_s=5,
            per_run_tool_limit=5,
            provider_credentials={},
        )
        source_events = []

        def on_event(kind, data):
            if kind == "source":
                source_events.append((data, source_event_revision()))

        async def run_agent(agent, question, *, on_event, **kwargs):
            with tool_event_scope(on_event, "wiki_brief", "call-1"):
                number = cite_source(
                    url,
                    "Corrected filing",
                    "Revision",
                    revision_tag="corrected",
                    wiki_source_revision_id=current_revision,
                )
            self.assertEqual(number, 2)
            text, _ = agent._finalize("Compare [1] and [2].")
            return {"text": text, "termination": "answer"}

        profile = ModelProfile(name="gpt", model="gpt-4o", context_window=128_000)
        reader = ModelProfile(name="gpt-reader", model="gpt-4o-mini", role="reader")
        with (
            patch("trading_r1.saas.engine.get_profile", side_effect=(profile, reader)),
            patch("trading_r1.research.Agent.run", autospec=True, side_effect=run_agent),
        ):
            outcome = await HostedResearchEngine(client=object()).execute(req, on_event)
        self.assertEqual(outcome.status, "completed")
        self.assertEqual(len(outcome.new_sources), 1)
        self.assertEqual(outcome.new_sources[0]["wiki_source_revision_id"], current_revision)
        self.assertEqual(
            [
                (c["index"], c["revision_tag"], c["wiki_source_revision_id"])
                for c in outcome.citations
            ],
            [(1, "original", prior_revision), (2, "corrected", current_revision)],
        )
        self.assertEqual(outcome.citations[0]["evidence_id"], "e1")
        [(event_data, pin)] = source_events
        self.assertEqual(pin, ("corrected", current_revision))
        self.assertNotIn("revision_tag", event_data)
        self.assertNotIn("wiki_source_revision_id", event_data)

    def test_legacy_bibliography_accepts_cites_with_optional_revision_metadata(self) -> None:
        class LegacyBibliography:
            def add_citation(self, url, title=None):
                self.source = (url, title)
                return 1

        bib = LegacyBibliography()
        number = cite_source("https://example.test", "Filing", "Headline", bib, revision_tag="v1")
        self.assertEqual(number, 1)
        self.assertEqual(bib.source, ("https://example.test", "Filing"))


class WikiAdapterTests(unittest.IsolatedAsyncioTestCase):
    def test_kap_silent_edit_keeps_the_event_and_changes_the_source_revision(self) -> None:
        row = {
            "id": 912345,
            "title": "Quarterly filing",
            "type": "FR",
            "symbols": ["THYAO", "PGSUS.IS"],
            "publishedAt": "2026-10-15T14:00:00+03:00",
            "summary": "Reported revenue is 10 million TRY.",
        }
        first = adapters.normalize_istfin_disclosures("THYAO", [row])
        reordered = adapters.normalize_istfin_disclosures(
            "THYAO.IS", [{**row, "symbols": list(reversed(row["symbols"])), "citation": 8}]
        )
        edited = adapters.normalize_istfin_disclosures("THYAO", [{**row, "summary": "Restated."}])
        self.assertEqual(first.source_revisions[0].key, reordered.source_revisions[0].key)
        self.assertNotEqual(first.source_revisions[0].key, edited.source_revisions[0].key)
        self.assertEqual(first.events[0].primary_filing_key, edited.events[0].primary_filing_key)
        self.assertEqual(
            {item.entity_key for item in first.events[0].entities}, {"XIST:THYAO", "XIST:PGSUS"}
        )

    def test_native_financial_rows_preserve_periods_and_financial_applicability(self) -> None:
        rows = [
            {"Item": "Hasılat", "2026Q2": 100},
            {"Item": "Esas Faaliyet Karı (Zararı)", "2026Q2": 18},
            {"Item": "Dönem Net Karı (Zararı)", "2026Q2": 12},
        ]
        industrial = adapters.normalize_bist_statements(
            "THYAO", financial_group=None, sector=None, income_rows=rows
        )
        bank = adapters.normalize_bist_statements(
            "AKBNK.IS", financial_group="UFRS", sector=None, income_rows=rows
        )
        by_key = {item.metric_key: item for item in industrial.observations}
        margin = by_key["operating_margin"]
        self.assertEqual((margin.value_numeric, margin.unit), (Decimal("0.18"), "ratio"))
        self.assertEqual((margin.period_end, margin.reporting_basis), (date(2026, 6, 30), "XI_29"))
        margin = next(item for item in bank.observations if item.metric_key == "operating_margin")
        self.assertEqual(margin.status, "inapplicable")
        self.assertIsNone(margin.value_numeric)
        self.assertEqual(
            margin.inapplicable_reason,
            "UFRS financial institution: industrial operating margin inapplicable",
        )

    def test_ratio_revisions_do_not_depend_on_the_requested_metric_subset(self) -> None:
        row = {"day": "2026-11-26", "values": {"pe": "13.0", "evSales": "2.15"}}
        complete = adapters.normalize_istfin_ratios("THYAO", [row])
        subset = adapters.normalize_istfin_ratios("THYAO.IS", [{**row, "values": {"pe": 13}}])
        self.assertEqual(complete.source_revisions[0].key, subset.source_revisions[0].key)
        self.assertEqual(complete.observations[1].metric_key, "ev_sales")

    async def test_resolve_bist_reporting_group(self) -> None:
        self.assertEqual(
            adapters.resolve_bist_reporting_group(
                "AKBNK",
                get_kap_details=lambda _s: {},
                get_info=lambda _s: {"sector": "Financial Services", "industry": "Banks"},
            ),
            ("UFRS", "Financial Services"),
        )
        self.assertEqual(
            adapters.resolve_bist_reporting_group(
                "AKBNK",
                get_kap_details=lambda _s: {},
                get_info=Mock(side_effect=RuntimeError("info unavailable")),
                get_financial_index_members=lambda: ["AKBNK", "GARAN"],
            ),
            ("UFRS", "Financials"),
        )
        self.assertEqual(
            adapters.resolve_bist_reporting_group(
                "MYSTERY",
                get_kap_details=lambda _s: {},
                get_info=lambda _s: {},
                get_financial_index_members=lambda: ["AKBNK"],
            ),
            (None, None),
        )

    def test_real_estate_is_not_classified_as_a_securities_business(self) -> None:
        for sector in ("GAYRİMENKUL FAALİYETLERİ", "Real Estate"):
            with self.subTest(sector=sector):
                self.assertEqual(
                    adapters.resolve_bist_reporting_group("RGYAS", sector=sector), ("XI_29", sector)
                )
        for sector in ("MENKUL KIYMETLER", "Bankacılık", "Insurance", "Financial Services"):
            with self.subTest(sector=sector):
                self.assertEqual(
                    adapters.resolve_bist_reporting_group("TEST", sector=sector)[0], "UFRS"
                )

    async def test_missing_metadata_uses_only_an_unambiguous_provider_reporting_group(self) -> None:
        async def invoke(_key, _dataset, load):
            return load(Mock())

        for groups, expected in [
            ({"XI_29"}, "XI_29"),
            ({"UFRS"}, "UFRS"),
            ({"XI_29", "UFRS"}, "wiki_ambiguous_reporting_group"),
            (set(), "wiki_statements_unavailable"),
        ]:
            with self.subTest(groups=groups):
                provider = Mock()
                provider._get_periods.return_value = [(2026, 9)] * 8
                provider._fetch_financial_table.side_effect = lambda groups=groups, **kw: (
                    [{"Item": "Hasılat", "2026Q3": 100}] if kw["financial_group"] in groups else []
                )
                with (
                    patch.object(
                        adapters, "resolve_bist_reporting_group", return_value=(None, None)
                    ),
                    patch.object(bist, "run", side_effect=invoke),
                    patch(
                        "borsapy._providers.isyatirim.get_isyatirim_provider", return_value=provider
                    ),
                    patch.object(adapters.bist_data, "_rows", side_effect=lambda rows: rows),
                ):
                    if len(groups) == 1:
                        income, balance, group, sector = await adapters._fetch_statements(
                            "XIST:TEST", None, None
                        )
                        self.assertEqual(group, expected)
                        self.assertTrue(income and balance)
                        self.assertIsNone(sector)
                    else:
                        with self.assertRaises(ToolError) as error:
                            await adapters._fetch_statements("XIST:TEST", None, None)
                        self.assertEqual(error.exception.code, expected)
                self.assertEqual(
                    {
                        call.kwargs["financial_group"]
                        for call in provider._fetch_financial_table.call_args_list
                    },
                    {"XI_29", "UFRS"},
                )

    async def test_q4_derivation_separates_standalone_quarter_from_annual(self) -> None:
        rows = [
            {"Item": "Hasılat", "2025Q3": 300, "2025Q4": 400},
            {"Item": "Esas Faaliyet Karı (Zararı)", "2025Q3": 30, "2025Q4": 60},
        ]
        batch = await adapters.fetch_bist_statements_batch(
            "THYAO",
            fetch=AsyncMock(return_value=(rows, [], "XI_29", "Transportation")),
        )
        by_key = {
            (obs.period_type, obs.period_end, obs.metric_key): obs for obs in batch.observations
        }
        q4_margin = by_key["quarter", date(2025, 12, 31), "operating_margin"]
        fy_margin = by_key["annual", date(2025, 12, 31), "operating_margin"]
        self.assertEqual(
            (q4_margin.value_numeric, q4_margin.period_start), (Decimal("0.3"), date(2025, 10, 1))
        )
        self.assertEqual(
            (fy_margin.value_numeric, fy_margin.period_start), (Decimal("0.15"), date(2025, 1, 1))
        )
        self.assertEqual(
            by_key["quarter", date(2025, 12, 31), "revenue"].value_numeric, Decimal("100")
        )

        fy_only = [
            {"Item": "Hasılat", "2025Q4": 400},
            {"Item": "Esas Faaliyet Karı (Zararı)", "2025Q4": 60},
        ]
        annual_only = await adapters.fetch_bist_statements_batch(
            "THYAO",
            fetch=AsyncMock(return_value=(fy_only, [], "XI_29", "Transportation")),
        )
        self.assertFalse(any(obs.period_type == "quarter" for obs in annual_only.observations))
        self.assertTrue(
            any(
                obs.period_type == "annual"
                and obs.metric_key == "operating_margin"
                and obs.value_numeric == Decimal("0.15")
                for obs in annual_only.observations
            )
        )

    def test_q4_ufrs_operating_margin_is_inapplicable(self) -> None:
        batch = adapters.normalize_bist_statements(
            "ISCTR",
            financial_group="UFRS",
            sector="Bankacılık",
            cadence="quarterly",
            income_rows=[
                {"Item": "Hasılat", "2025Q3": 300, "2025Q4": 400},
                {"Item": "Esas Faaliyet Karı (Zararı)", "2025Q3": 30, "2025Q4": 60},
            ],
        )
        margins = [
            obs
            for obs in batch.observations
            if obs.metric_key == "operating_margin" and obs.period_end == date(2025, 12, 31)
        ]
        self.assertTrue(margins)
        self.assertTrue(
            all(obs.status == "inapplicable" and obs.value_numeric is None for obs in margins)
        )

    async def test_ingestion_plan_events_uniform_columns_and_duplicate_ids(self) -> None:
        from sqlalchemy.dialects import postgresql

        now = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)
        src_id = uuid4()
        ent_id = uuid4()
        ev_existing_id = uuid4()
        src_key = ("investing_rss", "news_article", "ext-1")
        batch = ingestion.IngestBatch(
            actor_kind="crawler",
            summary="Test event merge",
            coverage=adapters.CoverageWindow(
                provider="investing_rss", data_family="news_feed", subject_key="feed:test"
            ),
            events=(
                ingestion.EventInput(
                    event_id=ev_existing_id,
                    event_kind="news",
                    title="Existing updated",
                    summary="Updated summary",
                    event_at=now,
                    entities=(ingestion.EventEntityInput(entity_key="XIST:THYAO"),),
                    sources=(ingestion.EventSourceInput(source_key=src_key),),
                ),
                ingestion.EventInput(
                    event_id=ev_existing_id,
                    event_kind="news",
                    title="Existing updated again",
                    summary="Repeated in same batch",
                    event_at=now,
                    entities=(ingestion.EventEntityInput(entity_key="XIST:THYAO"),),
                    sources=(ingestion.EventSourceInput(source_key=src_key),),
                ),
                ingestion.EventInput(
                    event_kind="news",
                    title="Brand new event",
                    summary="New branch row",
                    event_at=now,
                    entities=(ingestion.EventEntityInput(entity_key="XIST:THYAO"),),
                    sources=(ingestion.EventSourceInput(source_key=src_key),),
                ),
            ),
        )
        existing_row = {
            "id": ev_existing_id,
            "event_kind": "news",
            "title": "Old title",
            "summary": "Old summary",
            "event_at": now,
            "observed_at": now,
            "confidence": Decimal("1.00"),
            "grouping_tier": "deterministic",
            "primary_filing_key": None,
            "cluster_reviewed_seq": 5,
            "is_major": False,
        }

        class _FakeResult:
            def __init__(self, rows: list[dict[str, object]]) -> None:
                self._rows = rows

            def mappings(self) -> list[dict[str, object]]:
                return self._rows

        async def _fake_execute(stmt):
            sql = str(stmt)
            if "wiki.events" in sql:
                return _FakeResult([existing_row])
            return _FakeResult([])

        conn = AsyncMock()
        conn.execute.side_effect = _fake_execute
        changes = ingestion._Changes()
        changes.source_ids[src_key] = src_id
        await ingestion._plan_events(
            conn,
            batch,
            changes,
            {"XIST:THYAO": ent_id},
            {src_key: {"is_correction": False}},
            now,
        )
        planned = changes.rows[models.events]
        self.assertEqual(len(planned), 2)
        self.assertEqual({len(row) for row in planned}, {len(planned[0])})
        by_id = {row["id"]: row for row in planned}
        self.assertEqual(by_id[ev_existing_id]["cluster_reviewed_seq"], 5)
        self.assertIsNone(
            next(row for rid, row in by_id.items() if rid != ev_existing_id)["cluster_reviewed_seq"]
        )
        compiled = (
            postgresql.insert(models.events).values(planned).compile(dialect=postgresql.dialect())
        )
        self.assertIn("cluster_reviewed_seq", str(compiled))

    async def test_crawler_guards_budget_backoff_and_turkish_matching(self) -> None:
        with self.assertRaises(ToolError) as err:
            await crawler.fetch_rss_feed("http://127.0.0.1/feed.rss")
        self.assertEqual(err.exception.code, "wiki_feed_fetch_failed")

        now = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)
        art = crawler.NewsArticle(
            feed_url="https://feed.example/rss",
            title="THYAO expands",
            url="https://news.example/1",
            canonical_url="https://news.example/1",
            external_id="1",
            revision_key="rev1",
            content_sha256="abc",
            published_at=now,
        )
        result = crawler.FeedFetchResult(feed_url="https://feed.example/rss", articles=(art,))

        class _NoopCtx:
            async def __aenter__(self):
                return AsyncMock(scalar=AsyncMock(return_value=None))

            async def __aexit__(self, *args):
                return False

        worker_db = Mock(connect=Mock(return_value=_NoopCtx()))

        async def _budget_err(_url: str) -> str:
            raise ToolError("Budget exceeded", code="wiki_article_budget_exhausted")

        _, pending, accepted, fatal = await crawler._read_articles(
            worker_db, result, {}, _budget_err, AsyncMock()
        )
        self.assertIsNotNone(fatal)
        assert fatal is not None
        self.assertEqual(fatal.code, "wiki_article_budget_exhausted")
        self.assertEqual(accepted, [])
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["attempts"], 0)

        entity_id = uuid4()
        tickers, patterns = crawler._build_entity_matcher(
            [
                {
                    "id": entity_id,
                    "canonical_key": "XIST:ISCTR",
                    "ticker": None,
                    "name": "Türkiye İş Bankası",
                }
            ],
            [],
        )
        matched = crawler._match_entities("TÜRKİYE İŞ BANKASI açıkladı", tickers, patterns)
        self.assertEqual(matched, ("XIST:ISCTR",))

    def test_freshness_holiday_grace_for_daily_coverage(self) -> None:
        from trading_r1.saas.wiki.freshness import _latest_close

        now = datetime(2026, 11, 27, 15, 30, tzinfo=UTC)
        prev_close = _latest_close(now - timedelta(days=1))
        decision = is_coverage_usable(
            "daily_prices",
            {
                "last_checked_at": now - timedelta(hours=1),
                "covered_through": prev_close,
                "status": "partial",
                "error_code": "missing_latest_session",
            },
            now=now,
        )
        self.assertTrue(decision.fresh)
        self.assertEqual(decision.reason, "holiday_grace")

    async def test_kap_later_page_error_preserves_verified_page_and_cursor(self) -> None:
        disclosure = istfin.Disclosure(
            id=912345,
            type="FR",
            title="Quarterly filing",
            symbols=["THYAO"],
            published_at="2026-10-15T14:00:00+03:00",
            is_update=False,
            is_correction=False,
        )
        page = istfin.NewsOutput(
            items=[disclosure], next_cursor=42, coverage=istfin.Coverage(narrowed=False)
        )
        fetch = AsyncMock(
            side_effect=[page, ToolError("IstFin is unavailable.", code="istfin_error")]
        )
        with patch(
            "trading_r1.saas.wiki.adapters.utc_now",
            return_value=datetime(2026, 11, 27, 12, 0, tzinfo=UTC),
        ):
            batch = await adapters.fetch_istfin_kap_batch("THYAO", fetch=fetch)
        self.assertEqual(fetch.await_args.args[0].cursor, 42)
        self.assertEqual(len(batch.events), 1)
        self.assertEqual(batch.coverage.error_code, "istfin_error")
        self.assertEqual(
            batch.coverage.cursor_state,
            {"next_cursor": 42, "start": "2026-10-29", "end": "2026-11-27"},
        )
        self.assertIsNone(batch.coverage.covered_through)

    async def test_bist_prices_behind_latest_session_marks_partial_and_preserves_bars(self) -> None:
        friday = datetime(2026, 11, 27, 16, 0, tzinfo=UTC)
        thursday_bar = {"date": "2026-11-26", "close": 312.5}
        with patch("trading_r1.saas.wiki.adapters.utc_now", return_value=friday):
            batch = await adapters.fetch_bist_prices_batch(
                "THYAO", fetch=AsyncMock(return_value=([thursday_bar], False))
            )
        self.assertEqual(len(batch.observations), 1)
        self.assertEqual(batch.coverage.error_code, "missing_latest_session")
        self.assertEqual(
            batch.coverage.covered_through.astimezone(bist.istanbul()).date(), date(2026, 11, 26)
        )

    async def test_kap_partial_cursor_resumes_with_original_window_and_clears(self) -> None:
        def page_for(item_id: int, next_cursor: int | None) -> istfin.NewsOutput:
            item = istfin.Disclosure(
                id=item_id,
                type="ODA",
                title=f"Notice {item_id}",
                symbols=["THYAO"],
                published_at="2026-11-26T10:00:00+03:00",
                is_update=False,
                is_correction=False,
            )
            return istfin.NewsOutput(
                items=[item], next_cursor=next_cursor, coverage=istfin.Coverage(narrowed=False)
            )

        requests: list[istfin.NewsRequest] = []

        async def fake_fetch(req: istfin.NewsRequest) -> istfin.NewsOutput:
            requests.append(req)
            mapping = {
                None: page_for(101, 200),
                200: page_for(102, 300),
                300: page_for(103, 400),
                400: page_for(104, None),
            }
            return mapping[req.cursor]

        day_one = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)
        day_two = day_one + timedelta(days=1)
        with patch("trading_r1.saas.wiki.adapters.utc_now", return_value=day_one):
            partial = await adapters.fetch_istfin_kap_batch("THYAO", fetch=fake_fetch)
        self.assertEqual(partial.coverage.error_code, "wiki_partial")
        self.assertIsNone(partial.coverage.covered_through)
        self.assertEqual(
            partial.coverage.cursor_state,
            {"next_cursor": 400, "start": "2026-10-29", "end": "2026-11-27"},
        )

        with patch("trading_r1.saas.wiki.adapters.utc_now", return_value=day_two):
            resumed = await adapters.fetch_istfin_kap_batch(
                "THYAO", fetch=fake_fetch, cursor_state=partial.coverage.cursor_state
            )
        self.assertIsNone(resumed.coverage.error_code)
        self.assertEqual(resumed.coverage.cursor_state, {})
        self.assertEqual(
            resumed.coverage.covered_through,
            datetime(2026, 11, 27, 20, 59, 59, tzinfo=UTC),
        )
        self.assertEqual(requests[-1].cursor, 400)
        self.assertEqual(requests[-1].start, date(2026, 10, 29))
        self.assertEqual(requests[-1].end, date(2026, 11, 27))


class WikiRefreshDecisionTests(unittest.TestCase):
    def test_should_refresh_family_table(self) -> None:
        now = datetime(2026, 11, 27, 16, 0, tzinfo=UTC)
        started = now - timedelta(seconds=10)
        cases = (
            ("disabled", False, {}, False, False),
            ("unchecked", True, {}, False, True),
            (
                "fresh",
                True,
                {
                    "last_checked_at": now - timedelta(minutes=1),
                    "covered_through": now - timedelta(minutes=1),
                },
                False,
                False,
            ),
            (
                "stale_before_start",
                True,
                {"last_checked_at": started - timedelta(hours=2)},
                False,
                True,
            ),
            (
                "already_refreshed_in_run",
                True,
                {"last_checked_at": started + timedelta(seconds=2), "covered_through": None},
                False,
                False,
            ),
            (
                "invalidated_after_check_by_ca",
                True,
                {
                    "last_checked_at": started + timedelta(seconds=1),
                    "covered_through": now,
                    "invalidated_at": started + timedelta(seconds=2),
                },
                False,
                True,
            ),
            (
                "errored_during_current_run",
                True,
                {
                    "last_checked_at": started + timedelta(seconds=1),
                    "invalidated_at": started + timedelta(seconds=2),
                    "error_code": "wiki_provider_error",
                },
                False,
                False,
            ),
            (
                "forced_before_start",
                True,
                {"last_checked_at": started - timedelta(seconds=5), "covered_through": now},
                True,
                True,
            ),
        )
        for name, enabled, row, force, expected in cases:
            with self.subTest(case=name):
                self.assertEqual(
                    should_refresh_family(
                        "daily_prices",
                        row,
                        enabled=enabled,
                        now=now,
                        started_at=started,
                        force=force,
                    ),
                    expected,
                )


class WikiToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_wiki_brief_requires_scope_and_pins_cited_revisions(self) -> None:
        spec = wiki.WIKI_SPECS[0]
        request = wiki.BriefRequest(symbol="THYAO")
        with self.assertRaisesRegex(ToolError, "requires a hosted workspace"):
            await spec.handler(request)
        source_id = str(uuid4())
        url = "https://www.kap.org.tr/tr/Bildirim/912345"
        port = AsyncMock()
        port.read_brief.return_value = {
            "entity": {"canonical_key": "XIST:THYAO"},
            "key_metrics": [],
            "sections": {},
            "pending_refresh": {},
            "coverage": [],
            "events": [],
            "source_revisions": [
                {"id": source_id, "title": "Restatement", "url": url, "revision_key": "edited"}
            ],
        }
        cache = FetchCache()
        with wiki_scope(port), source_scope(cache):
            result = await spec.handler(request)
        self.assertIsNone(current_wiki_port())
        citation = cache.citations[0]
        self.assertEqual(
            (citation.revision_tag, citation.wiki_source_revision_id), ("edited", source_id)
        )
        self.assertEqual(result.payload["source_revisions"][0]["citation"], 1)
