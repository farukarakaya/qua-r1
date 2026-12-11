# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

import unittest

from scripts.audit_session import audit_session_data, format_scorecard


def record(number, tool, payload, *, args=None, inputs=()):
    return {
        "run_id": "run-1",
        "evidence_id": f"e{number}",
        "tool": tool,
        "payload": payload,
        "args": args or {},
        "inputs": list(inputs),
    }


def aligned_prices():
    return record(
        1,
        "data_market_aligned_prices",
        {
            "start": "2020-01-01",
            "end": "2024-01-01",
            "dates": ["2020-01-01", "2022-01-01", "2024-01-01"],
            "series": {
                "XIST:LOGO": [100, 135, 400],
                "ENKAI.IS": [120, 150, 240],
                "USDTRY=X": [10, 15, 20],
                "XIST:XU100": [1000, 1500, 2500],
            },
        },
    )


def screen(number, capture_id, symbol, volume, *, matched, returned_total, args=None, cap=None):
    unseen = matched - returned_total
    return record(
        number,
        "data_market_bist_screen",
        {
            "capture_id": capture_id,
            "total_matched": matched,
            "returned": 1,
            "returned_total": returned_total,
            "unseen": unseen,
            "truncated": unseen > 0,
            "next_cursor": f"{capture_id}:{returned_total}" if unseen else None,
            "rows": [{"symbol": symbol, "avg_volume_3m_usd": volume, "market_cap_usd": cap}],
        },
        args=args,
    )


def session(*records, markdown="", events=()):
    return {
        "session_id": "session-1",
        "runs": [
            {
                "id": "run-1",
                "status": "completed",
                "started_at": "2025-01-01T12:00:00Z",
                "finished_at": "2025-01-01T12:00:29.250Z",
                "token_usage": {
                    "research": {"calls": 2, "prompt": 180, "completion": 35},
                    "reader": {"calls": 1, "prompt": 20, "completion": 8},
                },
            }
        ],
        "reports": [
            {
                "run_id": "run-1",
                "model": "test-model",
                "elapsed_s": 28,
                "body_markdown": markdown,
                "citations": [{"index": 1}],
            }
        ],
        "run_events": list(events),
        "evidence_records": list(records),
    }


class AuditSessionTests(unittest.TestCase):
    def test_cagr_uses_usd_endpoints_and_elapsed_years(self):
        calc = record(2, "calc", {"result": {"XIST:LOGO": [10, 12, 21]}}, inputs=("e1",))
        result = audit_session_data(session(aligned_prices(), calc))
        cagrs = {row["symbol"]: row for row in result["runs"][0]["usd_cagrs"]}
        self.assertEqual(set(cagrs), {"LOGO", "ENKAI"})
        self.assertAlmostEqual(cagrs["LOGO"]["cagr"], 2**0.25 - 1)
        self.assertAlmostEqual(cagrs["LOGO"]["calc_cagr"], 2.1**0.25 - 1)
        self.assertEqual(cagrs["ENKAI"]["cagr"], 0)
        self.assertNotIn("calc_cagr", cagrs["ENKAI"])
        self.assertIn("18.92% / 20.38%", format_scorecard(result))

    def test_screen_coverage_counts_captures_and_requires_successful_followup(self):
        first = screen(1, "complete", "XIST:LOGO", 3, matched=2, returned_total=1)
        second = screen(
            2,
            "complete",
            "XIST:THYAO",
            20,
            matched=2,
            returned_total=2,
            args={"cursor": "complete:1"},
        )
        incomplete = screen(3, "incomplete", "XIST:ENKAI", 10, matched=5, returned_total=1)
        failure = {
            "run_id": "run-1",
            "kind": "tool_result",
            "data": {"name": "data_market_bist_screen", "ok": False},
        }
        result = audit_session_data(
            session(first, second, incomplete, markdown="LOGO.IS was rejected.", events=[failure])
        )
        coverage = result["runs"][0]["screen_coverage"]
        self.assertEqual(coverage["matched"], 7)
        self.assertEqual(coverage["returned"], 3)
        self.assertEqual(coverage["truncated_without_followup"], ["incomplete"])
        self.assertEqual(
            list(coverage["unmentioned_by_usd_volume"].items()),
            [
                ("THYAO", 20),
                ("ENKAI", 10),
            ],
        )

    def test_drawdown_needs_successful_call_on_each_ranked_or_aligned_path(self):
        calc = record(
            2,
            "calc",
            {"result": {"XIST:LOGO": [10, 9, 20]}},
            inputs=("e1",),
        )
        logo = record(
            3,
            "compute_risk_drawdown",
            {"max_drawdown": -0.1},
            args={"closes": "prev:e2.result.XIST:LOGO", "dates": "prev:e1.dates"},
        )
        portfolio = record(
            4,
            "compute_risk_drawdown",
            {"max_drawdown": -0.1},
            args={"returns": [-0.1, 0.15]},
        )
        dump = session(
            aligned_prices(),
            calc,
            logo,
            portfolio,
            markdown="| Rank | Symbol |\n| --- | --- |\n| 1 | **TUPRS** |",
        )
        self.assertEqual(
            audit_session_data(dump)["runs"][0]["drawdown_by_symbol"],
            {"ENKAI": False, "LOGO": True, "TUPRS": False},
        )

    def test_drawdown_accepts_compute_portfolio_compare_on_usd_paths(self):
        calc = record(
            2,
            "calc",
            {"result": {"XIST:LOGO": [10, 9, 20], "XIST:ENKAI": [12, 10, 12]}},
            inputs=("e1",),
        )
        compare = record(
            3,
            "compute_portfolio_compare",
            {
                "assets": {
                    "XIST:LOGO": {"max_drawdown": -0.1},
                    "XIST:ENKAI": {"max_drawdown": -0.17},
                }
            },
            args={
                "prices": {
                    "XIST:LOGO": "prev:e2.result.XIST:LOGO",
                    "XIST:ENKAI": "prev:e2.result.XIST:ENKAI",
                }
            },
        )
        dump = session(
            aligned_prices(),
            calc,
            compare,
            markdown="| Rank | Symbol |\n| --- | --- |\n| 1 | **TUPRS** |",
        )
        self.assertEqual(
            audit_session_data(dump)["runs"][0]["drawdown_by_symbol"],
            {"ENKAI": True, "LOGO": True, "TUPRS": False},
        )

    def test_report_flags_missing_usd_drawdown_after_successful_tool_call(self):
        drawdown = record(2, "compute_risk_drawdown", {}, args={"closes": [10, 9, 20]})
        result = audit_session_data(
            session(
                aligned_prices(),
                drawdown,
                markdown=(
                    "| Rank | Company | Ticker | USD CAGR | USD MDD | TRY drawdown |\n"
                    "| --- | --- | --- | --- | --- | --- |\n"
                    "| 1 | Logo | `LOGO.IS` | 18.92% | n/a | -10% |\n"
                    "| 2 | Enka | **XIST:ENKAI** | 0% | **-16.7%** | -12% |\n"
                    "| | BIST 100 | XU100 | 5.74% | 0% | 0% |"
                ),
            )
        )
        score = result["runs"][0]
        self.assertTrue(score["drawdown_by_symbol"]["LOGO"])
        self.assertEqual(
            score["published_drawdown_by_symbol"], {"ENKAI": True, "LOGO": False, "XU100": True}
        )
        self.assertFalse(score["published_usd_mismatches"])
        self.assertIn("Names missing published USD drawdown = LOGO", format_scorecard(result))

    def test_report_compares_usd_cagr_and_drawdown_to_aligned_evidence(self):
        calc = record(2, "calc", {"result": {"XIST:LOGO": [10, 9, 30]}}, inputs=("e1",))
        for drawdown, metrics in (("11.5%", ["cagr"]), ("11.51%", ["cagr", "drawdown"])):
            with self.subTest(drawdown=drawdown):
                result = audit_session_data(
                    session(
                        aligned_prices(),
                        calc,
                        markdown=(
                            "## Historical performance in USD\n\n"
                            f"1. **LOGO** (+31.61% CAGR, max drawdown {drawdown})\n"
                            "2. ENKAI (CAGR 0%, max drawdown -16,67%)\n"
                        ),
                    )
                )
                mismatches = result["runs"][0]["published_usd_mismatches"]
                self.assertEqual([row["metric"] for row in mismatches], metrics)
                self.assertTrue(all(row["symbol"] == "LOGO" for row in mismatches))
                self.assertAlmostEqual(mismatches[0]["expected"], 2**0.25 - 1)
                self.assertIn("31.61% published / 18.92% recomputed", format_scorecard(result))

    def test_report_compares_sub_window_to_matching_evidence(self):
        recent = aligned_prices()
        recent["evidence_id"] = "e2"
        recent["payload"]["start"] = "2022-01-01"
        recent["payload"]["dates"] = recent["payload"]["dates"][1:]
        recent["payload"]["series"] = {
            symbol: values[1:] for symbol, values in recent["payload"]["series"].items()
        }
        score = audit_session_data(
            session(
                aligned_prices(),
                recent,
                markdown=(
                    "## USD performance from 2020-01-01 to 2024-01-01\n\n"
                    "Ticker | 4y USD CAGR | 2y USD CAGR | 2y USD drawdown\n"
                    "--- | --- | --- | ---\n"
                    "LOGO | 18.92% | 49.10% | 0%"
                ),
            )
        )["runs"][0]
        self.assertFalse(score["published_usd_mismatches"])
        self.assertTrue(score["published_drawdown_by_symbol"]["LOGO"])

    def test_zero_citations_with_sources(self):
        for source in ("none", "count", "session", "event", "tool"):
            with self.subTest(source=source):
                dump = session()
                dump["reports"][0]["citations"] = []
                if source == "count":
                    dump["reports"][0]["sources_count"] = 2
                elif source == "session":
                    dump["session_sources"] = [{"source_index": 2, "first_run_id": "run-1"}]
                elif source == "event":
                    dump["run_events"] = [{"run_id": "run-1", "kind": "source", "data": {}}]
                elif source == "tool":
                    dump["evidence_records"] = [
                        record(1, "visit", {"pages": [{"citation_index": 2}]})
                    ]
                result = audit_session_data(dump)
                self.assertEqual(result["runs"][0]["zero_citations_with_sources"], source != "none")
                dump["reports"][0]["citations"] = [{"index": 2}]
                self.assertFalse(audit_session_data(dump)["runs"][0]["zero_citations_with_sources"])
        self.assertIn("zero_citations_with_sources = True", format_scorecard(result))

    def test_report_flags_citation_ranges_with_missing_endpoints(self):
        dump = session(
            markdown=(
                "Resolved [1-3]. Missing end [75-78]. Missing start [77–80]. "
                "Both missing [98-99]. Repeated [75-78].\n\n"
                "## References\n\n- [3] Source\n- [75] Source [8-9]\n- [80] Source\n"
            )
        )
        result = audit_session_data(dump)
        self.assertEqual(
            result["runs"][0]["unresolved_citation_ranges"], ["[75-78]", "[77–80]", "[98-99]"]
        )
        self.assertIn(
            "Unresolved citation ranges = [75-78], [77-80], [98-99]", format_scorecard(result)
        )

    def test_screen_coverage_highlights_only_unmentioned_material_tickers(self):
        inputs = [
            ("XIST:LOGO", 1, 1500),
            ("LOGO.IS", 2, 1600),
            ("XIST:THYAO", 25, None),
            ("XIST:ENKAI", 10, 1000),
            ("XIST:SISE", None, 1200),
            ("XIST:TUPRS", 20, 1500),
        ]
        records = [
            screen(i, f"capture-{i}", ticker, volume, matched=1, returned_total=1, cap=cap)
            for i, (ticker, volume, cap) in enumerate(inputs, 1)
        ]
        result = audit_session_data(session(*records, markdown="TUPRS.IS remains unexamined."))
        coverage = result["runs"][0]["screen_coverage"]
        self.assertEqual(coverage["returned"], 6)
        self.assertEqual(coverage["distinct_screened_tickers"], 5)
        self.assertEqual(coverage["unmentioned_material_tickers"], ["LOGO", "SISE", "THYAO"])
        self.assertIn(
            "Unmentioned material screened names = LOGO, SISE, THYAO", format_scorecard(result)
        )

    def test_report_leaks_and_run_metrics(self):
        call = {"run_id": "run-1", "kind": "tool_call", "data": {"name": "calc"}}
        failure = {"run_id": "run-1", "kind": "tool_result", "data": {"ok": False}}
        success = {"run_id": "run-1", "kind": "tool_result", "data": {"ok": True}}
        result = audit_session_data(
            session(
                markdown="See [1], `[e2]`, [e19], [e2], and [else].",
                events=[call, failure, success],
            )
        )
        score = result["runs"][0]
        self.assertEqual(
            (score["model"], score["status"], score["elapsed_s"]),
            ("test-model", "completed", 29.25),
        )
        self.assertEqual(
            (score["llm_calls"], score["prompt_tokens"], score["completion_tokens"]), (3, 200, 43)
        )
        self.assertEqual(
            (score["tool_calls"], score["tool_errors"], score["citation_count"]), (1, 1, 1)
        )
        self.assertEqual(score["leaked_evidence_ids"], ["[e19]", "[e2]"])
        self.assertIn("Leaked evidence IDs = [e19], [e2]", format_scorecard(result))


if __name__ == "__main__":
    unittest.main()
