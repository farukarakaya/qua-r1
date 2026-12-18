# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from trading_r1.assembly import build_run_registry, builtin_skill_registry, catalog_tool_registry
from trading_r1.cli import saas
from trading_r1.providers import ModelProfile
from trading_r1.providers.base import AssistantTurn
from trading_r1.runtime.dispatch import dispatch
from trading_r1.runtime.prompts import build_system_prompt
from trading_r1.runtime.skill_registry import SkillSessionState
from trading_r1.runtime.sources import source_scope
from trading_r1.runtime.taxonomy import classify_issues
from trading_r1.runtime.tool_registry import ToolSessionState
from trading_r1.saas.config import HostedConfig
from trading_r1.saas.wiki import crawler, deep_dives, jobs
from trading_r1.tools.data.wiki_port import wiki_scope
from trading_r1.tools.web.cache import FetchCache

NOW = datetime(2026, 12, 11, 10, 0, tzinfo=UTC)


class _FakeConn:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _FakeEngine:
    def connect(self):
        return _FakeConn()

    def begin(self):
        return _FakeConn()


class _StubWikiPort:
    def __init__(self, payload: dict):
        self.payload = payload

    async def read_cached_fetch(self, tool_name, args):
        return None

    async def record_tool_fetch(self, tool_name, args, result_payload, *, as_of=None):
        return None

    async def read_bist_dossier(self, symbol, *, force_refresh=False):
        return {}

    async def read_bist_deep_dive(self, symbol):
        return self.payload

    async def search_news_radar(self, *, query=None, symbol=None, days=14, limit=12):
        return {}


class WikiDeepDiveTests(unittest.IsolatedAsyncioTestCase):
    def test_decide_deep_dive_mode_rules(self) -> None:
        self.assertEqual(deep_dives.decide_deep_dive_mode(None, [], now=NOW), "full")

        recent = {
            "built_at": (NOW - timedelta(days=5)).isoformat(),
            "last_full_built_at": (NOW - timedelta(days=30)).isoformat(),
            "as_of_commit_seq": 10,
        }
        self.assertIsNone(deep_dives.decide_deep_dive_mode(recent, [], now=NOW))
        self.assertIsNone(
            deep_dives.decide_deep_dive_mode(
                recent,
                [{"event_kind": "news", "title": "Daily market wrap", "summary": "Routine wire"}],
                now=NOW,
            )
        )
        self.assertIsNone(
            deep_dives.decide_deep_dive_mode(
                recent,
                [
                    {
                        "event_kind": "corporate_action",
                        "title": "SPK İşlem Yasağı Nedeniyle Pay Duyurusu",
                        "summary": "Investor-level MKK share restriction notice",
                    },
                    {
                        "event_kind": "corporate_action",
                        "title": "Borsada İşlem Gören Tipe Dönüşüm Duyurusu",
                        "summary": "Routine share conversion",
                    },
                ],
                now=NOW,
            )
        )
        self.assertEqual(
            deep_dives.decide_deep_dive_mode(
                recent,
                [
                    {
                        "event_kind": "earnings",
                        "title": "30.09.2026 9M Finansal Rapor",
                        "summary": "Q3 quarterly report",
                    }
                ],
                now=NOW,
            ),
            "delta",
        )
        self.assertEqual(
            deep_dives.decide_deep_dive_mode(
                recent,
                [
                    {
                        "event_kind": "filing",
                        "title": "31.12.2026 Yıllık Finansal Rapor",
                        "summary": "Audited annual report",
                    }
                ],
                now=NOW,
            ),
            "full",
        )
        stale_full = {
            **recent,
            "last_full_built_at": (NOW - timedelta(days=370)).isoformat(),
        }
        self.assertEqual(deep_dives.decide_deep_dive_mode(stale_full, [], now=NOW), "full")

    async def test_normalize_cached_period_without_guessing_ambiguous_fiscal_years(self):
        conn = MagicMock()
        rows = MagicMock()
        conn.execute = AsyncMock(return_value=rows)
        for stored, expected in (
            ("2026Q3 (9M2026)", "2026Q3"),
            ("9M2026 consolidated, FY2025 comparative", "2026Q3"),
            ("Q2 2025", "2025Q2"),
            ("FY2025", "2025FY"),
            ("FY2026/27", "FY2026/27"),
            (None, None),
        ):
            rows.mappings.return_value.first.return_value = {"as_of_period": stored}
            row = await deep_dives.query.read_active_deep_dive(conn, uuid4())
            self.assertEqual(row["as_of_period"], expected)

    def test_markdown_preserves_narrative_and_rejects_cut_off_reports(self):
        report = """## as_of_period
**2026Q3** (consolidated interim period, previously FY2025)
## change_summary
Updated credit costs.
## business_and_moat
Management called demand "strong".
### Pricing
| Segment | Margin |
| --- | --- |
| Retail | 4% |
## multi_year_history
Growth [12] over three years.
## earnings_quality_and_payout
Credit costs declined.
## structural_bear_case
Deposit competition.
## watch_triggers
- 2027-01-31 | Margin rises | Margin falls

*Data gaps: no separate margin guidance.*
## end
## References
[12] Filing"""
        period, sections, _ = deep_dives.parse_deep_dive_payload(report, [], now=NOW)
        self.assertEqual(period, "2026Q3")
        self.assertIn('"strong".\n### Pricing', sections["business_and_moat"])
        self.assertIn("| Retail | 4% |", sections["business_and_moat"])
        self.assertEqual(sections["multi_year_history"], "Growth over three years.")
        self.assertIn("Data gaps:", sections["structural_bear_case"])
        self.assertEqual(
            sections["watch_triggers"],
            [{"expected_date": "2027-01-31", "confirm": "Margin rises", "break": "Margin falls"}],
        )
        self.assertEqual(sections["changelog"][0]["summary"], "Updated credit costs.")
        for invalid in (
            report.split("## end")[0],
            report.replace("## multi_year_history", "## business_and_moat"),
            report.replace(" | Margin falls", ""),
            report.replace("## end", "- 2027-02-28: Margin falls\n## end"),
            report.replace("## end", "2027-02-28 Margin falls\n## end"),
            report.replace(
                "- 2027-01-31 | Margin rises | Margin falls", "Only prose, no triggers."
            ),
        ):
            with self.assertRaises(ValueError):
                deep_dives.parse_deep_dive_payload(invalid, [], now=NOW)

        annotated = report.replace(
            "- 2027-01-31 | Margin rises | Margin falls",
            "### Delta grading\n"
            "- **Prior trigger:** Pending.\n"
            "Analytical checkpoints below.\n\n"
            "- 2027-01-31 | PENDING; awaiting FY | Margin rises | Margin falls",
        )
        _, ann_sections, _ = deep_dives.parse_deep_dive_payload(annotated, [], now=NOW)
        self.assertEqual(
            ann_sections["watch_triggers"],
            [
                {
                    "expected_date": "2027-01-31",
                    "confirm": "PENDING; awaiting FY: Margin rises",
                    "break": "Margin falls",
                }
            ],
        )
        self.assertIn("### Delta grading", ann_sections["structural_bear_case"])
        self.assertIn("Analytical checkpoints below.", ann_sections["structural_bear_case"])

    async def test_legacy_json_repaired_locally_without_rewriting_prose(self):
        sections = dict.fromkeys(deep_dives.SECTION_KEYS, "Literal ,} and ,] in prose.")
        raw = json.dumps(sections).replace("in prose.", "in\nprose.")[:-1] + ",}"
        draft = deep_dives.DeepDiveDraft(
            symbol="XIST:GWIND",
            entity_id=uuid4(),
            mode="full",
            as_of_commit_seq=1,
            now=NOW,
            previous=None,
            text=raw,
            citations=[],
            model="test",
            verified=True,
            notes="",
            diagnostics="",
        )
        builder = deep_dives.CompanyDeepDiveBuilder(_FakeEngine())
        with (
            patch.object(builder, "_repair") as repair,
            patch.object(
                deep_dives.query,
                "write_company_deep_dive",
                return_value={"version": 1, "as_of_commit_seq": 1},
            ) as write,
            self.assertLogs(deep_dives.__name__, level="INFO") as logs,
        ):
            result = await builder.finalize(draft)
        self.assertEqual(result.status, "built")
        repair.assert_not_awaited()
        saved = write.await_args.kwargs
        self.assertTrue(saved["verified"])
        self.assertEqual(saved["sections"]["business_and_moat"], "Literal ,} and ,] in\nprose.")
        self.assertIn("persisted for XIST:GWIND", logs.output[-1])

    def test_parse_deep_dive_payload_full_and_delta_merge(self) -> None:
        full_json = json.dumps(
            {
                "as_of_period": "2026Q3",
                "change_summary": "Initial build from 9M26 KAP filings.",
                "sections": {
                    "business_and_moat": "14 CNG plants and 30-year licenses.",
                    "multi_year_history": "Volumes grew 26% CAGR over 5 years.",
                    "earnings_quality_and_payout": "VUK payout 95.1% vs TMS-29 26.8%.",
                    "structural_bear_case": "Pipeline expansion tested via GAZBIR 2025.",
                    "watch_triggers": [
                        {
                            "expected_date": "2027-03-01",
                            "confirm": "Q4 EBIT recovers",
                            "break": "Dividend cut",
                        }
                    ],
                },
            }
        )
        period, sections, sources = deep_dives.parse_deep_dive_payload(
            f"```json\n{full_json}\n```",
            [
                {
                    "title": "GAZBIR 2025, p. 3",
                    "url": "https://gazbir.org.tr/report.pdf#page=3",
                }
            ],
            build_mode="full",
            now=NOW,
        )
        self.assertEqual(period, "2026Q3")
        self.assertEqual(len(sections["changelog"]), 1)
        self.assertEqual(sources[0]["url"], "https://gazbir.org.tr/report.pdf#page=3")

        # Delta update preserves unchanged prior sections and merges prior + new sources.
        delta_json = json.dumps(
            {
                "as_of_period": "2026FY",
                "change_summary": "Incorporated FY26 dividend proposal.",
                "sections": {
                    "earnings_quality_and_payout": "FY26 dividend proposed at TL 0.90.",
                },
            }
        )
        d_period, d_sections, d_sources = deep_dives.parse_deep_dive_payload(
            delta_json,
            [{"title": "KAP Dividend", "url": "https://www.kap.org.tr/tr/Bildirim/200"}],
            previous={"as_of_period": period, "sections": sections, "sources": sources},
            build_mode="delta",
            now=NOW + timedelta(days=90),
        )
        self.assertEqual(d_period, "2026FY")
        self.assertEqual(d_sections["business_and_moat"], "14 CNG plants and 30-year licenses.")
        self.assertEqual(
            d_sections["earnings_quality_and_payout"], "FY26 dividend proposed at TL 0.90."
        )
        self.assertEqual(len(d_sections["changelog"]), 2)
        self.assertEqual(
            {s["url"] for s in d_sources},
            {
                "https://gazbir.org.tr/report.pdf#page=3",
                "https://www.kap.org.tr/tr/Bildirim/200",
            },
        )

        with self.assertRaisesRegex(ValueError, "no section updates"):
            deep_dives.parse_deep_dive_payload(
                '{"sections": {}}', [], previous={"sections": sections}, build_mode="delta", now=NOW
            )

        with self.assertRaisesRegex(ValueError, "missing non-empty section"):
            deep_dives.parse_deep_dive_payload(
                json.dumps({"sections": {"business_and_moat": "only one"}}),
                [],
                build_mode="full",
                now=NOW,
            )

    def test_parse_deep_dive_strips_volatile_run_citation_markers(self) -> None:
        raw = json.dumps(
            {
                "as_of_period": "2026Q3",
                "change_summary": "Built dossier from KAP [12] and EPDK [30].",
                "sections": {
                    "business_and_moat": "57,326 CNG cylinders [25]. Year [2025] intact.",
                    "multi_year_history": (
                        "Revenue grew [12][10][9][7]: see [12](https://example.com)."
                    ),
                    "earnings_quality_and_payout": (
                        "VUK vs SPK wedge [11, 14] remains wide [15-17]."
                    ),
                    "structural_bear_case": "Pipeline penetration 853/922 districts [30][32].",
                    "watch_triggers": [
                        {
                            "expected_date": "2027-02-26",
                            "confirm": "FY26 volume grows [24].",
                            "break": "Q4 net loss repeats [7][9].",
                        }
                    ],
                },
            }
        )
        _, sections, _ = deep_dives.parse_deep_dive_payload(raw, [], build_mode="full", now=NOW)
        self.assertEqual(sections["business_and_moat"], "57,326 CNG cylinders. Year [2025] intact.")
        self.assertEqual(
            sections["multi_year_history"],
            "Revenue grew: see [12](https://example.com).",
        )
        self.assertEqual(
            sections["earnings_quality_and_payout"],
            "VUK vs SPK wedge remains wide.",
        )
        self.assertEqual(
            sections["structural_bear_case"],
            "Pipeline penetration 853/922 districts.",
        )
        self.assertEqual(sections["watch_triggers"][0]["confirm"], "FY26 volume grows.")
        self.assertEqual(sections["watch_triggers"][0]["break"], "Q4 net loss repeats.")
        self.assertEqual(sections["changelog"][0]["summary"], "Built dossier from KAP and EPDK.")
        prompt = deep_dives.build_deep_dive_prompt(
            "XIST:NTGAZ", mode="full", current=None, new_events=[]
        )
        self.assertIn("Do NOT write numeric [N] citation markers", prompt)

    async def test_tool_and_update_skill_taxonomy_and_citation_registration(self) -> None:
        skills = builtin_skill_registry()
        base = catalog_tool_registry(use_wiki=True)
        self.assertEqual(classify_issues(base, skills), [])
        self.assertIsNotNone(base.get("data_market_bist_deep_dive"))

        update_skill = skills.get("bist-deep-dive-update")
        self.assertIsNotNone(update_skill)
        self.assertEqual(update_skill.domain, "equity")

        prompt = build_system_prompt(base, skill_registry=skills)
        self.assertIn("data_market_bist_deep_dive", prompt)

        cache = FetchCache()
        port = _StubWikiPort(
            {
                "symbol": "XIST:NTGAZ",
                "entity": {
                    "canonical_key": "XIST:NTGAZ",
                    "name": "Naturelgaz",
                    "ticker": "NTGAZ",
                    "sector": "Energy",
                },
                "available": True,
                "version": 2,
                "build_mode": "delta",
                "as_of_period": "2026Q3",
                "as_of_commit_seq": 42,
                "built_at": NOW.isoformat(),
                "last_full_built_at": NOW.isoformat(),
                "verified": True,
                "model": "glm-5.3",
                "sections": {"business_and_moat": "14 CNG plants"},
                "sources": [
                    {
                        "title": "Q3 Activity Report, p. 9",
                        "url": "https://www.kap.org.tr/tr/api/file/download/abc#page=9",
                    }
                ],
                "new_events_since": [
                    {
                        "title": "Yeni Yatırım",
                        "summary": "New station license",
                        "event_at": NOW.isoformat(),
                        "event_kind": "filing",
                        "source_revision_ids": ["rev-1"],
                    }
                ],
                "source_revisions": [
                    {
                        "id": "rev-1",
                        "title": "KAP 999",
                        "url": "https://www.kap.org.tr/tr/Bildirim/999",
                        "revision_key": "1",
                    }
                ],
            }
        )
        tool_state = ToolSessionState()
        run = build_run_registry(base, skills, tool_state, SkillSessionState(), lambda *_: None)
        with wiki_scope(port), source_scope(cache):
            out = await dispatch(
                "data_market_bist_deep_dive",
                {"symbol": "XIST:NTGAZ"},
                registry=run,
                session_state=tool_state,
            )
        self.assertTrue(out.ok, out.text)
        self.assertTrue(out.payload["available"])
        self.assertEqual(out.payload["sources"][0]["citation"], 2)
        self.assertEqual(out.payload["new_events_since"][0]["citation"], 1)
        self.assertEqual(len(cache.citations), 2)
        self.assertIn("## Business and Moat\n14 CNG plants", out.text)
        self.assertNotIn("sections={", out.text)

    async def test_verification_reports_provider_codes_without_the_response_body(self):
        builder = deep_dives.CompanyDeepDiveBuilder(_FakeEngine())
        error = RuntimeError("sensitive response")
        error.status_code = 400
        error.code = "3051"
        provider = MagicMock()
        provider.generate = AsyncMock(side_effect=[error, AssistantTurn(content="")])
        with (
            patch.object(
                deep_dives, "get_profile", return_value=ModelProfile(name="test", model="test")
            ),
            patch.object(deep_dives, "provider_for", return_value=provider),
        ):
            self.assertEqual(
                await builder._review("XIST:OBAMS", "2026Q3", {}, "evidence"),
                "error_RuntimeError_http_400_code_3051",
            )
            self.assertEqual(
                await builder._review("XIST:OBAMS", "2026Q3", {}, "evidence"), "empty_reply"
            )

    async def test_verify_only_requires_evidence_and_updates_the_reviewed_version(self):
        runner = AsyncMock()
        builder = deep_dives.CompanyDeepDiveBuilder(_FakeEngine(), runner=runner)
        entity_id, dossier_id = uuid4(), uuid4()
        current = {
            "id": str(dossier_id),
            "verified": False,
            "version": 3,
            "as_of_commit_seq": 8,
            "sections": {"business_and_moat": "Revenue was 80 TRY."},
            "as_of_period": "2026Q3",
            "sources": [],
        }
        provider = MagicMock()
        provider.generate = AsyncMock(
            side_effect=[
                AssistantTurn(content="INSUFFICIENT_EVIDENCE"),
                AssistantTurn(content="VERIFIED", finish_reason="length"),
                AssistantTurn(content="VERIFIED"),
                AssistantTurn(content="VERIFIED"),
            ]
        )
        with (
            patch.object(
                deep_dives.query,
                "resolve_entity_key",
                return_value=("XIST:AKBNK", {"id": entity_id}),
            ),
            patch.object(deep_dives.query, "read_active_deep_dive", return_value=current),
            patch.object(deep_dives.query, "deep_dive_evidence", return_value=[]) as facts,
            patch.object(
                deep_dives.query, "mark_deep_dive_verified", side_effect=[False, True]
            ) as mark,
            patch.object(
                deep_dives, "get_profile", return_value=ModelProfile(name="test", model="test")
            ),
            patch.object(deep_dives, "provider_for", return_value=provider),
        ):
            self.assertEqual(await builder.verify_only("AKBNK"), "no_evidence")
            facts.assert_awaited_once()
            self.assertEqual(facts.await_args.args[1:], (entity_id, 8, []))
            provider.generate.assert_not_awaited()
            facts.return_value = [
                {"metric_key": "revenue", "value_numeric": "80", "currency": "TRY"}
            ]
            self.assertEqual(await builder.verify_only("AKBNK"), "insufficient_evidence")
            self.assertEqual(await builder.verify_only("AKBNK"), "finish_length")
            mark.assert_not_awaited()
            self.assertEqual(await builder.verify_only("AKBNK"), "superseded")
            self.assertEqual(await builder.verify_only("AKBNK"), "verified")
            self.assertEqual(mark.await_args.args[1], dossier_id)
            self.assertIsNone(provider.generate.await_args.kwargs["tools"])
            runner.assert_not_awaited()

    async def test_background_action_rechecks_verification_and_preserves_forced_mode(self):
        db = _FakeEngine()
        db.dispose = AsyncMock()
        cfg = HostedConfig()
        with (
            patch.object(jobs, "create_hosted_async_engine", return_value=db),
            patch.object(
                jobs.query, "resolve_entity_key", return_value=("XIST:KCAER", {"id": uuid4()})
            ),
            patch.object(jobs.query, "read_active_deep_dive", return_value={"verified": True}),
            patch.object(jobs.query, "latest_entity_commit_seq") as seq,
            patch.object(
                jobs.CompanyDeepDiveBuilder, "verify_only", return_value="mismatch"
            ) as verify,
        ):
            self.assertEqual(await jobs._run_deep_dive_step(cfg, "KCAER", "unverified"), "skipped")
            seq.assert_not_awaited()
            self.assertEqual(
                await jobs._run_deep_dive_step(cfg, "KCAER", "verify_only"), "mismatch"
            )
            verify.assert_awaited_once_with("KCAER")
            with patch.object(
                jobs.CompanyDeepDiveBuilder,
                "research",
                return_value=deep_dives.DeepDiveBuildResult(symbol="XIST:KCAER", status="skipped"),
            ) as research:
                await jobs._run_deep_dive_step(cfg, "KCAER", "full")
                research.assert_awaited_once_with("KCAER", force_mode="full")

    async def test_scheduled_build_skips_legacy_overlap_before_research(self):
        db = MagicMock()
        db.dispose = AsyncMock()
        conn = db.connect.return_value.__aenter__.return_value
        conn.scalar = AsyncMock(return_value="earlier-job")
        with (
            patch.object(jobs, "create_hosted_async_engine", return_value=db),
            patch.object(jobs, "DBOS", workflow_id="later-job"),
            patch.object(jobs.CompanyDeepDiveBuilder, "research") as research,
        ):
            self.assertEqual(await jobs._run_deep_dive_step(HostedConfig(), "AKBNK.IS"), "skipped")
            self.assertEqual(conn.scalar.await_args.args[1]["legacy"], "deep-dive:XIST:AKBNK:%")
            research.assert_not_awaited()

    async def test_invalid_verifier_rewrite_preserves_original_without_model_repair(self):
        original = json.dumps(
            {
                "as_of_period": "9M2026 (reported in TRY)",
                "sections": dict.fromkeys(deep_dives.SECTION_KEYS, "Original research."),
            }
        )
        runner = AsyncMock(
            return_value={
                "original_draft": original,
                "text": "I need to run final verification calculations.",
                "verification": "revised",
                "verified": True,
            }
        )
        builder = deep_dives.CompanyDeepDiveBuilder(_FakeEngine(), runner=runner, now=NOW)
        with (
            patch.object(
                deep_dives.query, "resolve_entity_key", return_value=("XIST:GESAN", {"id": uuid4()})
            ),
            patch.object(deep_dives.query, "read_active_deep_dive", return_value=None),
            patch.object(deep_dives.query, "latest_entity_commit_seq", return_value=1),
            patch.object(deep_dives.query, "read_build_events", return_value=[]),
            patch.object(
                deep_dives.query,
                "write_company_deep_dive",
                return_value={"version": 1, "as_of_commit_seq": 1},
            ) as write,
            patch.object(builder, "_repair") as repair,
            self.assertLogs(deep_dives.__name__, level="INFO") as logs,
        ):
            result = await builder.build("GESAN")
        self.assertEqual(result.status, "built")
        repair.assert_not_awaited()
        self.assertIn("invalid_rewrite", str(logs.output))
        saved = write.await_args.kwargs
        self.assertFalse(saved["verified"])
        self.assertEqual(saved["as_of_period"], "2026Q3")
        self.assertEqual(saved["sections"]["multi_year_history"], "Original research.")

    async def test_builder_runs_full_with_verify_and_skips_when_current(self) -> None:
        entity_id = uuid4()
        entity = {"id": entity_id, "canonical_key": "XIST:ENKAI", "name": "ENKA"}
        seen_verify: list[bool] = []
        seen_guidance: list[str] = []

        async def fake_runner(prompt, **kwargs):
            seen_verify.append(kwargs["config"].verify.enabled)
            seen_guidance.append(kwargs.get("verify_guidance", ""))
            self.assertEqual(kwargs["config"].generation.max_tokens, 32_768)
            return {
                "text": json.dumps(
                    {
                        "as_of_period": "2026Q3",
                        "change_summary": "Built ENKA dossier.",
                        "sections": {
                            "business_and_moat": "EPC + Moscow rental + IPP.",
                            "multi_year_history": "USD-functional IFRS.",
                            "earnings_quality_and_payout": "Law 7582 deferred tax.",
                            "structural_bear_case": "Russia asset exposure.",
                            "watch_triggers": [],
                        },
                    }
                ),
                "citations": [{"title": "ENKA 9M26", "url": "https://enka.com/9m26.pdf#page=17"}],
                "model": "glm-5.3",
                "verified": True,
            }

        stored_row = {
            "id": str(uuid4()),
            "entity_id": str(entity_id),
            "version": 1,
            "build_mode": "full",
            "as_of_period": "2026Q3",
            "as_of_commit_seq": 15,
            "sections": {},
            "sources": [],
            "model": "glm-5.3",
            "verified": True,
            "built_at": NOW.isoformat(),
            "last_full_built_at": NOW.isoformat(),
        }
        builder = deep_dives.CompanyDeepDiveBuilder(
            _FakeEngine(),
            model_profile="gpt",
            runner=fake_runner,
            now=NOW,
        )
        with (
            patch.object(
                deep_dives.query,
                "resolve_entity_key",
                new=AsyncMock(return_value=("XIST:ENKAI", entity)),
            ),
            patch.object(
                deep_dives.query, "read_active_deep_dive", new=AsyncMock(return_value=None)
            ),
            patch.object(
                deep_dives.query, "latest_entity_commit_seq", new=AsyncMock(side_effect=[15, 16])
            ),
            patch.object(deep_dives.query, "read_build_events", new=AsyncMock(return_value=[])),
            patch.object(
                deep_dives.query,
                "write_company_deep_dive",
                new=AsyncMock(return_value=stored_row),
            ) as write_mock,
        ):
            res = await builder.build("ENKAI.IS")

        self.assertEqual(res.status, "built")
        self.assertEqual(res.mode, "full")
        self.assertEqual(res.version, 1)
        self.assertEqual(seen_verify, [True])
        self.assertIn("compose_citations", seen_guidance[0])
        self.assertNotIn("incremental delta update", seen_guidance[0])
        write_mock.assert_awaited_once()
        self.assertEqual(write_mock.await_args.kwargs["as_of_commit_seq"], 15)

        # Delta builds scope verification to new updates so carried-over sections pass.
        delta_guidance = deep_dives.build_deep_dive_verify_guidance("delta", stored_row)
        self.assertIn("compose_citations", delta_guidance)
        self.assertIn("incremental delta update", delta_guidance)
        self.assertIn("INSUFFICIENT_EVIDENCE", delta_guidance)

        # Re-running with no new events skips without calling the runner.
        with (
            patch.object(
                deep_dives.query,
                "resolve_entity_key",
                new=AsyncMock(return_value=("XIST:ENKAI", entity)),
            ),
            patch.object(
                deep_dives.query, "read_active_deep_dive", new=AsyncMock(return_value=stored_row)
            ),
            patch.object(
                deep_dives.query, "latest_entity_commit_seq", new=AsyncMock(return_value=15)
            ),
            patch.object(deep_dives.query, "read_build_events", new=AsyncMock(return_value=[])),
        ):
            skipped = await builder.build("XIST:ENKAI")
        self.assertEqual(skipped.status, "skipped")
        self.assertEqual(len(seen_verify), 1)

    async def test_periodic_refresh_includes_enabled_deep_dives_once(self):
        db = MagicMock()
        db.dispose = AsyncMock()
        conn = db.connect.return_value.__aenter__.return_value
        rows = MagicMock()
        rows.mappings.return_value = []
        conn.execute = AsyncMock(return_value=rows)
        for enabled in (True, False):
            cfg = HostedConfig(
                wiki_deep_dive_enabled=enabled,
                wiki_deep_dive_symbols=("ENKAI", "MPARK"),
            )
            client = AsyncMock()
            with (
                patch.object(jobs, "create_hosted_async_engine", return_value=db),
                patch.object(
                    crawler, "_refresh_index_members", return_value=(["XIST:ENKAI"], None)
                ),
            ):
                summary = await jobs._run_periodic_fetch(cfg, client, NOW)
            self.assertEqual(summary.active_members, 1)
            batches = {c.args[2]: c.args[1] for c in client.enqueue_async.await_args_list}
            expected = ["XIST:ENKAI", "XIST:MPARK"] if enabled else ["XIST:ENKAI"]
            self.assertNotIn("kap_disclosures", batches)
            self.assertNotIn("daily_ratios", batches)
            self.assertEqual(batches["financial_statements"], expected)

    def test_delta_batches_preserve_material_events_and_commit_boundaries(self):
        events = [{"event_kind": "filing", "commit_seq": i} for i in range(1, 26)]
        events.append({"event_kind": "earnings", "commit_seq": 25})
        events.extend({"event_kind": "news", "commit_seq": i} for i in range(26, 60))
        events.append({"event_kind": "filing", "commit_seq": 60})
        batch, seq = deep_dives._delta_batch(events, 60)
        self.assertEqual(batch, events[:26])
        self.assertEqual(seq, 25)
        remaining = [event for event in events if event["commit_seq"] > seq]
        self.assertEqual(deep_dives._delta_batch(remaining, 60), ([events[-1]], 60))

    def test_symbols_normalize_aliases_and_reject_invalid_entries(self):
        cfg = HostedConfig(wiki_deep_dive_symbols=(" mpark.is ", "ENKAI", "XIST:MPARK"))
        self.assertEqual(cfg.wiki_deep_dive_symbols, ("MPARK", "ENKAI"))
        with self.assertRaisesRegex(ValueError, "wiki_deep_dive_symbols"):
            HostedConfig.from_env({"QUA_SAAS_WIKI_DEEP_DIVE_SYMBOLS": "ENKAI,BAD!,MPARK"})

    def test_hosted_config_defaults_and_env_override_for_deep_dives(self) -> None:
        cfg = HostedConfig.from_env(
            {
                "QUA_SAAS_WIKI_DEEP_DIVE_ENABLED": "true",
                "QUA_SAAS_WIKI_DEEP_DIVE_SYMBOLS": "ENKAI, NTGAZ, MPARK",
            }
        )
        self.assertTrue(cfg.wiki_deep_dive_enabled)
        self.assertEqual(cfg.wiki_deep_dive_symbols, ("ENKAI", "NTGAZ", "MPARK"))
        self.assertFalse(HostedConfig().wiki_deep_dive_enabled)


class DeepDiveCliTests(unittest.TestCase):
    def test_dbos_retries_only_finalization_when_repair_fails(self):
        def step(*, name, retries_allowed):
            def wrap(fn):
                def run(*args):
                    try:
                        return fn(*args)
                    except RuntimeError:
                        if not retries_allowed:
                            raise
                        return fn(*args)

                return run

            return wrap

        text = '{"sections":{"business_and_moat":"Deposits'
        runner = AsyncMock(
            return_value={
                "text": text,
                "evidence": [{"output": "Reported credit costs"}],
                "termination": "length",
                "usage": {"analyst": {"completion": 8192}},
                "verified": True,
                "citations": [{"title": "Filing", "url": "https://example.org/report.pdf"}],
            }
        )
        db = _FakeEngine()
        db.dispose = AsyncMock()
        builder = deep_dives.CompanyDeepDiveBuilder(db, runner=runner, now=NOW)
        profile = ModelProfile(name="analyst", model="test", output_limit=8192)
        provider = MagicMock()
        repaired = json.dumps({"sections": dict.fromkeys(deep_dives.SECTION_KEYS, "Deposits")})
        provider.generate = AsyncMock(
            side_effect=[
                AssistantTurn(content='{"sections":{}}'),
                AssistantTurn(content=repaired),
                AssistantTurn(content="VERIFIED"),
            ]
        )
        with (
            patch.object(jobs.DBOS, "step", step),
            patch.object(jobs.DBOS, "workflow", lambda **kw: lambda fn: fn),
            patch.object(jobs, "create_hosted_async_engine", return_value=db),
            patch.object(jobs, "CompanyDeepDiveBuilder", return_value=builder),
            patch.object(deep_dives, "get_profile", return_value=profile),
            patch.object(deep_dives, "provider_for", return_value=provider),
            patch.object(
                deep_dives.query, "resolve_entity_key", return_value=("XIST:AKBNK", {"id": uuid4()})
            ),
            patch.object(deep_dives.query, "read_active_deep_dive", return_value=None),
            patch.object(deep_dives.query, "latest_entity_commit_seq", return_value=42),
            patch.object(deep_dives.query, "read_build_events", return_value=[]),
            patch.object(
                deep_dives.query,
                "write_company_deep_dive",
                return_value={"version": 1, "as_of_commit_seq": 42},
            ) as write,
            self.assertLogs(deep_dives.__name__, level="INFO") as logs,
        ):
            workflow, _ = jobs.register_deep_dive_workflows(
                HostedConfig(database_url="postgresql://localhost/test")
            )
            self.assertEqual(workflow("AKBNK"), "built")

        runner.assert_awaited_once()
        self.assertEqual(runner.await_args.kwargs["config"].generation.max_tokens, 8192)
        self.assertEqual(provider.generate.await_count, 3)
        for call in provider.generate.await_args_list:
            self.assertIsNone(call.kwargs["tools"])
            self.assertEqual(call.kwargs["max_tokens"], 8192)
            self.assertIn("Reported credit costs", call.args[0][-1]["content"])
        for call in provider.generate.await_args_list[:2]:
            self.assertIn(text, call.args[0][-1]["content"])
        write.assert_awaited_once()
        saved = write.await_args.kwargs
        self.assertTrue(saved["verified"])
        self.assertIn("Dossier:", provider.generate.await_args.args[0][-1]["content"])
        self.assertEqual(saved["as_of_commit_seq"], 42)
        self.assertEqual(saved["sources"][0]["title"], "Filing")
        self.assertIn(f"termination=length output_chars={len(text)}", logs.output[0])
        self.assertIn("8192", logs.output[0])
        self.assertIn("termination=length", logs.output[1])
        self.assertNotIn("Deposits", str(logs.output))
        self.assertIn("model repair validated for XIST:AKBNK", logs.output[-3])
        self.assertIn("outcome=verified", logs.output[-2])
        self.assertIn("persisted for XIST:AKBNK", logs.output[-1])

    def test_sweep_queues_due_builds_and_counts_only_new_jobs(self):
        cfg = HostedConfig(
            database_url="postgresql://localhost/test",
            wiki_deep_dive_enabled=True,
            wiki_deep_dive_symbols=("ENKAI", "MPARK", "THYAO"),
            wiki_deep_dive_queue="custom",
        )
        client = MagicMock()
        client.enqueue_async = AsyncMock(
            side_effect=[jobs.DBOSQueueDeduplicatedError("id", "custom", "key"), None]
        )
        db = _FakeEngine()
        db.dispose = AsyncMock()
        output = io.StringIO()
        with (
            patch.object(saas, "load_env_map", return_value={}),
            patch.object(HostedConfig, "from_env", return_value=cfg),
            patch.object(jobs, "DBOSClient", return_value=client),
            patch.object(jobs, "create_hosted_async_engine", return_value=db),
            patch.object(
                jobs.query,
                "resolve_entity_key",
                side_effect=[("ENKAI", None), ("MPARK", {"id": uuid4()}), ("THYAO", None)],
            ),
            patch.object(jobs.query, "read_active_deep_dive", return_value={"as_of_commit_seq": 3}),
            patch.object(jobs.query, "latest_entity_commit_seq", return_value=3),
            patch.object(jobs.query, "read_build_events", return_value=[]),
            redirect_stdout(output),
        ):
            self.assertEqual(saas.main(["deep-dive", "--sweep"]), 0)
        calls = client.enqueue_async.await_args_list
        self.assertEqual([c.args[1:] for c in calls], [("XIST:ENKAI", None), ("XIST:THYAO", None)])
        self.assertEqual(calls[1].args[0]["queue_name"], "custom")
        self.assertEqual(calls[1].args[0]["deduplication_id"], "deep-dive:XIST:THYAO")
        self.assertIn("checked=3 queued=1", output.getvalue())
        client.destroy.assert_called_once()
        db.dispose.assert_awaited_once()

    def test_background_commands_select_symbols_and_share_deduplication_keys(self):
        cfg = HostedConfig(
            database_url="postgresql://localhost/test",
            wiki_deep_dive_enabled=True,
            wiki_deep_dive_symbols=("GESAN", "KCAER", "OBAMS"),
        )
        for args, action, expected in (
            (["--sweep", "--full"], "full", ["GESAN", "KCAER", "OBAMS"]),
            (["--sweep", "--unverified"], "unverified", ["KCAER"]),
            (["--sweep", "--verify-only"], "verify_only", ["KCAER"]),
            (
                ["--enqueue", "--full", "KCAER.IS", "XIST:KCAER", "TCELL"],
                "full",
                ["KCAER", "TCELL"],
            ),
        ):
            client = MagicMock(enqueue_async=AsyncMock())
            db = _FakeEngine()
            db.dispose = AsyncMock()
            with (
                self.subTest(args=args),
                patch.object(saas, "load_env_map", return_value={}),
                patch.object(HostedConfig, "from_env", return_value=cfg),
                patch.object(jobs, "DBOSClient", return_value=client),
                patch.object(jobs, "create_hosted_async_engine", return_value=db),
                patch.object(
                    jobs.query,
                    "resolve_entity_key",
                    side_effect=[
                        ("GESAN", {"id": uuid4()}),
                        ("KCAER", {"id": uuid4()}),
                        ("OBAMS", None),
                    ],
                ),
                patch.object(
                    jobs.query,
                    "read_active_deep_dive",
                    side_effect=[{"verified": True}, {"verified": False}],
                ),
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(saas.main(["deep-dive", *args]), 0)
                calls = client.enqueue_async.await_args_list
                self.assertEqual([call.args[1] for call in calls], ["XIST:" + s for s in expected])
                for call in calls:
                    options, key = call.args
                    self.assertEqual(call.kwargs["action"], action)
                    self.assertEqual(options["queue_name"], cfg.wiki_deep_dive_queue)
                    self.assertEqual(options["deduplication_id"], f"deep-dive:{key}")

    def test_sweep_and_manual_build_arguments_are_exclusive(self):
        for args in (
            [],
            ["--sweep", "ENKAI"],
            ["--sweep", "--profile", "gpt"],
            ["--enqueue"],
            ["--enqueue", "--sweep"],
            ["--enqueue", "--profile", "gpt", "GESAN"],
            ["--unverified", "KCAER"],
            ["--sweep", "--delta"],
            ["--verify-only", "--full", "AKBNK"],
        ):
            with (
                self.subTest(args=args),
                redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit) as error,
            ):
                saas.main(["deep-dive", *args])
            self.assertEqual(error.exception.code, 2)
