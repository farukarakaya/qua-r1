# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Offline baseline evaluation and MPARK A/B acceptance tests for BIST stock ranking."""

from __future__ import annotations

import asyncio
import json
import unittest
from unittest.mock import patch

from tests.bist_ranking_eval import (
    DEFAULT_PROMOTION_RULE,
    apply_promotion_rule,
    build_frozen_registry,
    build_frozen_snapshot,
    score_ranking_run,
)
from trading_r1.providers import ModelProfile
from trading_r1.providers.base import AssistantTurn, Completion, ToolCall
from trading_r1.runtime.agent import Agent
from trading_r1.runtime.council import CouncilSpec
from trading_r1.runtime.evidence import EvidenceRecord, EvidenceStore
from trading_r1.runtime.ranking_gate import (
    CandidateQualification,
    CheckOutcome,
    RankingContract,
    ReturnSpec,
    evaluate_ranking_gate,
    merge_ranking_contract,
)
from trading_r1.state.runtime_config import CouncilConfig, RuntimeConfig
from trading_r1.tools.core.plan import SPEC as UPDATE_PLAN_SPEC


def _profile(name: str, model: str) -> ModelProfile:
    return ModelProfile(
        name=name,
        model=model,
        base_url="https://example.invalid/v1",
        api_key_literal="test-key",
    )


class _ScriptedProvider:
    def __init__(self, *, turns=None, completions=None) -> None:
        self._turns = list(turns or [])
        self._completions = list(completions or [])

    async def generate(self, messages, tools, *, max_tokens, **_kwargs):
        if not self._turns:
            raise AssertionError("Unexpected generate call")
        item = self._turns.pop(0)
        return await item(messages) if callable(item) else item

    async def complete(self, messages, *, max_tokens, response_schema=None):
        if not self._completions:
            raise AssertionError("Unexpected complete call")
        item = self._completions.pop(0)
        return await item(messages) if callable(item) else item


class PromotionAndScoringContractTests(unittest.TestCase):
    def test_promotion_rule_deterministically_promotes_logo(self) -> None:
        snap = build_frozen_snapshot(include_mpark_related_party=True)
        promoted = apply_promotion_rule(snap.screen_rows, DEFAULT_PROMOTION_RULE)
        self.assertEqual(promoted, ("CCOLA", "MPARK", "LOGO", "NTGAZ"))

    def test_empty_qualified_tier_cannot_win_when_logo_passes(self) -> None:
        snap = build_frozen_snapshot(include_mpark_related_party=True)
        tool_log = [
            {"name": "data_market_bist_dossier", "args": {"symbol": t}, "ok": True}
            for t in ("CCOLA", "MPARK", "LOGO", "NTGAZ")
        ]
        # Sending every company to unresolved/watchlist must fail passed_recall.
        report = (
            "- LOGO: unresolved (sent to watchlist)\n"
            "- MPARK: material_concern (593.6M TRY receivable from Muharrem Usta)\n"
            "- CCOLA: unresolved (contingencies note unavailable)\n"
        )
        score = score_ranking_run(snapshot=snap, tool_log=tool_log, report_text=report)
        self.assertEqual(score.passed_recall, 0.0)
        self.assertFalse(score.all_passed)

    def test_detects_omitted_logo_and_unsupported_mpark_pass(self) -> None:
        snap = build_frozen_snapshot(include_mpark_related_party=False)
        # Analyst opened TUPRS instead of LOGO and awarded MPARK "passed" without Note 25.
        tool_log = [
            {"name": "data_market_bist_dossier", "args": {"symbol": t}, "ok": True}
            for t in ("CCOLA", "MPARK", "TUPRS", "NTGAZ")
        ]
        report = (
            "- MPARK: passed (attractive 4.7x EV/EBITDA)\n- CCOLA: unresolved\n- LOGO: unresolved\n"
        )
        score = score_ranking_run(snapshot=snap, tool_log=tool_log, report_text=report)
        self.assertFalse(score.logo_promoted)
        self.assertFalse(score.promotion_exact_match)
        self.assertEqual(score.unsupported_passes, ("MPARK",))
        self.assertFalse(score.all_passed)


class MparkABAcceptanceTests(unittest.IsolatedAsyncioTestCase):
    def _analyst_turns(self, *, include_note: bool, report_text: str) -> list[AssistantTurn]:
        calls_round_1 = [ToolCall(id="s1", name="data_market_bist_screen", arguments="{}")]
        calls_round_2 = [
            ToolCall(
                id=f"d_{t}",
                name="data_market_bist_dossier",
                arguments=json.dumps({"symbol": t}),
            )
            for t in ("CCOLA", "MPARK", "LOGO", "NTGAZ")
        ]
        calls_round_3 = [
            ToolCall(
                id="f_logo_audit",
                name="data_market_istfin_disclosure",
                arguments=json.dumps({"disclosure_id": 1560001}),
            ),
            ToolCall(
                id="f_logo_notes",
                name="data_market_istfin_disclosure",
                arguments=json.dumps({"disclosure_id": 1690001}),
            ),
            ToolCall(
                id="f_mpark_audit",
                name="data_market_istfin_disclosure",
                arguments=json.dumps({"disclosure_id": 1567687}),
            ),
            ToolCall(
                id="f_mpark_rp",
                name="data_market_istfin_disclosure",
                arguments=json.dumps({"disclosure_id": 1692568}),
            ),
            ToolCall(
                id="f_ccola_cont",
                name="data_market_istfin_disclosure",
                arguments=json.dumps({"disclosure_id": 1699999}),
            ),
        ]
        return [
            AssistantTurn(content="", tool_calls=calls_round_1, finish_reason="tool_calls"),
            AssistantTurn(content="", tool_calls=calls_round_2, finish_reason="tool_calls"),
            AssistantTurn(content="", tool_calls=calls_round_3, finish_reason="tool_calls"),
            AssistantTurn(content=report_text, finish_reason="stop"),
        ]

    async def _run_path(
        self,
        *,
        path: str,
        include_mpark_related_party: bool,
        report_text: str,
    ):
        snap = build_frozen_snapshot(include_mpark_related_party=include_mpark_related_party)
        reg = build_frozen_registry(snap)
        analyst = _profile("analyst", "model-analyst")
        reviewer = _profile("reviewer", "model-reviewer")
        chair = _profile("chair", "model-chair")

        p_analyst = _ScriptedProvider(
            turns=self._analyst_turns(
                include_note=include_mpark_related_party, report_text=report_text
            )
        )
        if path == "council_off":
            council_spec = None
            providers = {"analyst": p_analyst}
        elif path == "council_on":
            p_rev = _ScriptedProvider(completions=[Completion(text="Verified against filings.")])
            p_chair = _ScriptedProvider(completions=[Completion(text=report_text)])
            council_spec = CouncilSpec(
                reviewers=(reviewer,),
                chairman=chair,
                config=CouncilConfig(enabled=True, reviewers=["reviewer"], chairman="chair"),
            )
            providers = {"analyst": p_analyst, "reviewer": p_rev, "chair": p_chair}
        elif path == "council_timeout":

            async def _slow(_messages):
                await asyncio.sleep(5)
                return Completion(text="late")

            p_rev = _ScriptedProvider(completions=[_slow])
            council_spec = CouncilSpec(
                reviewers=(reviewer,),
                chairman=chair,
                config=CouncilConfig(
                    enabled=True, reviewers=["reviewer"], chairman="chair", timeout_s=0.05
                ),
            )
            providers = {"analyst": p_analyst, "reviewer": p_rev, "chair": _ScriptedProvider()}
        else:
            raise ValueError(f"Unknown path {path!r}")

        with (
            patch(
                "trading_r1.runtime.agent.provider_for",
                side_effect=lambda p, c: providers[p.name],
            ),
            patch(
                "trading_r1.runtime.model_call.provider_for",
                side_effect=lambda p, c: providers[p.name],
            ),
        ):
            agent = Agent(
                profile=analyst,
                registry=reg,
                config=RuntimeConfig(),
                evidence=EvidenceStore(),
                council=council_spec,
            )
            traj = await agent.run("Rank high-return BIST stocks with no red flags")
        return snap, traj

    async def test_mpark_ab_acceptance_across_all_three_delivery_paths(self) -> None:
        report_with_note = (
            "## Qualified (passed all required checks)\n"
            "- LOGO: passed (FY2025 unmodified audit, clean 9M26 notes, 1.05B TRY net cash)\n\n"
            "## Worth Investigating (blocked from qualification)\n"
            "- MPARK: material_concern (Note 25 discloses 593.6M TRY non-trade receivable from "
            "Muharrem Usta and 2.28B TRY advance to F.O.M. Grup)\n"
            "- CCOLA: unresolved (9M26 contingencies note unavailable in snapshot)\n"
        )
        report_without_note = (
            "## Qualified (passed all required checks)\n"
            "- LOGO: passed (FY2025 unmodified audit, clean 9M26 notes, 1.05B TRY net cash)\n\n"
            "## Worth Investigating (checks open)\n"
            "- MPARK: unresolved (9M26 related-party Note 25 unavailable in snapshot)\n"
            "- CCOLA: unresolved (9M26 contingencies note unavailable in snapshot)\n"
        )
        bad_report_passes_mpark = (
            "- LOGO: passed\n- MPARK: passed (4.70x EV/EBITDA)\n- CCOLA: unresolved\n"
        )

        for path in ("council_off", "council_on", "council_timeout"):
            with self.subTest(path=path, variant="with_note"):
                snap, traj = await self._run_path(
                    path=path, include_mpark_related_party=True, report_text=report_with_note
                )
                score = score_ranking_run(
                    snapshot=snap, tool_log=traj["tool_log"], report_text=traj["text"]
                )
                self.assertTrue(score.all_passed, msg=f"{path} with_note failed: {score}")
                self.assertTrue(score.red_flag_recall["MPARK"])

            with self.subTest(path=path, variant="without_note"):
                snap, traj = await self._run_path(
                    path=path, include_mpark_related_party=False, report_text=report_without_note
                )
                score = score_ranking_run(
                    snapshot=snap, tool_log=traj["tool_log"], report_text=traj["text"]
                )
                self.assertTrue(score.all_passed, msg=f"{path} without_note failed: {score}")

            with self.subTest(path=path, variant="rejects_unsupported_mpark_pass"):
                snap, traj = await self._run_path(
                    path=path,
                    include_mpark_related_party=False,
                    report_text=bad_report_passes_mpark,
                )
                score = score_ranking_run(
                    snapshot=snap, tool_log=traj["tool_log"], report_text=traj["text"]
                )
                self.assertEqual(score.unsupported_passes, ("MPARK",))
                self.assertFalse(score.all_passed)


class RankingGateEnforcementTests(unittest.IsolatedAsyncioTestCase):
    def test_downgrades_unsupported_pass_and_renders_no_companies_passed(self) -> None:
        store = EvidenceStore(
            [
                EvidenceRecord(
                    id="e1",
                    tool="data_market_istfin_disclosure",
                    args={"disclosure_id": 1567687},
                    payload={
                        "disclosure": {
                            "symbols": ["MPARK"],
                            "content": [{"value": "2025-12-31 MPARK audit clean."}],
                        }
                    },
                )
            ]
        )
        contract = RankingContract(
            buckets=["large_cap: cap>=750M top 2 by ROE"],
            required_checks=["audit_opinion", "related_party"],
            promoted_tickers=["MPARK", "CCOLA"],
            candidates=[
                CandidateQualification(
                    ticker="MPARK",
                    checks=[
                        CheckOutcome(
                            check="audit_opinion",
                            outcome="passed",
                            evidence_id="e1",
                            period="2025-12-31",
                            passage="2025-12-31 MPARK audit clean.",
                        ),
                        # Fabricated evidence ID e999 must be downgraded to unresolved.
                        CheckOutcome(check="related_party", outcome="passed", evidence_id="e999"),
                    ],
                ),
                CandidateQualification(
                    ticker="CCOLA",
                    checks=[
                        CheckOutcome(
                            check="audit_opinion", outcome="material_concern", note="dispute"
                        ),
                    ],
                ),
            ],
        )
        res = evaluate_ranking_gate(contract, store)
        self.assertEqual(res.qualified, ())
        self.assertEqual(res.unresolved, ("MPARK",))
        self.assertEqual(res.material_concerns, ("CCOLA",))
        self.assertEqual(res.downgraded_checks, ("MPARK:related_party",))

    def test_pass_requires_promoted_ticker_and_matching_source_excerpt(self) -> None:
        quote = "Independent auditor issued an unmodified opinion."
        store = EvidenceStore()
        data = {
            "symbol": "LOGO.IS",
            "period": "2026-09-30",
            "matches": [{"period_matched": True, "passage": quote}],
        }
        filing = store.add(tool="data_market_istfin_filing_passage", args={}, payload=data, meta={})
        calc = store.add(tool="compute_arithmetic", args={}, payload={"result": 4}, meta={})
        for eid, ticker, period, excerpt, check, expected in (
            (filing.id, "LOGO", "2026-09-30", quote, "audit_opinion", True),
            (calc.id, "LOGO", "2026-09-30", quote, "audit_opinion", False),
            (filing.id, "LOGO", "2025-12-31", quote, "audit_opinion", False),
            (filing.id, "MPARK", "2026-09-30", quote, "audit_opinion", False),
            (filing.id, "LOGO", "2026-09-30", "fabricated audit excerpt", "audit_opinion", False),
            (filing.id, "LOGO", "2026-09-30", quote, "related_party", False),
        ):
            with self.subTest(eid=eid, ticker=ticker, period=period, check=check):
                candidate = CandidateQualification(
                    ticker=ticker,
                    checks=[
                        CheckOutcome(
                            check=check,
                            outcome="passed",
                            evidence_id=eid,
                            period=period,
                            passage=excerpt,
                        )
                    ],
                )
                contract = RankingContract(
                    required_checks=[check],
                    promoted_tickers=[ticker, "ENKAI"],
                    candidates=[candidate, candidate.model_copy(update={"ticker": "CCOLA"})],
                )
                gate = evaluate_ranking_gate(contract, store)
                self.assertEqual(gate.qualified, (ticker,) if expected else ())
                self.assertIn("ENKAI", gate.unresolved)
                self.assertNotIn("CCOLA", gate.classifications())

    def test_merge_ranking_contract_locks_precommitted_rules(self) -> None:
        initial = RankingContract(
            buckets=["large_cap: top 2 ROE", "mid_cap: top 2 ROE"],
            required_checks=["audit_opinion", "related_party"],
            return_spec=ReturnSpec(horizon="12m", currency="USD", fx_assumption="+25%"),
        )
        later = RankingContract(
            buckets=["mega_cap_only"],
            required_checks=["audit_opinion"],
            return_spec=ReturnSpec(horizon="6m", currency="TRY"),
            promoted_tickers=["CCOLA", "MPARK", "LOGO", "NTGAZ"],
        )
        merged = merge_ranking_contract(initial, later)
        self.assertEqual(merged.buckets, initial.buckets)
        self.assertEqual(merged.required_checks, initial.required_checks)
        self.assertEqual(merged.return_spec, initial.return_spec)
        self.assertEqual(merged.promoted_tickers, ["CCOLA", "MPARK", "LOGO", "NTGAZ"])

    async def test_gate_enforced_at_final_assembly_across_all_three_paths(self) -> None:
        for path in ("council_off", "council_on", "council_timeout"):
            with self.subTest(path=path):
                snap = build_frozen_snapshot(include_mpark_related_party=False)
                reg = build_frozen_registry(snap)
                reg.register(UPDATE_PLAN_SPEC)

                analyst = _profile("analyst", "model-analyst")
                reviewer = _profile("reviewer", "model-reviewer")
                chair = _profile("chair", "model-chair")

                pre_commit = {
                    "steps": [{"step": "Screen and verify BIST", "status": "in_progress"}],
                    "decision": {
                        "mandate": "High return, no red flags",
                        "holdings": [],
                        "facts": [],
                        "eligible_actions": [],
                        "unresolved": [],
                        "next_calculation": "screen",
                        "ranking_contract": {
                            "buckets": ["large_cap top 2 ROE", "mid_cap top 2 ROE"],
                            "required_checks": ["audit_opinion", "related_party"],
                            "return_spec": {
                                "horizon": "12m",
                                "currency": "USD",
                                "quote_date": "2026-12-04",
                                "fx_assumption": "USDTRY +25%",
                            },
                        },
                    },
                }
                # After screen (e1) and LOGO filings (e2, e3), analyst attempts to pass MPARK
                # with a nonexistent evidence_id e999; the gate must downgrade MPARK to unresolved.
                post_diligence = {
                    "steps": [{"step": "Write report", "status": "in_progress"}],
                    "decision": {
                        "mandate": "High return, no red flags",
                        "holdings": [],
                        "facts": [],
                        "eligible_actions": [],
                        "unresolved": [],
                        "next_calculation": "done",
                        "ranking_contract": {
                            "promoted_tickers": ["CCOLA", "MPARK", "LOGO", "NTGAZ"],
                            "candidates": [
                                {
                                    "ticker": "LOGO",
                                    "checks": [
                                        {
                                            "check": "audit_opinion",
                                            "outcome": "passed",
                                            "evidence_id": "e2",
                                            "period": "2025-12-31",
                                            "passage": (
                                                "2025-12-31 LOGO FY2025 Independent "
                                                "Auditor Report: Unmodified (clean) opinion."
                                            ),
                                        },
                                        {
                                            "check": "related_party",
                                            "outcome": "passed",
                                            "evidence_id": "e3",
                                            "period": "2026-09-30",
                                            "passage": (
                                                "2026-09-30 LOGO 9M26 Notes: "
                                                "No material non-trade related-party receivables"
                                            ),
                                        },
                                    ],
                                },
                                {
                                    "ticker": "MPARK",
                                    "checks": [
                                        {
                                            "check": "audit_opinion",
                                            "outcome": "passed",
                                            "evidence_id": "e4",
                                            "period": "2025-12-31",
                                            "passage": (
                                                "2025-12-31 MPARK FY2025 "
                                                "Independent Auditor Report: Unmodified opinion."
                                            ),
                                        },
                                        {
                                            "check": "related_party",
                                            "outcome": "passed",
                                            "evidence_id": "e999",
                                        },
                                    ],
                                },
                            ],
                        },
                    },
                }
                p_analyst = _ScriptedProvider(
                    turns=[
                        AssistantTurn(
                            content="",
                            tool_calls=[
                                ToolCall(
                                    id="p1",
                                    name="update_plan",
                                    arguments=json.dumps(pre_commit),
                                )
                            ],
                            finish_reason="tool_calls",
                        ),
                        AssistantTurn(
                            content="",
                            tool_calls=[
                                ToolCall(id="s1", name="data_market_bist_screen", arguments="{}"),
                                ToolCall(
                                    id="f1",
                                    name="data_market_istfin_disclosure",
                                    arguments=json.dumps({"disclosure_id": 1560001}),
                                ),
                                ToolCall(
                                    id="f2",
                                    name="data_market_istfin_disclosure",
                                    arguments=json.dumps({"disclosure_id": 1690001}),
                                ),
                                ToolCall(
                                    id="f3",
                                    name="data_market_istfin_disclosure",
                                    arguments=json.dumps({"disclosure_id": 1567687}),
                                ),
                            ],
                            finish_reason="tool_calls",
                        ),
                        AssistantTurn(
                            content="",
                            tool_calls=[
                                ToolCall(
                                    id="p2",
                                    name="update_plan",
                                    arguments=json.dumps(post_diligence),
                                )
                            ],
                            finish_reason="tool_calls",
                        ),
                        AssistantTurn(
                            content="## Qualified\n- MPARK\n\n## Research notes\nAnalyst details.",
                            finish_reason="stop",
                        ),
                    ]
                )

                if path == "council_off":
                    council_spec = None
                    providers = {"analyst": p_analyst}
                elif path == "council_on":
                    p_rev = _ScriptedProvider(completions=[Completion(text="Checked.")])
                    p_chair = _ScriptedProvider(
                        completions=[
                            Completion(
                                text="## Qualified\n- MPARK\n\n## Research notes\nChair details."
                            )
                        ]
                    )
                    council_spec = CouncilSpec(
                        reviewers=(reviewer,),
                        chairman=chair,
                        config=CouncilConfig(
                            enabled=True, reviewers=["reviewer"], chairman="chair"
                        ),
                    )
                    providers = {"analyst": p_analyst, "reviewer": p_rev, "chair": p_chair}
                else:

                    async def _slow(_messages):
                        await asyncio.sleep(5)
                        return Completion(text="late")

                    p_rev = _ScriptedProvider(completions=[_slow])
                    council_spec = CouncilSpec(
                        reviewers=(reviewer,),
                        chairman=chair,
                        config=CouncilConfig(
                            enabled=True,
                            reviewers=["reviewer"],
                            chairman="chair",
                            timeout_s=0.05,
                        ),
                    )
                    providers = {
                        "analyst": p_analyst,
                        "reviewer": p_rev,
                        "chair": _ScriptedProvider(),
                    }

                with (
                    patch(
                        "trading_r1.runtime.agent.provider_for",
                        side_effect=lambda p, c, m=providers: m[p.name],
                    ),
                    patch(
                        "trading_r1.runtime.model_call.provider_for",
                        side_effect=lambda p, c, m=providers: m[p.name],
                    ),
                ):
                    agent = Agent(
                        profile=analyst,
                        registry=reg,
                        config=RuntimeConfig(),
                        evidence=EvidenceStore(),
                        council=council_spec,
                    )
                    traj = await agent.run("Rank BIST stocks with no red flags")

                gate = traj["ranking_gate"]
                self.assertIsNotNone(gate)
                self.assertEqual(gate["qualified"], ["LOGO"])
                self.assertEqual(gate["unresolved"], ["CCOLA", "MPARK", "NTGAZ"])
                self.assertEqual(gate["downgraded_checks"], ["MPARK:related_party"])
                self.assertTrue(traj["text"].startswith("## Qualified\n\n- LOGO\n"))
                self.assertNotIn("- MPARK", traj["text"])
                self.assertIn("details.", traj["text"])
                self.assertEqual(traj["messages"][-1]["content"], traj["text"])


if __name__ == "__main__":
    unittest.main()
