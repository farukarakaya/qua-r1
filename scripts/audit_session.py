# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Audit Qua web sessions by UUID or from a JSON dump.

A dump is one session object (or a list of them) with session_id and arrays of
Qua table rows named runs, reports, run_events and evidence_records. Use ISO
timestamps and UUID strings in JSON. Reports, events and evidence link by run_id.
"""

import argparse
import json
import os
import re
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from uuid import UUID

from trading_r1.runtime.chaining import resolve_references
from trading_r1.tools.compute.series import pct_returns


def _ticker(symbol: str) -> str:
    return symbol.upper().removeprefix("XIST:").removesuffix(".IS")


def _screen_coverage(records: list[dict], markdown: str | None) -> tuple[dict, set[str]]:
    captures = defaultdict(list)
    for record in records:
        if record["tool"] == "data_market_bist_screen":
            capture_id = record["payload"].get("capture_id") or record["evidence_id"]
            captures[capture_id].append(record)

    matched = returned = 0
    truncated = []
    screened = set()
    unmentioned = {}
    mentions = set(re.findall(r"\b[A-Z0-9]+\b", markdown or ""))
    for capture_id, pages in captures.items():
        last = max((page["payload"] for page in pages), key=lambda p: p.get("returned_total", 0))
        matched += last["total_matched"]
        returned += last.get("returned_total", last.get("returned", len(last["rows"])))
        if last.get("truncated") or last.get("unseen", 0) > 0:
            cursors = {page.get("args", {}).get("cursor") for page in pages}
            if not last.get("next_cursor") or last["next_cursor"] not in cursors:
                truncated.append(capture_id)
        for page in pages:
            for row in page["payload"]["rows"]:
                ticker = _ticker(row["symbol"])
                screened.add(ticker)
                volume = row.get("avg_volume_3m_usd")
                if markdown is not None and ticker not in mentions and volume is not None:
                    unmentioned[ticker] = max(volume, unmentioned.get(ticker, volume))

    return {
        "matched": matched,
        "returned": returned,
        "truncated_without_followup": truncated,
        "unmentioned_by_usd_volume": dict(sorted(unmentioned.items(), key=lambda x: (-x[1], x[0]))),
    }, screened


def _ranked_tickers(markdown: str, screened: set[str]) -> set[str]:
    ranked = set()
    for line in markdown.splitlines():
        entry = re.match(r"\s*(?:\|\s*\d+\s*\||\d+[.)]\s+)([^|]+)", line)
        if entry:
            for symbol in re.findall(r"\b(?:XIST:)?[A-Z][A-Z0-9]{1,11}(?:\.IS)?\b", entry[1]):
                ticker = _ticker(symbol)
                bare_table_cell = line.lstrip().startswith("|") and entry[1].strip(" `*") == symbol
                if ticker != symbol or ticker in screened or bare_table_cell:
                    ranked.add(ticker)
                    break
    return ranked


def _cagr(closes: list[float], days: int) -> float:
    return (closes[-1] / closes[0]) ** (365.25 / days) - 1


def _audit_prices(records: list[dict], payloads: dict, ranked: set[str]) -> tuple[list, dict]:
    usd_paths = defaultdict(list)
    calc_paths = defaultdict(list)
    drawdowns = []
    cagr_rows = []

    for record in records:
        if record["tool"] == "calc" and isinstance(result := record["payload"].get("result"), dict):
            for symbol, closes in result.items():
                if (
                    isinstance(closes, list)
                    and len(closes) > 1
                    and all(isinstance(close, int | float) and close > 0 for close in closes)
                ):
                    ticker = _ticker(symbol.upper().removeprefix("USD_").removesuffix("_USD"))
                    calc_paths[ticker].append((record.get("inputs", []), closes))
        elif record["tool"] == "compute_risk_drawdown":
            price_args = {
                k: v[0] if isinstance(v, list) and len(v) == 1 and isinstance(v[0], str) else v
                for k, v in record.get("args", {}).items()
                if k in {"closes", "returns"}
            }
            args, errors = resolve_references(price_args, payloads)
            if not errors:
                drawdowns.append(args)

    aligned = set()
    for record in records:
        if record["tool"] != "data_market_aligned_prices":
            continue
        prices = record["payload"]
        series = prices["series"]
        start, end = prices["start"], prices["end"]
        days = (date.fromisoformat(end[:10]) - date.fromisoformat(start[:10])).days
        fx = series.get("USDTRY=X") or series.get("TRY=X")
        for symbol, closes in series.items():
            stats = prices.get("per_symbol", {}).get(symbol, {})
            ticker = _ticker(symbol)
            if ticker == symbol or ticker == "XU100" or stats.get("instrument_type") == "index":
                continue
            aligned.add(ticker)
            if days <= 0 or not fx or len(closes) != len(fx) or min(fx) <= 0 or min(closes) <= 0:
                continue
            usd = [close / rate for close, rate in zip(closes, fx, strict=True)]
            usd_paths[ticker].append(usd)
            row = {"symbol": ticker, "start": start, "end": end, "cagr": _cagr(usd, days)}
            for inputs, path in calc_paths[ticker]:
                if path == usd or (record["evidence_id"] in inputs and len(path) == len(usd)):
                    row["calc_cagr"] = _cagr(path, days)
                    usd_paths[ticker].append(path)
            cagr_rows.append(row)

    checked = {}
    for ticker in sorted(ranked | aligned):
        paths = usd_paths[ticker] or [path for _, path in calc_paths[ticker]]
        checked[ticker] = any(
            args.get("closes") == path
            or (args.get("returns") is not None and args["returns"] == pct_returns(path))
            for path in paths
            for args in drawdowns
        )
    return cagr_rows, checked


def _elapsed_s(run: dict, report: dict) -> float | None:
    def timestamp(value: datetime | str) -> datetime:
        return datetime.fromisoformat(value) if isinstance(value, str) else value

    if run.get("started_at") and run.get("finished_at"):
        return (timestamp(run["finished_at"]) - timestamp(run["started_at"])).total_seconds()
    return report.get("elapsed_s")


def audit_session_data(dump: dict) -> dict:
    """Build one scorecard per run, using the session payloads to resolve tool references."""
    evidence = defaultdict(list)
    payloads = {}
    for record in dump.get("evidence_records", []):
        evidence[record["run_id"]].append(record)
        payloads[record["evidence_id"]] = record["payload"]
    events = defaultdict(list)
    for event in dump.get("run_events", []):
        events[event["run_id"]].append(event)
    reports = {report["run_id"]: report for report in dump.get("reports", [])}

    scorecards = []
    for run in sorted(dump["runs"], key=lambda run: run.get("session_seq", 0)):
        run_id = run["id"]
        report = reports.get(run_id, {})
        markdown = report.get("body_markdown")
        records = evidence[run_id]
        coverage, screened = _screen_coverage(records, markdown)
        cagrs, drawdowns = _audit_prices(
            records, payloads, _ranked_tickers(markdown or "", screened)
        )
        usage = run.get("token_usage") or {}
        scorecards.append(
            {
                "run_id": str(run_id),
                "model": report.get("model") or (run.get("profile_snapshot") or {}).get("profile"),
                "status": run["status"],
                "elapsed_s": _elapsed_s(run, report),
                **{
                    field: sum(entry.get(key, 0) for entry in usage.values()) if usage else None
                    for field, key in (
                        ("llm_calls", "calls"),
                        ("prompt_tokens", "prompt"),
                        ("completion_tokens", "completion"),
                    )
                },
                "tool_calls": sum(event["kind"] == "tool_call" for event in events[run_id]),
                "tool_errors": sum(
                    event["kind"] == "tool_result" and event["data"].get("ok") is False
                    for event in events[run_id]
                ),
                "usd_cagrs": cagrs,
                "screen_coverage": coverage,
                "drawdown_by_symbol": drawdowns,
                "citation_count": len(report.get("citations", [])) if report else None,
                "leaked_evidence_ids": sorted(set(re.findall(r"\[e\d+\]", markdown or ""))),
            }
        )
    return {"session_id": str(dump["session_id"]), "runs": scorecards}


def format_scorecard(result: dict) -> str:
    """Render the scorecard with percentages for the two CAGR calculations."""
    lines = [f"Session {result['session_id']}"]
    for run in result["runs"]:
        lines.extend(("", f"Run {run['run_id']}"))
        for key in (
            "model",
            "status",
            "elapsed_s",
            "llm_calls",
            "prompt_tokens",
            "completion_tokens",
            "tool_calls",
            "tool_errors",
            "citation_count",
        ):
            value = run[key]
            if key == "elapsed_s" and value is not None:
                value = f"{value:.2f}"
            lines.append(f"  {key} = {value if value is not None else 'unavailable'}")
        screen = run["screen_coverage"]
        lines.append(
            f"  Screen coverage (matched / returned) = {screen['matched']} / {screen['returned']}"
        )
        for label, values in (
            ("Truncated screen captures without follow-up", screen["truncated_without_followup"]),
            (
                "Unmentioned screened names by 3-month volume",
                [
                    f"{symbol} (${volume:g}m/day)"
                    for symbol, volume in screen["unmentioned_by_usd_volume"].items()
                ],
            ),
            (
                "Ranked or aligned names with USD drawdown",
                [symbol for symbol, checked in run["drawdown_by_symbol"].items() if checked],
            ),
            (
                "Ranked or aligned names without USD drawdown",
                [symbol for symbol, checked in run["drawdown_by_symbol"].items() if not checked],
            ),
            ("Leaked evidence IDs", run["leaked_evidence_ids"]),
        ):
            lines.append(f"  {label} = {', '.join(values) or 'none'}")
        lines.append("  Point-to-point USD CAGRs (aligned prices / calc evidence)")
        for row in run["usd_cagrs"]:
            calc = f"{row['calc_cagr']:.2%}" if "calc_cagr" in row else "unavailable"
            lines.append(
                f"    {row['symbol']} ({row['start']} to {row['end']}) = {row['cagr']:.2%} / {calc}"
            )
        if not run["usd_cagrs"]:
            lines.append("    unavailable")
    if not result["runs"]:
        lines.append("  No runs")
    return "\n".join(lines)


def _load_database(session_ids: list[UUID], workspace_id: UUID | None) -> list[dict]:
    import psycopg
    from dotenv import load_dotenv
    from psycopg.rows import dict_row

    load_dotenv(Path(".env"))
    url = os.environ.get("QUA_SAAS_DATABASE_URL")
    if not url:
        raise ValueError("Set QUA_SAAS_DATABASE_URL in the environment or .env")

    dumps = []
    try:
        with psycopg.connect(
            url.replace("postgresql+psycopg://", "postgresql://", 1), row_factory=dict_row
        ) as conn:
            conn.read_only = True
            conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
            if workspace_id:
                conn.execute(
                    "SELECT set_config('app.workspace_id', %s, true)", (str(workspace_id),)
                )
            for session_id in session_ids:
                session = conn.execute(
                    "SELECT workspace_id FROM qua.sessions WHERE id = %s", (session_id,)
                ).fetchall()
                if len(session) != 1:
                    raise ValueError(
                        f"Expected one visible Qua session for {session_id}. "
                        "Check the UUID, database role and workspace scope."
                    )
                params = (session[0]["workspace_id"], session_id)
                dumps.append(
                    {
                        "session_id": session_id,
                        "runs": conn.execute(
                            "SELECT id, session_seq, status, profile_snapshot, token_usage, "
                            "started_at, finished_at FROM qua.runs "
                            "WHERE workspace_id = %s AND session_id = %s",
                            params,
                        ).fetchall(),
                        "reports": conn.execute(
                            "SELECT run_id, body_markdown, model, elapsed_s, citations "
                            "FROM qua.reports "
                            "JOIN qua.runs ON (reports.workspace_id, reports.run_id) = "
                            "(runs.workspace_id, runs.id) "
                            "WHERE runs.workspace_id = %s AND runs.session_id = %s",
                            params,
                        ).fetchall(),
                        "run_events": conn.execute(
                            "SELECT run_id, kind, data FROM qua.run_events "
                            "JOIN qua.runs ON (run_events.workspace_id, run_events.run_id) = "
                            "(runs.workspace_id, runs.id) "
                            "WHERE runs.workspace_id = %s AND runs.session_id = %s "
                            "AND kind IN ('tool_call', 'tool_result')",
                            params,
                        ).fetchall(),
                        "evidence_records": conn.execute(
                            "SELECT run_id, evidence_id, tool, args, payload, inputs "
                            "FROM qua.evidence_records WHERE workspace_id = %s AND session_id = %s "
                            "ORDER BY substring(evidence_id from 2)::bigint",
                            params,
                        ).fetchall(),
                    }
                )
    except psycopg.Error as exc:
        raise ValueError("Could not read Qua sessions from PostgreSQL") from exc
    return dumps


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__.split("\n\n", 1)[0], epilog=__doc__.split("\n\n", 1)[1]
    )
    parser.add_argument(
        "session_ids",
        type=UUID,
        nargs="*",
        metavar="SESSION_UUID",
        help="Read from PostgreSQL using QUA_SAAS_DATABASE_URL from the environment or .env",
    )
    parser.add_argument("--file", type=Path, help="Read a session dump from JSON")
    parser.add_argument(
        "--workspace-id", type=UUID, help="Workspace scope for a restricted DB role"
    )
    args = parser.parse_args()
    if bool(args.file) == bool(args.session_ids) or (args.file and args.workspace_id):
        parser.error("Provide one or more session UUIDs or --file. Use --workspace-id with UUIDs.")

    try:
        if args.file:
            data = json.loads(args.file.read_text(encoding="utf-8"))
            dumps = data if isinstance(data, list) else [data]
        else:
            dumps = _load_database(args.session_ids, args.workspace_id)
        print("\n\n".join(format_scorecard(audit_session_data(dump)) for dump in dumps))
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    except (KeyError, TypeError):
        parser.exit(1, "Invalid Qua session dump. See --help for the expected format.\n")


if __name__ == "__main__":
    main()
