# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Audit Qua web sessions by UUID or from a JSON dump.

A dump is one session object (or a list of them) with session_id and arrays of Qua
table rows named runs, reports, run_events, evidence_records and optional session_sources.
Use ISO timestamps and UUID strings in JSON. Reports, events and evidence link by run_id.
"""

import argparse
import json
import os
import re
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from uuid import UUID

from markdown_it import MarkdownIt
from markdown_it.tree import SyntaxTreeNode

from trading_r1.runtime.chaining import resolve_references
from trading_r1.tools.compute.risk.drawdown import max_drawdown
from trading_r1.tools.compute.series import pct_returns


def report_markdown() -> MarkdownIt:
    return MarkdownIt("commonmark").enable("table")


_SYMBOL = re.compile(r"\b(?:XIST:)?[A-Z][A-Z0-9]{1,11}(?:\.IS)?\b")
_SYMBOL_COLUMN = re.compile(r"\b(?:ticker|symbol)\b", re.IGNORECASE)
_PRICE_METRIC = re.compile(r"\b(?:cagr|drawdown|(?:max\.?\s+)?m?dd)\b", re.IGNORECASE)
_USD = re.compile(r"\bUSD\b|US\$", re.IGNORECASE)
_TRY = re.compile(r"\bTRY\b|₺", re.IGNORECASE)
_PERCENT = r"([+\-−]?\d+(?:[.,]\d+)?)\s*%"
_LEADING_PERCENT = re.compile(rf"^[~≈]?\s*{_PERCENT}")
_TRAILING_PERCENT = re.compile(rf"{_PERCENT}\s*(?:USD\s*)?$", re.IGNORECASE)
_REFERENCES = re.compile(r"^##[ \t]+References[ \t]*$(.*?)(?=^#{1,2}[ \t]|\Z)", re.I | re.M | re.S)
_CITATION_RANGE = re.compile(r"\[(\d+)\s*[-–]\s*(\d+)\](?!\()")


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
    material = set()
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
                if markdown is not None and ticker not in mentions:
                    volume = row.get("avg_volume_3m_usd")
                    if volume is not None:
                        unmentioned[ticker] = max(volume, unmentioned.get(ticker, volume))
                    if (row.get("market_cap_usd") or 0) > 1000 or (volume or 0) > 10:
                        material.add(ticker)

    return {
        "matched": matched,
        "returned": returned,
        "distinct_screened_tickers": len(screened),
        "truncated_without_followup": truncated,
        "unmentioned_by_usd_volume": dict(sorted(unmentioned.items(), key=lambda x: (-x[1], x[0]))),
        "unmentioned_material_tickers": sorted(material),
    }, screened


def _row_ticker(text: str, known: set[str], *, table_cell: bool = False) -> str | None:
    for symbol in _SYMBOL.findall(text):
        ticker = _ticker(symbol)
        if ticker != symbol or ticker in known or (table_cell and text.strip(" `*") == symbol):
            return ticker
    return None


def _price_metric(label: str, context: str) -> str | None:
    match = _PRICE_METRIC.search(label)
    in_usd = _USD.search(label) or (_USD.search(context) and not _TRY.search(context))
    if match and in_usd and not _TRY.search(label):
        return "cagr" if match[0].lower() == "cagr" else "drawdown"
    return None


def _published_prices(body: str, known: set[str]) -> tuple[set[str], dict]:
    def cells(row: SyntaxTreeNode) -> list[str]:
        return [cell.children[0].content for cell in row.children]

    ranked = set()
    published = defaultdict(list)
    heading = ""
    for node in SyntaxTreeNode(report_markdown().parse(body)).children:
        if node.type == "heading":
            heading = node.children[0].content
        elif node.type == "table":
            if len(node.children) < 2:
                continue
            head, rows = node.children
            headers = cells(head.children[0])
            symbol_col = next(
                (i for i, label in enumerate(headers) if _SYMBOL_COLUMN.search(label)), None
            )
            metric_headers = " ".join(label for label in headers if _PRICE_METRIC.search(label))
            context = heading if _TRY.search(metric_headers) else f"{heading} {metric_headers}"
            metrics = [_price_metric(label, context) for label in headers]
            for row in rows.children:
                values = cells(row)
                has_rank = values[0].strip(" `*#.)").isdigit()
                column = symbol_col if symbol_col is not None else int(has_rank)
                if column >= len(values):
                    continue
                ticker = _row_ticker(values[column], known, table_cell=True)
                if not ticker or not (has_rank or ticker in known):
                    continue
                if has_rank:
                    ranked.add(ticker)
                for metric, label, value in zip(metrics, headers, values, strict=True):
                    if metric and (pct := _LEADING_PERCENT.match(value.strip(" `*"))):
                        published[ticker].append((metric, pct[1], label, heading))
        elif node.type == "ordered_list":
            for item in node.children:
                if not item.children or item.children[0].type != "paragraph":
                    continue
                entry = item.children[0].children[0].content
                ticker = _row_ticker(entry, known)
                if not ticker:
                    continue
                ranked.add(ticker)
                entry = entry.replace("*", "").replace("`", "")
                for part in re.split(r";|,(?!\d)|\s+and\s+", entry):
                    match = _PRICE_METRIC.search(part)
                    metric = _price_metric(part, heading)
                    if match and metric:
                        value = part[match.end() :].strip(" :()")
                        value = re.sub(r"^(?:in )?USD\b[ :()]*", "", value, flags=re.I)
                        pct = _LEADING_PERCENT.match(value) or _TRAILING_PERCENT.search(
                            part[: match.start()]
                        )
                        if pct:
                            published[ticker].append((metric, pct[1], part, heading))
    return ranked, published


def _cagr(closes: list[float], days: int) -> float:
    return (closes[-1] / closes[0]) ** (365.25 / days) - 1


def _evidence_window(rows: list[dict], label: str, heading: str) -> dict | None:
    for context in (label, heading):
        dates = re.findall(r"\b\d{4}-\d{2}-\d{2}\b", context)
        if len(dates) >= 2:
            return next(
                (row for row in rows if [row["start"][:10], row["end"][:10]] == dates[:2]), None
            )
        if years := re.search(r"\b(\d+)\s*-?\s*(?:y|yrs?|years?)\b", context, flags=re.I):
            days = int(years[1]) * 365.25
            closest = min(rows, key=lambda row: abs(row["days"] - days), default=None)
            return closest if closest and abs(closest["days"] - days) <= 31 else None
    return max(rows, key=lambda row: row["days"], default=None)


def _audit_published_prices(published: dict, symbols: set[str], evidence: dict) -> dict:
    drawdowns = dict.fromkeys(sorted(symbols), False)
    mismatches = []
    for ticker in drawdowns:
        for metric, pct, label, heading in published.get(ticker, []):
            rate = float(pct.replace("−", "-").replace(",", ".")) / 100
            if metric == "drawdown":
                drawdowns[ticker] = True
            expected = _evidence_window(evidence.get(ticker, []), label, heading)
            # Reports may state the size of a drawdown as a positive percentage.
            reported = -abs(rate) if metric == "drawdown" else rate
            if expected and abs(reported - expected[metric]) > 0.015 + 1e-12:
                mismatches.append(
                    {
                        "symbol": ticker,
                        "metric": metric,
                        "published": rate,
                        "expected": expected[metric],
                        "start": expected["start"],
                        "end": expected["end"],
                    }
                )
    return {"published_drawdown_by_symbol": drawdowns, "published_usd_mismatches": mismatches}


def _audit_prices(
    records: list[dict], payloads: dict, body: str | None, screened: set[str]
) -> tuple[list, dict, dict]:
    usd_paths = defaultdict(list)
    calc_paths = defaultdict(list)
    drawdowns = []
    cagr_rows = []
    price_evidence = defaultdict(list)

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
        elif record["tool"] == "compute_portfolio_compare":
            args, errors = resolve_references(
                {"prices": record.get("args", {}).get("prices")}, payloads
            )
            if not errors and isinstance(prices := args.get("prices"), dict):
                drawdowns.extend(
                    {"closes": closes} for closes in prices.values() if isinstance(closes, list)
                )

    aligned = set()
    benchmarks = set()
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
            if ticker == symbol and ticker != "XU100":
                continue
            is_index = ticker == "XU100" or stats.get("instrument_type") == "index"
            (benchmarks if is_index else aligned).add(ticker)
            if days <= 0 or not fx or len(closes) != len(fx) or min(fx) <= 0 or min(closes) <= 0:
                continue
            usd = [close / rate for close, rate in zip(closes, fx, strict=True)]
            row = {"symbol": ticker, "start": start, "end": end, "cagr": _cagr(usd, days)}
            price_evidence[ticker].append({**row, "days": days, "drawdown": max_drawdown(usd)})
            if is_index:
                continue
            usd_paths[ticker].append(usd)
            for inputs, path in calc_paths[ticker]:
                if path == usd or (record["evidence_id"] in inputs and len(path) == len(usd)):
                    row["calc_cagr"] = _cagr(path, days)
                    usd_paths[ticker].append(path)
            cagr_rows.append(row)

    ranked, published = _published_prices(body or "", screened | aligned | benchmarks)
    checked = {}
    for ticker in sorted(ranked | aligned):
        paths = usd_paths[ticker] or [path for _, path in calc_paths[ticker]]
        checked[ticker] = any(
            args.get("closes") == path
            or (args.get("returns") is not None and args["returns"] == pct_returns(path))
            for path in paths
            for args in drawdowns
        )
    report_symbols = ranked | aligned | benchmarks if body is not None else set()
    return cagr_rows, checked, _audit_published_prices(published, report_symbols, price_evidence)


def _report_citations(markdown: str, citations: list[dict]) -> tuple[str, list[str]]:
    indices = {str(citation.get("index")) for citation in citations}
    for section in _REFERENCES.finditer(markdown):
        entries = re.findall(r"^\s*(?:[-*]\s+)?(?:\[(\d+)\]|(\d+)\.)\s", section[1], re.M)
        indices.update(bracketed or ordered for bracketed, ordered in entries)
    body = _REFERENCES.sub("", markdown)
    unresolved = {
        match[0] for match in _CITATION_RANGE.finditer(body) if set(match.groups()) - indices
    }
    return body, sorted(unresolved)


def _has_tool_sources(record: dict) -> bool:
    payload = record["payload"]
    if payload.get("citation_index") or payload.get("sources") or payload.get("cited"):
        return True
    if record["tool"] == "compose_citations" and payload.get("count"):
        return True
    if isinstance(disclosure := payload.get("disclosure"), dict) and disclosure.get("citation"):
        return True
    return any(
        row.get("citation") or row.get("citation_index")
        for key in ("articles", "items", "pages", "source_revisions")
        for row in payload.get(key) or []
        if isinstance(row, dict)
    )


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
    source_runs = {
        str(source.get("first_run_id") or "") for source in dump.get("session_sources") or []
    }
    has_sources = "" in source_runs or (dump.get("sources_count") or 0) > 0

    scorecards = []
    for run in sorted(dump["runs"], key=lambda run: run.get("session_seq", 0)):
        run_id = run["id"]
        report = reports.get(run_id, {})
        markdown = report.get("body_markdown")
        records = evidence[run_id]
        citations = report.get("citations") or []
        citation_count = len(citations) if report else None
        body, unresolved = _report_citations(markdown or "", citations)
        has_sources = (
            has_sources
            or str(run_id) in source_runs
            or (run.get("sources_count") or 0) > 0
            or (report.get("sources_count") or 0) > 0
            or any(event["kind"] == "source" for event in events[run_id])
            or any(_has_tool_sources(record) for record in records)
        )
        coverage, screened = _screen_coverage(records, body if markdown is not None else None)
        cagrs, drawdowns, published = _audit_prices(
            records, payloads, body if markdown is not None else None, screened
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
                **published,
                "citation_count": citation_count,
                "zero_citations_with_sources": citation_count == 0 and has_sources,
                "unresolved_citation_ranges": unresolved,
                "leaked_evidence_ids": sorted(set(re.findall(r"\[e\d+\]", markdown or ""))),
            }
        )
    return {"session_id": str(dump["session_id"]), "runs": scorecards}


def format_scorecard(result: dict) -> str:
    """Render the run metrics, evidence coverage and report findings."""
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
            "zero_citations_with_sources",
        ):
            value = run[key]
            if key == "elapsed_s" and value is not None:
                value = f"{value:.2f}"
            lines.append(f"  {key} = {value if value is not None else 'unavailable'}")
        screen = run["screen_coverage"]
        published_drawdowns = run["published_drawdown_by_symbol"]
        lines.append(
            f"  Screen coverage (matched / returned) = {screen['matched']} / {screen['returned']}"
        )
        lines.append(f"  Distinct screened tickers = {screen['distinct_screened_tickers']}")
        for label, values in (
            ("Truncated screen captures without follow-up", screen["truncated_without_followup"]),
            (
                "Unmentioned screened names by 3-month volume",
                [
                    f"{symbol} (${volume:g}m/day)"
                    for symbol, volume in screen["unmentioned_by_usd_volume"].items()
                ],
            ),
            ("Unmentioned material screened names", screen["unmentioned_material_tickers"]),
            (
                "Ranked or aligned names with USD drawdown",
                [symbol for symbol, checked in run["drawdown_by_symbol"].items() if checked],
            ),
            (
                "Ranked or aligned names without USD drawdown",
                [symbol for symbol, checked in run["drawdown_by_symbol"].items() if not checked],
            ),
            (
                "Names with USD drawdown published in the report",
                [symbol for symbol, published in published_drawdowns.items() if published],
            ),
            (
                "Names missing published USD drawdown",
                [symbol for symbol, published in published_drawdowns.items() if not published],
            ),
            (
                "Unresolved citation ranges",
                [item.replace("–", "-") for item in run["unresolved_citation_ranges"]],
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
        lines.append(
            "  Published USD figures differing from evidence by more than 1.5 percentage points"
        )
        for row in run["published_usd_mismatches"]:
            metric = "CAGR" if row["metric"] == "cagr" else "max drawdown"
            lines.append(
                f"    {row['symbol']} {metric} ({row['start']} to {row['end']}) = "
                f"{row['published']:.2%} published / {row['expected']:.2%} recomputed"
            )
        if not run["published_usd_mismatches"]:
            lines.append("    none")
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
                            "AND kind IN ('tool_call', 'tool_result', 'source')",
                            params,
                        ).fetchall(),
                        "session_sources": conn.execute(
                            "SELECT source_index, first_run_id FROM qua.session_sources "
                            "WHERE workspace_id = %s AND session_id = %s",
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
