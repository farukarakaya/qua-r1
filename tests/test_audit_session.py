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


def screen(number, capture_id, symbol, volume, *, matched, returned_total, args=None):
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
            "rows": [{"symbol": symbol, "avg_volume_3m_usd": volume}],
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
