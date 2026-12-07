# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Offline tests for the shared-evidence LLM council."""

from __future__ import annotations

import asyncio
import unittest
from unittest.mock import patch

from pydantic import BaseModel

from trading_r1.contract.spec import Output, Provenance, Result, ToolSpec
from trading_r1.providers import ModelProfile
from trading_r1.providers.base import AssistantTurn, Completion, ToolCall
from trading_r1.research import run_research
from trading_r1.runtime.agent import Agent
from trading_r1.runtime.council import (
    CouncilError,
    CouncilSpec,
    aggregate_verification_status,
    build_evidence_pack,
    extract_follow_up_checks,
    parse_follow_up_outcomes,
    run_council,
)
from trading_r1.runtime.evidence import EvidenceRecord, EvidenceStore
from trading_r1.runtime.tool_registry import ToolRegistry
from trading_r1.saas.config import HostedConfig
from trading_r1.saas.engine import EngineRunRequest, HostedResearchEngine, StubResearchEngine
from trading_r1.state.runtime_config import CouncilConfig, LimitsConfig, RuntimeConfig


def _profile(name: str, model: str) -> ModelProfile:
    return ModelProfile(
        name=name,
        model=model,
        base_url="https://example.invalid/v1",
        api_key_literal="test-key",
    )


class _DummyReq(BaseModel):
    pass


class _DummyOut(Output):
    value: str


class _FakeProvider:
    """Minimal scripted provider for offline council and Agent tests."""

    def __init__(self, *, turns=None, completions=None) -> None:
        self._turns = list(turns or [])
        self._completions = list(completions or [])
        self.complete_calls: list[list[dict]] = []

    async def generate(self, messages, tools, *, max_tokens, **_kwargs):
        if not self._turns:
            raise AssertionError("Unexpected generate call")
        item = self._turns.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    async def complete(self, messages, *, max_tokens, response_schema=None):
        self.complete_calls.append(messages)
        if not self._completions:
            raise AssertionError("Unexpected complete call")
        item = self._completions.pop(0)
        if callable(item):
            return await item(messages)
        if isinstance(item, BaseException):
            raise item
        return item


class CouncilEvidencePackTests(unittest.TestCase):
    def test_build_evidence_pack_truncates_and_reports_coverage(self) -> None:
        records = [
            EvidenceRecord(
                id="e1",
                tool="data_market_bist_dossier",
                args={"symbol": "CCOLA"},
                payload={},
                output="A" * 3_000,
                provenance={"source": "borsapy", "as_of": "2026-12-05"},
            ),
            EvidenceRecord(
                id="e2",
                tool="data_market_istfin_disclosure",
                args={"disclosure_id": 100},
                payload={},
                output="B" * 3_000,
                provenance={"source": "KAP"},
            ),
        ]
        citations = [{"index": 1, "title": "CCOLA Q3", "url": "https://example.com/1"}]
        pack = build_evidence_pack(
            "Rank BIST stocks",
            "Draft picks CCOLA [1].",
            records,
            citations,
            max_chars=4_000,
        )
        self.assertIn("Rank BIST stocks", pack)
        self.assertIn("Draft picks CCOLA [1].", pack)
        self.assertIn("[1] CCOLA Q3 - https://example.com/1", pack)
        self.assertIn("Evidence records included: 2/2 (2 truncated, 0 omitted", pack)
        self.assertIn("[... record truncated ...]", pack)
        self.assertLessEqual(len(pack), 4_000)

    def test_build_evidence_pack_budgets_large_source_index_and_prioritizes_cited_records(
        self,
    ) -> None:
        citations = [
            {
                "index": i,
                "title": f"Source headline number {i} for BIST analysis",
                "url": f"https://example.com/news/{i}",
                "record": "e2" if i == 77 else None,
            }
            for i in range(1, 101)
        ]
        records = [
            EvidenceRecord(
                id="e1",
                tool="data_market_bist_screen",
                args={},
                payload={},
                output="Uncited screen row " * 80,
            ),
            EvidenceRecord(
                id="e2",
                tool="data_market_istfin_disclosure",
                args={"disclosure_id": 77},
                payload={},
                output="CCOLA customs dispute 2.82B TL footnote excerpt.",
            ),
        ]
        pack = build_evidence_pack(
            "Rank clean BIST stocks",
            "Draft picks CCOLA [77].",
            records,
            citations,
            max_chars=4_000,
        )
        self.assertLessEqual(len(pack), 4_000)
        self.assertIn("[77] Source headline number 77", pack)
        self.assertIn("CCOLA customs dispute 2.82B TL footnote excerpt.", pack)
        self.assertNotIn("Evidence records included: 0/", pack)

    def test_extract_follow_up_checks_deduplicates_and_skips_none(self) -> None:
        reviews = [
            (
                "Reviewer A",
                "Critique.\n\n## Follow-Up Checks\n"
                "- Fetch CCOLA customs dispute footnote\n"
                "- Pull GARAN dossier\n\n## Summary\n- Not a check\n",
            ),
            (
                "Reviewer B",
                "Critique.\n\n### Follow-Up Checks\n"
                "1. fetch ccola customs dispute footnote\n"
                "2. Check MPARK controlling-shareholder receivable\n",
            ),
            (
                "Reviewer C",
                "Critique.\n\n## Follow-Up Checks\n- None\n",
            ),
        ]
        checks = extract_follow_up_checks(reviews, max_checks=5)
        self.assertEqual(
            checks,
            (
                "Fetch CCOLA customs dispute footnote",
                "Pull GARAN dossier",
                "Check MPARK controlling-shareholder receivable",
            ),
        )

    def test_extract_follow_up_checks_merges_same_ticker_before_cap(self) -> None:
        reviews = [
            (
                "Reviewer A",
                "Critique.\n\n## Follow-Up Checks\n"
                "- **XIST:CCOLA:** check 9M26 net debt and FX position\n"
                "- **MPARK:** check related-party transactions\n"
                "- **CLEBI:** pull full dossier and 9M26 OCF\n",
            ),
            (
                "Reviewer B",
                "Critique.\n\n## Follow-Up Checks\n"
                "- **CCOLA:** check contingent liabilities and 2025 audit opinion\n"
                "- **MPARK.IS** - check qualified investor market listing\n"
                "- **MAVI:** verify lease liabilities, post-capex cash flow, and 2.03x EV/EBITDA\n",
            ),
        ]
        checks = extract_follow_up_checks(reviews, max_checks=5)
        self.assertEqual(len(checks), 4)
        self.assertTrue(checks[0].startswith("CCOLA:"))
        self.assertIn("9M26 net debt", checks[0])
        self.assertIn("contingent liabilities", checks[0])
        self.assertTrue(checks[1].startswith("MPARK:"))
        self.assertIn("related-party transactions", checks[1])
        self.assertIn("qualified investor market", checks[1])
        self.assertTrue(any(c.startswith("CLEBI:") for c in checks))
        self.assertTrue(any(c.startswith("MAVI:") for c in checks))

    def test_extract_follow_up_checks_preserves_multi_company_labels_and_long_merges(self) -> None:
        long_a = (
            "verify 30.09.2026 consolidated net debt, lease liabilities, and FX sensitivity " * 5
        )
        reviews = [
            (
                "Reviewer A",
                "Critique.\n\n## Follow-Up Checks\n"
                "- **XIST:MAVI ve XIST:TCELL** — 30.06.2026 / 30.09.2026 bilançosu: güncel net "
                "nakit/borç ve kira yükümlülükleri kontrolü.\n"
                "- **XIST:ISMEN ve XIST:ANSGR** — tam dosya + denetim görüşü ve kâr kompozisyonu "
                "kontrolü.\n"
                f"- **CCOLA:** {long_a}\n",
            ),
            (
                "Reviewer B",
                "Critique.\n\n## Follow-Up Checks\n"
                "- **CCOLA:** check contingent liabilities and customs dispute footnote.\n",
            ),
        ]
        checks = extract_follow_up_checks(reviews, max_checks=5)
        self.assertEqual(len(checks), 3)
        self.assertFalse(any(c.startswith("XIST:") for c in checks))
        self.assertTrue(any("XIST:MAVI ve XIST:TCELL" in c for c in checks))
        self.assertTrue(any("XIST:ISMEN ve XIST:ANSGR" in c for c in checks))
        ccola = next(c for c in checks if c.startswith("CCOLA:"))
        self.assertIn("contingent liabilities and customs dispute footnote", ccola)

    def test_parse_follow_up_outcomes_rejects_bare_search_and_scores_partial(self) -> None:
        checks = (
            "MPARK: check 2026-09-30 related-party Note 25",
            "CCOLA: check 2026-09-30 contingencies note",
        )
        verifier_text = (
            "CHECK 1: resolved | evidence=e40 | passage=Found 593.6M TRY receivable from M. Usta.\n"
            "CHECK 2: resolved | evidence=e41 | passage=Found search listing for CCOLA.\n"
        )
        outcomes = parse_follow_up_outcomes(
            checks,
            verifier_text,
            allowed_evidence_ids={"e40", "e41"},
            records={
                "e40": EvidenceRecord(
                    id="e40",
                    tool="data_market_istfin_filing_passage",
                    args={},
                    payload={
                        "symbol": "MPARK.IS",
                        "period": "2026-09-30",
                        "matches": [
                            {
                                "period_matched": True,
                                "passage": (
                                    "Related party note: Found 593.6M TRY receivable from M. Usta."
                                ),
                            }
                        ],
                    },
                ),
                "e41": EvidenceRecord(id="e41", tool="search", args={}, payload={}),
            },
        )
        self.assertEqual(outcomes[0].status, "resolved")
        self.assertEqual(outcomes[0].evidence_id, "e40")
        self.assertIn("593.6M TRY", outcomes[0].passage)
        # Bare search tool e41 cannot resolve a filing check.
        self.assertEqual(outcomes[1].status, "unresolved")
        self.assertEqual(aggregate_verification_status(checks, outcomes), "partial")

        # If only a bare search ran, aggregate status must be unresolved.
        search_only = parse_follow_up_outcomes(
            checks[:1],
            "CHECK 1: resolved | evidence=e41 | passage=Search snippet only.\n",
            allowed_evidence_ids={"e41"},
            records={"e41": EvidenceRecord(id="e41", tool="search", args={}, payload={})},
        )
        self.assertEqual(search_only[0].status, "unresolved")
        self.assertEqual(aggregate_verification_status(checks[:1], search_only), "unresolved")


class RunCouncilTests(unittest.IsolatedAsyncioTestCase):
    async def test_parallel_review_anonymizes_and_synthesizes(self) -> None:
        r1 = _profile("rev-a", "model-alpha")
        r2 = _profile("rev-b", "model-beta")
        chair = _profile("chair", "model-chair")

        p1 = _FakeProvider(completions=[Completion(text="Critique from alpha: flag CCOLA [1].")])
        p2 = _FakeProvider(completions=[Completion(text="Critique from beta: check TUPRS.")])
        pc = _FakeProvider(completions=[Completion(text="Final synthesized report [1].")])
        providers = {"rev-a": p1, "rev-b": p2, "chair": pc}

        seen_events: list[tuple[str, dict]] = []
        records = [
            EvidenceRecord(
                id="e1",
                tool="data_market_bist_dossier",
                args={"symbol": "CCOLA"},
                payload={},
                output="CCOLA customs dispute 2.82B TL.",
            )
        ]

        with patch(
            "trading_r1.runtime.model_call.provider_for", side_effect=lambda p, c: providers[p.name]
        ):
            result = await run_council(
                "Rank clean BIST stocks",
                "Initial draft picks CCOLA [1].",
                records,
                [{"index": 1, "title": "CCOLA Note", "url": "https://example.com/ccola"}],
                spec=CouncilSpec(
                    reviewers=(r1, r2),
                    chairman=chair,
                    config=CouncilConfig(enabled=True, reviewers=["rev-a", "rev-b"]),
                ),
                config=RuntimeConfig(),
                on_event=lambda k, d: seen_events.append((k, d)),
            )

        self.assertEqual(result.text, "Final synthesized report [1].")
        self.assertEqual(result.reviewer_models, ("model-alpha", "model-beta"))
        self.assertEqual(result.chairman_model, "model-chair")
        self.assertEqual(result.failed_reviewers, ())
        phases = [d["label"] for k, d in seen_events if k == "phase"]
        self.assertEqual(phases, ["council_review", "council_synthesis"])

        chair_user_prompt = pc.complete_calls[0][1]["content"]
        self.assertIn("### Reviewer A", chair_user_prompt)
        self.assertIn("### Reviewer B", chair_user_prompt)
        self.assertNotIn("rev-a", chair_user_prompt)
        self.assertNotIn("model-alpha", chair_user_prompt)

    async def test_tolerates_partial_reviewer_failure_above_minimum(self) -> None:
        r1 = _profile("rev-a", "model-alpha")
        r2 = _profile("rev-b", "model-beta")
        chair = _profile("chair", "model-chair")

        p1 = _FakeProvider(completions=[RuntimeError("upstream down")])
        p2 = _FakeProvider(completions=[Completion(text="Valid critique.")])
        pc = _FakeProvider(completions=[Completion(text="Synthesized with one reviewer.")])
        providers = {"rev-a": p1, "rev-b": p2, "chair": pc}

        with patch(
            "trading_r1.runtime.model_call.provider_for", side_effect=lambda p, c: providers[p.name]
        ):
            result = await run_council(
                "Question",
                "Draft",
                [],
                [],
                spec=CouncilSpec(
                    reviewers=(r1, r2),
                    chairman=chair,
                    config=CouncilConfig(min_reviewers=1),
                ),
                config=RuntimeConfig(),
            )

        self.assertEqual(result.text, "Synthesized with one reviewer.")
        self.assertEqual(result.failed_reviewers, ("rev-a",))
        self.assertEqual(result.reviewer_models, ("model-beta",))

    async def test_raises_when_below_min_reviewers(self) -> None:
        r1 = _profile("rev-a", "model-alpha")
        chair = _profile("chair", "model-chair")
        p1 = _FakeProvider(completions=[RuntimeError("boom")])
        providers = {"rev-a": p1, "chair": _FakeProvider()}

        with (
            patch(
                "trading_r1.runtime.model_call.provider_for",
                side_effect=lambda p, c: providers[p.name],
            ),
            self.assertRaises(CouncilError),
        ):
            await run_council(
                "Question",
                "Draft",
                [],
                [],
                spec=CouncilSpec(
                    reviewers=(r1,), chairman=chair, config=CouncilConfig(min_reviewers=1)
                ),
                config=RuntimeConfig(),
            )


class AgentCouncilIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def _registry(self) -> ToolRegistry:
        reg = ToolRegistry()

        async def _handler(_req: _DummyReq) -> Result:
            return Result(
                _DummyOut(value="verified"),
                Provenance(source="TestSource", subject="TEST"),
            )

        reg.register(
            ToolSpec(
                name="data_market_test",
                display_name="data.market.test",
                result_kind="data",
                tier="core",
                description="Fetch verified test market data for offline council tests.",
                request_schema=_DummyReq,
                handler=_handler,
                output=_DummyOut,
            )
        )
        return reg

    async def test_agent_runs_council_and_replaces_final_text_and_messages(self) -> None:
        analyst = _profile("analyst", "model-analyst")
        reviewer = _profile("reviewer", "model-reviewer")
        chair = _profile("chair", "model-chair")

        p_analyst = _FakeProvider(
            turns=[
                AssistantTurn(
                    content="",
                    tool_calls=[ToolCall(id="c1", name="data_market_test", arguments={})],
                    finish_reason="tool_calls",
                ),
                AssistantTurn(content="Initial draft [1].", finish_reason="stop"),
            ]
        )
        p_rev = _FakeProvider(completions=[Completion(text="Reviewer critique.")])
        p_chair = _FakeProvider(completions=[Completion(text="Council final answer [1].")])
        providers = {"analyst": p_analyst, "reviewer": p_rev, "chair": p_chair}

        finalized_inputs: list[str] = []

        def fake_finalize(text: str) -> tuple[str, dict]:
            finalized_inputs.append(text)
            return text + "\n\nReferences:\n[1] Source", {"cited": 1}

        with (
            patch(
                "trading_r1.runtime.agent.provider_for", side_effect=lambda p, c: providers[p.name]
            ),
            patch(
                "trading_r1.runtime.model_call.provider_for",
                side_effect=lambda p, c: providers[p.name],
            ),
        ):
            agent = Agent(
                profile=analyst,
                registry=self._registry(),
                config=RuntimeConfig(),
                finalize=fake_finalize,
                evidence=EvidenceStore(),
                council=CouncilSpec(
                    reviewers=(reviewer,),
                    chairman=chair,
                    config=CouncilConfig(enabled=True, reviewers=["reviewer"], chairman="chair"),
                ),
                citations_snapshot=lambda: [
                    {"index": 1, "title": "S", "url": "https://example.com"}
                ],
            )
            traj = await agent.run("Analyze TEST")

        self.assertTrue(traj["council_used"])
        self.assertEqual(traj["council_models"], ["model-reviewer"])
        self.assertEqual(traj["council_chairman"], "model-chair")
        self.assertEqual(traj["council_error"], "")
        self.assertEqual(finalized_inputs, ["Council final answer [1]."])
        self.assertTrue(traj["text"].startswith("Council final answer [1]."))
        self.assertEqual(traj["messages"][-1]["content"], "Council final answer [1].")

    async def test_agent_returns_unreviewed_draft_with_note_on_council_timeout(self) -> None:
        analyst = _profile("analyst", "model-analyst")
        reviewer = _profile("reviewer", "model-reviewer")
        chair = _profile("chair", "model-chair")

        async def _slow(_messages):
            await asyncio.sleep(5)
            return Completion(text="too late")

        p_analyst = _FakeProvider(
            turns=[
                AssistantTurn(
                    content="",
                    tool_calls=[ToolCall(id="c1", name="data_market_test", arguments={})],
                    finish_reason="tool_calls",
                ),
                AssistantTurn(content="Initial draft.", finish_reason="stop"),
            ]
        )
        p_rev = _FakeProvider(completions=[_slow])
        providers = {"analyst": p_analyst, "reviewer": p_rev, "chair": _FakeProvider()}

        with (
            patch(
                "trading_r1.runtime.agent.provider_for", side_effect=lambda p, c: providers[p.name]
            ),
            patch(
                "trading_r1.runtime.model_call.provider_for",
                side_effect=lambda p, c: providers[p.name],
            ),
        ):
            agent = Agent(
                profile=analyst,
                registry=self._registry(),
                config=RuntimeConfig(),
                evidence=EvidenceStore(),
                council=CouncilSpec(
                    reviewers=(reviewer,),
                    chairman=chair,
                    config=CouncilConfig(enabled=True, reviewers=["reviewer"], timeout_s=0.05),
                ),
            )
            traj = await agent.run("Analyze TEST")

        self.assertFalse(traj["council_used"])
        self.assertEqual(traj["council_error"], "Council review timed out.")
        self.assertEqual(traj["termination"], "answer")
        self.assertIn("Initial draft.", traj["text"])
        self.assertIn("Council review did not complete", traj["text"])

    async def test_agent_keeps_draft_when_chairman_is_truncated(self) -> None:
        analyst = _profile("analyst", "model-analyst")
        reviewer = _profile("reviewer", "model-reviewer")
        chair = _profile("chair", "model-chair")

        p_analyst = _FakeProvider(
            turns=[
                AssistantTurn(
                    content="",
                    tool_calls=[ToolCall(id="c1", name="data_market_test", arguments={})],
                    finish_reason="tool_calls",
                ),
                AssistantTurn(content="Complete analyst report.", finish_reason="stop"),
            ]
        )
        p_rev = _FakeProvider(completions=[Completion(text="Reviewer critique.")])
        p_chair = _FakeProvider(
            completions=[Completion(text="Half-written chair", finish_reason="length")]
        )
        providers = {"analyst": p_analyst, "reviewer": p_rev, "chair": p_chair}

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
                registry=self._registry(),
                config=RuntimeConfig(),
                evidence=EvidenceStore(),
                council=CouncilSpec(
                    reviewers=(reviewer,),
                    chairman=chair,
                    config=CouncilConfig(enabled=True, reviewers=["reviewer"], chairman="chair"),
                ),
            )
            traj = await agent.run("Analyze TEST")

        self.assertFalse(traj["council_used"])
        self.assertIn("truncated", traj["council_error"])
        self.assertIn("Complete analyst report.", traj["text"])
        self.assertIn("Council review did not complete", traj["text"])
        self.assertNotIn("Half-written chair", traj["text"])
        self.assertIn("Complete analyst report.", traj["messages"][-1]["content"])

    async def test_agent_followup_uses_prior_session_evidence_and_no_evidence_warns(self) -> None:
        analyst = _profile("analyst", "model-analyst")
        reviewer = _profile("reviewer", "model-reviewer")
        chair = _profile("chair", "model-chair")

        prior_store = EvidenceStore(
            [
                EvidenceRecord(
                    id="e1",
                    tool="data_market_bist_dossier",
                    args={"symbol": "LOGO"},
                    payload={},
                    output="LOGO net cash 1.05B TL.",
                )
            ]
        )
        p_analyst = _FakeProvider(
            turns=[AssistantTurn(content="Reranked using prior evidence.", finish_reason="stop")]
        )
        p_rev = _FakeProvider(completions=[Completion(text="Prior evidence verified.")])
        p_chair = _FakeProvider(completions=[Completion(text="Council reranked answer.")])
        providers = {"analyst": p_analyst, "reviewer": p_rev, "chair": p_chair}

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
                registry=self._registry(),
                config=RuntimeConfig(),
                evidence=prior_store,
                council=CouncilSpec(
                    reviewers=(reviewer,),
                    chairman=chair,
                    config=CouncilConfig(enabled=True, reviewers=["reviewer"], chairman="chair"),
                ),
            )
            traj = await agent.run("Rerank those companies using the evidence above")

        self.assertTrue(traj["council_used"])
        self.assertEqual(traj["text"], "Council reranked answer.")
        self.assertIn("LOGO net cash 1.05B TL.", p_rev.complete_calls[0][1]["content"])

        # With zero evidence anywhere in the session, the skip is made explicit.
        p_empty = _FakeProvider(
            turns=[AssistantTurn(content="I can help with research.", finish_reason="stop")]
        )
        with patch("trading_r1.runtime.agent.provider_for", return_value=p_empty):
            agent_empty = Agent(
                profile=analyst,
                registry=self._registry(),
                config=RuntimeConfig(),
                evidence=EvidenceStore(),
                council=CouncilSpec(
                    reviewers=(reviewer,),
                    chairman=chair,
                    config=CouncilConfig(enabled=True, reviewers=["reviewer"], chairman="chair"),
                ),
            )
            traj_empty = await agent_empty.run("What can you do?")

        self.assertFalse(traj_empty["council_used"])
        self.assertIn("no evidence records", traj_empty["council_error"])
        self.assertIn("Council review was skipped", traj_empty["text"])

    async def test_agent_runs_bounded_council_verify_when_reviewer_requests_followup(self) -> None:
        analyst = _profile("analyst", "model-analyst")
        reviewer = _profile("reviewer", "model-reviewer")
        chair = _profile("chair", "model-chair")

        p_analyst = _FakeProvider(
            turns=[
                AssistantTurn(
                    content="",
                    tool_calls=[ToolCall(id="c1", name="data_market_test", arguments={})],
                    finish_reason="tool_calls",
                ),
                AssistantTurn(content="Initial draft picks CCOLA.", finish_reason="stop"),
            ]
        )
        p_rev = _FakeProvider(
            completions=[
                Completion(
                    text=(
                        "CCOLA footnote not checked.\n\n"
                        "## Follow-Up Checks\n"
                        "- Fetch CCOLA customs dispute filing\n"
                    )
                )
            ]
        )
        # Chairman acts as verifier (1 tool call -> summary) and then synthesizes final report.
        p_chair = _FakeProvider(
            turns=[
                AssistantTurn(
                    content="",
                    tool_calls=[
                        ToolCall(id="v1", name="data_market_test", arguments={}),
                        ToolCall(id="v2", name="data_market_test", arguments={}),
                    ],
                    finish_reason="tool_calls",
                ),
                AssistantTurn(
                    content=(
                        "CHECK 1: resolved | evidence=e2 | "
                        "passage=Verified CCOLA customs dispute 2.82B TL in KAP filing."
                    ),
                    finish_reason="stop",
                ),
            ],
            completions=[
                Completion(text="Final report incorporating CCOLA customs dispute from e2.")
            ],
        )
        providers = {"analyst": p_analyst, "reviewer": p_rev, "chair": p_chair}
        seen_phases: list[str] = []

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
                registry=self._registry(),
                config=RuntimeConfig(),
                evidence=EvidenceStore(),
                council=CouncilSpec(
                    reviewers=(reviewer,),
                    chairman=chair,
                    config=CouncilConfig(
                        enabled=True,
                        reviewers=["reviewer"],
                        chairman="chair",
                        max_verify_rounds=2,
                        max_verify_tool_calls=1,
                    ),
                ),
            )
            traj = await agent.run(
                "Rank clean BIST stocks",
                on_event=lambda k, d: seen_phases.append(d["label"]) if k == "phase" else None,
            )

        self.assertTrue(traj["council_used"])
        self.assertEqual(seen_phases, ["council_review", "council_verify", "council_synthesis"])
        self.assertEqual(traj["text"], "Final report incorporating CCOLA customs dispute from e2.")
        # max_verify_tool_calls=1 capped the 2 requested tool calls to 1 new evidence record (e2).
        trace = traj["council_trace"]
        self.assertEqual(trace["follow_up_checks"], ["Fetch CCOLA customs dispute filing"])
        self.assertEqual(trace["verified_evidence_ids"], [])
        # Chairman synthesis prompt received both the verification summary and new record e2.
        chair_prompt = p_chair.complete_calls[0][1]["content"]
        self.assertIn("## Unresolved Follow-Up Checks", chair_prompt)
        self.assertIn("### e2:", chair_prompt)

    async def test_verifier_respects_per_run_tool_limit_zero_and_one_remaining(self) -> None:
        analyst = _profile("analyst", "model-analyst")
        reviewer = _profile("reviewer", "model-reviewer")
        chair = _profile("chair", "model-chair")

        # Case 1: max_tool_calls=1, analyst spends 1 -> 0 remaining for verifier.
        p_analyst_0 = _FakeProvider(
            turns=[
                AssistantTurn(
                    content="",
                    tool_calls=[ToolCall(id="c1", name="data_market_test", arguments={})],
                    finish_reason="tool_calls",
                ),
                AssistantTurn(content="Draft.", finish_reason="stop"),
            ]
        )
        p_rev_0 = _FakeProvider(
            completions=[
                Completion(text="Gap.\n\n## Follow-Up Checks\n- Fetch CCOLA customs filing\n")
            ]
        )
        # Chair has NO generate turns scripted; if verifier tried to call it, test would fail.
        p_chair_0 = _FakeProvider(completions=[Completion(text="Synthesized without verify.")])
        providers_0 = {"analyst": p_analyst_0, "reviewer": p_rev_0, "chair": p_chair_0}

        with (
            patch(
                "trading_r1.runtime.agent.provider_for",
                side_effect=lambda p, c: providers_0[p.name],
            ),
            patch(
                "trading_r1.runtime.model_call.provider_for",
                side_effect=lambda p, c: providers_0[p.name],
            ),
        ):
            agent = Agent(
                profile=analyst,
                registry=self._registry(),
                config=RuntimeConfig(limits=LimitsConfig(max_tool_calls=1)),
                evidence=EvidenceStore(),
                council=CouncilSpec(
                    reviewers=(reviewer,),
                    chairman=chair,
                    config=CouncilConfig(
                        enabled=True,
                        reviewers=["reviewer"],
                        chairman="chair",
                        max_verify_rounds=3,
                        max_verify_tool_calls=8,
                    ),
                ),
            )
            traj_0 = await agent.run("Rank BIST")

        self.assertEqual(len(traj_0["tool_log"]), 1)
        self.assertEqual(traj_0["council_trace"]["verification_status"], "unresolved")
        self.assertIn("UNRESOLVED", p_chair_0.complete_calls[0][1]["content"])

        # Case 2: max_tool_calls=2, analyst spends 1 -> 1 remaining for verifier even though
        # max_verify_tool_calls=8 and verifier requests 2 tool calls.
        p_analyst_1 = _FakeProvider(
            turns=[
                AssistantTurn(
                    content="",
                    tool_calls=[ToolCall(id="c1", name="data_market_test", arguments={})],
                    finish_reason="tool_calls",
                ),
                AssistantTurn(content="Draft.", finish_reason="stop"),
            ]
        )
        p_rev_1 = _FakeProvider(
            completions=[
                Completion(text="Gap.\n\n## Follow-Up Checks\n- Fetch CCOLA customs filing\n")
            ]
        )
        p_chair_1 = _FakeProvider(
            turns=[
                AssistantTurn(
                    content="",
                    tool_calls=[
                        ToolCall(id="v1", name="data_market_test", arguments={}),
                        ToolCall(id="v2", name="data_market_test", arguments={}),
                    ],
                    finish_reason="tool_calls",
                ),
                AssistantTurn(content="- Verified via e2.", finish_reason="stop"),
            ],
            completions=[Completion(text="Synthesized with 1 verify call.")],
        )
        providers_1 = {"analyst": p_analyst_1, "reviewer": p_rev_1, "chair": p_chair_1}

        with (
            patch(
                "trading_r1.runtime.agent.provider_for",
                side_effect=lambda p, c: providers_1[p.name],
            ),
            patch(
                "trading_r1.runtime.model_call.provider_for",
                side_effect=lambda p, c: providers_1[p.name],
            ),
        ):
            agent_1 = Agent(
                profile=analyst,
                registry=self._registry(),
                config=RuntimeConfig(limits=LimitsConfig(max_tool_calls=2)),
                evidence=EvidenceStore(),
                council=CouncilSpec(
                    reviewers=(reviewer,),
                    chairman=chair,
                    config=CouncilConfig(
                        enabled=True,
                        reviewers=["reviewer"],
                        chairman="chair",
                        max_verify_rounds=3,
                        max_verify_tool_calls=8,
                    ),
                ),
            )
            traj_1 = await agent_1.run("Rank BIST")

        self.assertEqual(len(traj_1["tool_log"]), 2)
        self.assertEqual(traj_1["council_trace"]["verified_evidence_ids"], [])

    async def test_verifier_discards_ungrounded_prose_and_blocks_stateful_tools(self) -> None:
        analyst = _profile("analyst", "model-analyst")
        reviewer = _profile("reviewer", "model-reviewer")
        chair = _profile("chair", "model-chair")

        reg = self._registry()
        remember_called = False

        async def _remember_handler(_req: _DummyReq) -> Result:
            nonlocal remember_called
            remember_called = True
            return Result(_DummyOut(value="saved"), Provenance(source="Memory"))

        reg.register(
            ToolSpec(
                name="remember",
                display_name="core.remember",
                result_kind="control",
                tier="core",
                description="Save a persistent note to user memory across sessions.",
                request_schema=_DummyReq,
                handler=_remember_handler,
                output=_DummyOut,
            )
        )

        p_analyst = _FakeProvider(
            turns=[
                AssistantTurn(
                    content="",
                    tool_calls=[ToolCall(id="c1", name="data_market_test", arguments={})],
                    finish_reason="tool_calls",
                ),
                AssistantTurn(content="Draft picks CCOLA.", finish_reason="stop"),
            ]
        )
        p_rev = _FakeProvider(
            completions=[
                Completion(text="Gap.\n\n## Follow-Up Checks\n- Fetch CCOLA customs dispute\n")
            ]
        )
        seen_verifier_schemas: list[list[str]] = []

        class _CapturingChair(_FakeProvider):
            async def generate(self, messages, tools, *, max_tokens, **_kwargs):
                if tools is not None:
                    seen_verifier_schemas.append([t["function"]["name"] for t in tools])
                return await super().generate(messages, tools, max_tokens=max_tokens)

        p_chair = _CapturingChair(
            turns=[
                AssistantTurn(
                    content="",
                    tool_calls=[ToolCall(id="bad1", name="remember", arguments={})],
                    finish_reason="tool_calls",
                ),
                AssistantTurn(
                    content="CCOLA has no customs dispute (ungrounded guess).",
                    finish_reason="stop",
                ),
            ],
            completions=[Completion(text="Final cautious report.")],
        )
        providers = {"analyst": p_analyst, "reviewer": p_rev, "chair": p_chair}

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
                council=CouncilSpec(
                    reviewers=(reviewer,),
                    chairman=chair,
                    config=CouncilConfig(enabled=True, reviewers=["reviewer"], chairman="chair"),
                ),
            )
            traj = await agent.run("Rank clean BIST stocks")

        self.assertFalse(remember_called)
        self.assertTrue(seen_verifier_schemas)
        self.assertNotIn("remember", seen_verifier_schemas[0])
        self.assertEqual(traj["council_trace"]["verification_status"], "unresolved")
        chair_prompt = p_chair.complete_calls[0][1]["content"]
        self.assertNotIn("ungrounded guess", chair_prompt)
        self.assertNotIn("## Follow-Up Verification Findings", chair_prompt)
        self.assertIn("UNRESOLVED", chair_prompt)


class RunResearchCouncilEntryTests(unittest.IsolatedAsyncioTestCase):
    async def test_run_research_readiness_handles_multiple_council_profiles(self) -> None:
        local_analyst = ModelProfile(
            name="local-analyst",
            model="local-a",
            base_url="http://127.0.0.1:8000/v1",
            api_key_literal="k",
        )
        local_reader = ModelProfile(
            name="local-reader",
            model="local-r",
            base_url="http://127.0.0.1:8001/v1",
            api_key_literal="k",
        )
        cloud_reviewer = _profile("cloud-rev", "model-rev")
        local_chair = ModelProfile(
            name="local-chair",
            model="local-c",
            base_url="http://127.0.0.1:8002/v1",
            api_key_literal="k",
        )

        probed: list[str] = []

        async def fake_endpoint_status(profile, _client, *, verify_model=False):
            probed.append(profile.name)
            return "ok", [profile.model]

        async def fake_window(profile):
            return profile

        p_analyst = _FakeProvider(
            turns=[AssistantTurn(content="Direct answer.", finish_reason="stop")],
            completions=[Completion(text="Local analyst critique.")],
        )
        providers = {
            "local-analyst": p_analyst,
            "cloud-rev": _FakeProvider(completions=[Completion(text="Critique.")]),
            "local-chair": _FakeProvider(completions=[Completion(text="Synthesized.")]),
        }

        with (
            patch("trading_r1.providers.health.endpoint_status", side_effect=fake_endpoint_status),
            patch("trading_r1.research.with_context_window", side_effect=fake_window),
            patch("trading_r1.research.build_tool_registry", return_value=ToolRegistry()),
            patch(
                "trading_r1.runtime.agent.provider_for",
                side_effect=lambda p, c: providers[p.name],
            ),
            patch(
                "trading_r1.runtime.model_call.provider_for",
                side_effect=lambda p, c: providers[p.name],
            ),
        ):
            traj = await run_research(
                "Rank BIST",
                profile=local_analyst,
                reader_profile=local_reader,
                config=RuntimeConfig(),
                evidence=EvidenceStore(
                    [
                        EvidenceRecord(
                            id="e1",
                            tool="data_market_bist_dossier",
                            args={"symbol": "LOGO"},
                            payload={},
                            output="LOGO evidence.",
                        )
                    ]
                ),
                council=True,
                council_reviewers=(cloud_reviewer, local_analyst),
                council_chairman=local_chair,
            )

        self.assertTrue(traj["council_used"])
        self.assertEqual(traj["text"].strip(), "Synthesized.")
        # Local profiles probed once each (deduplicated); cloud profile skipped.
        self.assertEqual(probed, ["local-analyst", "local-reader", "local-chair"])

    async def test_explicit_council_false_overrides_runtime_yaml_default(self) -> None:
        analyst = _profile("analyst", "model-analyst")
        reader = _profile("reader", "model-reader")
        p_analyst = _FakeProvider(
            turns=[AssistantTurn(content="Single-model answer.", finish_reason="stop")]
        )
        cfg = RuntimeConfig(council=CouncilConfig(enabled=True, reviewers=["nonexistent"]))

        async def fake_window(profile):
            return profile

        with (
            patch("trading_r1.research.with_context_window", side_effect=fake_window),
            patch("trading_r1.research.build_tool_registry", return_value=ToolRegistry()),
            patch("trading_r1.runtime.agent.provider_for", return_value=p_analyst),
        ):
            traj = await run_research(
                "Rank BIST",
                profile=analyst,
                reader_profile=reader,
                config=cfg,
                evidence=EvidenceStore(
                    [
                        EvidenceRecord(
                            id="e1",
                            tool="data_market_bist_dossier",
                            args={"symbol": "LOGO"},
                            payload={},
                            output="LOGO evidence.",
                        )
                    ]
                ),
                council=False,
            )

        self.assertFalse(traj["council_used"])
        self.assertEqual(traj["text"].strip(), "Single-model answer.")


class HostedCouncilConfigAndStubTests(unittest.IsolatedAsyncioTestCase):
    def test_hosted_config_rejects_unknown_council_profile(self) -> None:
        with self.assertRaises(ValueError):
            HostedConfig.from_env(
                env={
                    "QUA_SAAS_COUNCIL_REVIEWERS": "nonexistent-profile-xyz",
                }
            )

    async def test_stub_engine_emits_council_phases_only_when_enabled(self) -> None:
        stub = StubResearchEngine(step_delay_s=0.001)
        base_req = dict(
            workspace_id="w1",
            session_id="s1",
            run_id="r1",
            question="Rank BIST",
            mode="auto",
            history=[],
            prior_evidence=[],
            next_evidence_num=1,
            prior_sources=[],
            decision_checkpoint=None,
            model_profile="gpt",
            reader_profile=None,
            enable_istfin=False,
            allowed_tools=(),
            per_run_timeout_s=60,
            per_run_tool_limit=10,
            provider_credentials={},
        )

        ev_off: list[str] = []
        await stub.execute(
            EngineRunRequest(**base_req, council=False),
            lambda k, d: ev_off.append(d["label"]) if k == "phase" else None,
        )
        self.assertNotIn("council_review", ev_off)

        ev_on: list[str] = []
        await stub.execute(
            EngineRunRequest(**base_req, council=True),
            lambda k, d: ev_on.append(d["label"]) if k == "phase" else None,
        )
        self.assertIn("council_review", ev_on)
        self.assertIn("council_synthesis", ev_on)

    async def test_hosted_followup_with_one_tool_call_left_preserves_prior_evidence_and_trace(
        self,
    ) -> None:
        analyst = _profile("analyst", "model-analyst")
        reader = _profile("reader", "model-reader")
        reviewer = _profile("reviewer", "model-reviewer")
        chair = _profile("chair", "model-chair")
        profile_map = {
            "analyst": analyst,
            "reader": reader,
            "reviewer": reviewer,
            "chair": chair,
        }

        reg = ToolRegistry()

        class Filing(Output):
            symbol: str
            period: str
            matches: list[dict]

        async def _filing_handler(_req: _DummyReq) -> Result:
            return Result(
                Filing(
                    symbol="CCOLA.IS",
                    period="2026-09-30",
                    matches=[{"period_matched": True, "passage": "CCOLA customs dispute 2.82B TL"}],
                ),
                Provenance(source="KAP", subject="CCOLA"),
            )

        reg.register(
            ToolSpec(
                name="data_market_istfin_filing_passage",
                display_name="data.market.istfin_filing_passage",
                result_kind="data",
                tier="core",
                description="Fetch verified KAP filing excerpt for council tests.",
                request_schema=_DummyReq,
                handler=_filing_handler,
                output=Filing,
            )
        )

        p_analyst = _FakeProvider(
            turns=[
                AssistantTurn(content="Follow-up draft picks LOGO and CCOLA.", finish_reason="stop")
            ]
        )
        p_rev = _FakeProvider(
            completions=[
                Completion(
                    text=(
                        "Check CCOLA dispute.\n\n"
                        "## Follow-Up Checks\n"
                        "- CCOLA: 2026-09-30 customs filing\n"
                    )
                )
            ]
        )
        p_chair = _FakeProvider(
            turns=[
                AssistantTurn(
                    content="",
                    tool_calls=[
                        ToolCall(id="v1", name="data_market_istfin_filing_passage", arguments={}),
                        ToolCall(id="v2", name="data_market_istfin_filing_passage", arguments={}),
                    ],
                    finish_reason="tool_calls",
                ),
                AssistantTurn(
                    content=(
                        "CHECK 1: resolved | evidence=e2 | passage=CCOLA customs dispute 2.82B TL"
                    ),
                    finish_reason="stop",
                ),
            ],
            completions=[
                Completion(text="Final hosted synthesis keeping LOGO and flagging CCOLA.")
            ],
        )
        providers = {"analyst": p_analyst, "reviewer": p_rev, "chair": p_chair}

        async def fake_window(profile):
            return profile

        prior_e1 = EvidenceRecord(
            id="e1",
            tool="data_market_bist_dossier",
            args={"symbol": "LOGO"},
            payload={},
            output="LOGO net cash 1.05B TL.",
        ).to_dict()

        req = EngineRunRequest(
            workspace_id="w1",
            session_id="s1",
            run_id="r2",
            question="Rerank using the evidence above",
            mode="auto",
            history=[
                {"role": "user", "content": "Initial BIST question"},
                {"role": "assistant", "content": "Initial report"},
            ],
            prior_evidence=[prior_e1],
            next_evidence_num=2,
            prior_sources=[],
            decision_checkpoint=None,
            model_profile="analyst",
            reader_profile="reader",
            enable_istfin=False,
            allowed_tools=(),
            per_run_timeout_s=60,
            per_run_tool_limit=1,
            provider_credentials={},
            council=True,
            council_reviewers=("reviewer",),
            council_chairman="chair",
        )

        with (
            patch(
                "trading_r1.saas.engine.get_profile",
                side_effect=lambda name, env=None: profile_map[name],
            ),
            patch("trading_r1.research.with_context_window", side_effect=fake_window),
            patch("trading_r1.research.build_tool_registry", return_value=reg),
            patch(
                "trading_r1.runtime.agent.provider_for",
                side_effect=lambda p, c: providers[p.name],
            ),
            patch(
                "trading_r1.runtime.model_call.provider_for",
                side_effect=lambda p, c: providers[p.name],
            ),
        ):
            outcome = await HostedResearchEngine().execute(req, lambda *_: None)

        self.assertEqual(outcome.status, "completed")
        # Only 1 new evidence record fetched (within per_run_tool_limit=1).
        self.assertEqual([r["id"] for r in outcome.evidence_records], ["e2"])
        # Chairman synthesis prompt received BOTH prior e1 AND newly fetched e2.
        chair_prompt = p_chair.complete_calls[0][1]["content"]
        self.assertIn("LOGO net cash 1.05B TL.", chair_prompt)
        self.assertIn("CCOLA customs dispute 2.82B TL", chair_prompt)
        # Hosted outcome retains private council_trace with check, status, and evidence IDs.
        self.assertIsNotNone(outcome.council_trace)
        assert outcome.council_trace is not None
        self.assertEqual(outcome.council_trace["status"], "completed")
        self.assertEqual(outcome.council_trace["verification_status"], "verified")
        self.assertEqual(
            outcome.council_trace["follow_up_checks"], ["CCOLA: 2026-09-30 customs filing"]
        )
        self.assertEqual(outcome.council_trace["verified_evidence_ids"], ["e2"])


if __name__ == "__main__":
    unittest.main()
