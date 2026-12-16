# SPDX-License-Identifier: Apache-2.0

import datetime as dt
import unittest
from unittest.mock import patch

from trading_r1.assembly import build_run_registry, builtin_skill_registry, catalog_tool_registry
from trading_r1.runtime.dispatch import dispatch
from trading_r1.runtime.evidence import EvidenceStore, lineage
from trading_r1.runtime.modes import MODES
from trading_r1.runtime.prompts import render_capabilities
from trading_r1.runtime.skill_registry import SkillSessionState
from trading_r1.runtime.taxonomy import classify_issues
from trading_r1.runtime.tool_registry import ToolSessionState
from trading_r1.tools.core.discovery import NAME
from trading_r1.tools.data.market import bist_screen
from trading_r1.tools.data.market.bist_screen import screen_capture_scope


class DiscoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.skills = builtin_skill_registry()
        self.bind(EvidenceStore(), "run1")

    def bind(self, store, run):
        self.state = ToolSessionState(evidence=store, run=run)
        self.registry = build_run_registry(
            catalog_tool_registry(), self.skills, self.state, SkillSessionState(), lambda *_: None
        )

    async def call(self, name, args):
        return await dispatch(name, args, registry=self.registry, session_state=self.state)

    def source(self, tool, payload, **provenance):
        return self.state.evidence.add(
            tool=tool, args={}, payload=payload, meta=provenance, run=self.state.run
        ).id

    def capture(self, *symbols: str, capture_id: str = "a" * 32) -> str:
        self.source(
            "data_market_bist_screen",
            {
                "capture_id": capture_id,
                "captured_at": "2024-06-12T10:00:00Z",
                "total_matched": len(symbols),
                "rows": [{"symbol": sym} for sym in symbols],
            },
        )
        return capture_id

    @staticmethod
    def decision(symbol, evidence_id, path, **fields):
        return {
            "symbol": symbol,
            "track": "supply_chain",
            "verdict": "watch",
            "change": "First production line qualified; prior lines were pilot only.",
            "business_impact": "Capacity financing is committed despite negative earnings.",
            "counterevidence": "There is no binding volume commitment yet.",
            "next_milestone": "Check sales and collections in the next filing.",
            "evidence": [{"evidence_id": evidence_id, "path": path}],
            **fields,
        }

    async def test_bist_pages_and_verdicts_survive_resume_without_counting_unseen_names(self):
        rules = self.skills.get("discovery")
        loaded = await self.call("load_skill", {"skills": ["discovery"]})
        self.assertTrue(loaded.ok, loaded.text)
        self.assertEqual(rules.domain, "equity")
        self.assertIn(NAME, loaded.payload["skills"][0]["tools_loaded"])

        rows = [
            {"symbol": "XIST:SUPPL", "name": "Supplier", "market_cap_usd": 80, "pe": -6},
            {"symbol": "XIST:PROMO", "name": "Peer", "market_cap_usd": 60, "pe": 10},
            {"symbol": "XIST:UNSEEN", "name": "Unseen", "market_cap_usd": 50},
            {"symbol": "XIST:LATER", "name": "Later", "market_cap_usd": 40},
        ]
        with (
            patch.object(bist_screen.bist, "screen_stocks", return_value=(rows, [])),
            screen_capture_scope(),
        ):
            page = await self.call(bist_screen.SPEC.name, {"limit": 2})
            self.assertTrue(page.ok, page.text)
            capture = page.payload["capture_id"]
            sup = self.source(
                "data_market_istfin_disclosure",
                {
                    "disclosure": {
                        "published_at": "2024-06-12T14:00:00Z",
                        "content": [{"value": "Plant financing signed. Net earnings negative."}],
                    }
                },
            )
            promo = self.source(
                "data_market_bist",
                {"rows": [{"text": "Nonbinding order worth about 0.2% of annual sales."}]},
            )
            watch = self.decision(
                "SUPPL.IS",
                sup,
                "disclosure.content[0].value",
                publication={"evidence_id": sup, "path": "disclosure.published_at"},
            )
            reject = self.decision(
                "XIST:PROMO",
                promo,
                "rows[0].text",
                verdict="pass",
                change="Announced a nonbinding order.",
                business_impact="Only 0.2% of annual sales even if delivered.",
                counterevidence="Order is nonbinding and immaterial.",
            )
            unseen = await self.call(
                NAME, {"capture_id": capture, "decisions": [watch | {"symbol": "XIST:UNSEEN"}]}
            )
            self.assertFalse(unseen.ok)
            self.assertIn("was not returned", unseen.text)
            saved = await self.call(NAME, {"capture_id": capture, "decisions": [watch, reject]})
            self.assertTrue(saved.ok, saved.text)
            self.assertIn(f"[{saved.evidence_id}]", saved.text)
            counts = ("matched", "returned", "unseen", "examined", "rejected", "watch", "eligible")
            self.assertEqual(tuple(saved.payload[key] for key in counts), (4, 2, 2, 2, 1, 1, 0))
            self.assertEqual(
                saved.payload["verdicts"], {"XIST:SUPPL": "watch", "XIST:PROMO": "pass"}
            )
            self.assertEqual(saved.payload["decisions"][0]["published_at"], "2024-06-12T14:00:00Z")
            self.assertIsNone(saved.payload["decisions"][0]["valuation"])
            pages = [page.evidence_id]
            for _ in range(2):
                next_page = await self.call(
                    bist_screen.SPEC.name, {"cursor": page.payload["next_cursor"]}
                )
                self.assertTrue(next_page.ok, next_page.text)
                pages.append(next_page.evidence_id)

        restored = EvidenceStore.from_list(self.state.evidence.to_list())
        original = restored.get(saved.evidence_id)
        self.assertEqual(original.payload, saved.payload)
        self.assertEqual(
            set(lineage(saved.evidence_id, restored.all()).sources),
            {page.evidence_id, sup, promo},
        )
        self.bind(EvidenceStore(), "another-run")
        unavailable = await self.call(NAME, {"capture_id": capture})
        self.assertFalse(unavailable.ok)
        self.assertIn("No such BIST screen capture", unavailable.text)

        self.bind(restored, "run2")
        lost_order = self.source(
            "data_market_bist",
            {"rows": [{"text": "The customer cancelled qualification."}]},
        )
        revised = watch | {
            "verdict": "pass",
            "change": "The customer cancelled qualification.",
            "business_impact": "New capacity has no confirmed demand.",
            "counterevidence": "Customer cancellation invalidates the ramp thesis.",
            "publication": None,
            "evidence": [{"evidence_id": lost_order, "path": "rows[0].text"}],
        }
        updated = await self.call(NAME, {"capture_id": capture, "decisions": [revised]})
        self.assertTrue(updated.ok, updated.text)
        self.assertEqual(tuple(updated.payload[key] for key in counts), (4, 4, 0, 2, 2, 0, 0))
        self.assertEqual(original.payload["verdicts"]["XIST:SUPPL"], "watch")
        self.assertEqual(
            set(lineage(updated.evidence_id, restored.all()).sources),
            {*pages, lost_order},
        )

    async def test_timing_requires_a_real_publication_field_and_valid_evidence(self):
        capture = self.capture("XIST:FIX")
        undated = self.source(
            "data_market_news",
            {
                "items": [
                    {
                        "title": "Plant expansion",
                        "published": "2024-06-12",
                        "time_basis": "discovered",
                    },
                    {
                        "title": "Unrelated item",
                        "published": "2024-06-12",
                        "time_basis": "published",
                    },
                ]
            },
        )
        past_kap = self.source(
            "data_market_istfin_disclosure",
            {
                "disclosure": {
                    "published_at": "2024-06-12T10:00:00Z",
                    "title": "Material agreement",
                }
            },
        )
        future_kap = self.source(
            "data_market_istfin_disclosure",
            {
                "disclosure": {
                    "published_at": "2999-06-12T10:00:00Z",
                    "title": "Material agreement",
                }
            },
        )
        quotes = self.source(
            "data_market_quotes",
            {
                "quotes": {
                    "XIST:FIX": {"price": 30, "currency": "TRY", "session_date": "2024-06-13"}
                }
            },
        )
        calc = await self.call(
            "calc",
            {"values": {"p": f"prev:{quotes}.quotes.XIST:FIX.price"}, "expression": "p * 10 / 15"},
        )
        self.assertTrue(calc.ok, calc.text)
        watch = self.decision("XIST:FIX", undated, "items[0].title")
        hurdle = {
            "quote_evidence": quotes,
            "calculation": {"evidence_id": calc.evidence_id, "path": "result"},
            "assumptions": "Required earnings = price * 10m / 15x.",
            "plausible_range": "18 to 24 TRYm.",
        }
        cases = [
            (watch | {"early_claim": True}, "needs a recorded publication date"),
            (
                watch | {"publication": {"evidence_id": undated, "path": "items[0].published"}},
                "not a publication time",
            ),
            (
                watch
                | {
                    "early_claim": True,
                    "publication": {"evidence_id": past_kap, "path": "disclosure.published_at"},
                },
                "same evidence item cited in evidence",
            ),
            (
                watch
                | {
                    "verdict": "eligible",
                    "publication": {"evidence_id": past_kap, "path": "disclosure.published_at"},
                    "price_hurdle": hurdle,
                },
                "same evidence item cited in evidence",
            ),
            (
                watch | {"publication": {"evidence_id": undated, "path": "items[1].published"}},
                "same evidence item cited in evidence",
            ),
            (
                self.decision(
                    "XIST:FIX",
                    future_kap,
                    "disclosure.title",
                    publication={"evidence_id": future_kap, "path": "disclosure.published_at"},
                ),
                "in the future",
            ),
            (self.decision("XIST:FIX", "e999", "title"), "No discovery evidence e999"),
            (self.decision("XIST:FIX", undated, "items[9].title"), "missing or null value"),
            (
                watch | {"verdict": "eligible"},
                "Eligibility needs a publication date and price hurdle",
            ),
        ]
        for decision, message in cases:
            with self.subTest(message=message):
                out = await self.call(NAME, {"capture_id": capture, "decisions": [decision]})
                self.assertFalse(out.ok, out.text)
                self.assertIn(message, out.text)
        coverage = await self.call(NAME, {"capture_id": capture})
        self.assertTrue(coverage.ok, coverage.text)
        self.assertEqual(coverage.payload["examined"], 0)
        saved = await self.call(NAME, {"capture_id": capture, "decisions": [watch]})
        self.assertTrue(saved.ok, saved.text)
        self.assertIsNone(saved.payload["decisions"][0]["published_at"])
        self.assertEqual(saved.payload["watch"], 1)

    async def test_quote_timing_and_clock_skew_for_bist_eligibility(self):
        capture = self.capture("XIST:SUPP")
        kap = self.source(
            "data_market_istfin_disclosure",
            {
                "disclosure": {
                    "published_at": "2024-06-12T14:00:00Z",
                    "title": "Material agreement",
                }
            },
        )
        old_quote = self.source(
            "data_market_quotes",
            {
                "quotes": {
                    "XIST:SUPP": {"price": 10, "currency": "TRY", "session_date": "2020-01-02"}
                }
            },
        )
        post_quote = self.source(
            "data_market_quotes",
            {
                "quotes": {
                    "XIST:SUPP": {
                        "price": 16,
                        "currency": "TRY",
                        "as_of": "2024-06-12T15:00:00Z",
                        "session_date": "2024-06-12",
                    }
                }
            },
        )
        for qid, expected_ok in ((old_quote, False), (post_quote, True)):
            calc = await self.call(
                "calc",
                {"values": {"p": f"prev:{qid}.quotes.XIST:SUPP.price"}, "expression": "p * 5"},
            )
            self.assertTrue(calc.ok, calc.text)
            decision = self.decision(
                "XIST:SUPP",
                kap,
                "disclosure.title",
                verdict="eligible",
                publication={"evidence_id": kap, "path": "disclosure.published_at"},
                price_hurdle={
                    "quote_evidence": qid,
                    "calculation": {"evidence_id": calc.evidence_id, "path": "result"},
                    "assumptions": "Required market cap / 10x.",
                    "plausible_range": "50 to 90 TRYm.",
                },
            )
            res = await self.call(NAME, {"capture_id": capture, "decisions": [decision]})
            if not expected_ok:
                self.assertFalse(res.ok)
                self.assertIn("predates the publication date", res.text)
            else:
                self.assertTrue(res.ok, res.text)
                self.assertEqual(res.payload["eligible"], 1)

        # Future-dated quote is rejected; current-day session date is accepted.
        stamp = dt.datetime.now(dt.UTC) + dt.timedelta(minutes=1)
        ahead = stamp.isoformat().replace("+00:00", "Z")
        recent_kap = self.source(
            "data_market_istfin_disclosure",
            {"disclosure": {"published_at": ahead, "title": "Update"}},
        )
        future_quote = self.source(
            "data_market_quotes",
            {
                "quotes": {
                    "XIST:SUPP": {
                        "price": 30,
                        "currency": "TRY",
                        "as_of": "2024-06-13T10:00:00",
                        "session_date": "2999-01-01",
                    }
                }
            },
        )
        bad_calc = await self.call(
            "calc",
            {"values": {"p": f"prev:{future_quote}.quotes.XIST:SUPP.price"}, "expression": "p * 2"},
        )
        rejected = await self.call(
            NAME,
            {
                "capture_id": capture,
                "decisions": [
                    self.decision(
                        "XIST:SUPP",
                        recent_kap,
                        "disclosure.title",
                        verdict="eligible",
                        publication={
                            "evidence_id": recent_kap,
                            "path": "disclosure.published_at",
                        },
                        price_hurdle={
                            "quote_evidence": future_quote,
                            "calculation": {"evidence_id": bad_calc.evidence_id, "path": "result"},
                            "assumptions": "2x price.",
                            "plausible_range": "50 to 70.",
                        },
                    )
                ],
            },
        )
        self.assertFalse(rejected.ok)
        self.assertIn("dated, positive quote", rejected.text)

    async def test_taxonomy_classifies_deferred_core_tool_consistently(self):
        self.assertEqual(classify_issues(self.registry, self.skills), [])
        for mode in MODES.values():
            rendered = render_capabilities(self.registry, self.skills, mode)
            self.assertIn(f"Other / extensions**: tools `{NAME}`", rendered)
