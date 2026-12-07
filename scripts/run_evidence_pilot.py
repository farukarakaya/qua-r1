# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Offline/live evidence-judgment pilot runner for BIST diligence claims.

Compares:
1. A zero-cost source-type rule baseline (always runs offline).
2. Any configured ``qua.yaml`` model profiles (e.g. ``--profiles opencode-go,gpt``) using
   fixed 3-way verdicts: ``supported``, ``contradicted``, ``insufficient_evidence``.

Example usage:
    uv run python scripts/run_evidence_pilot.py
    uv run python scripts/run_evidence_pilot.py --config qua.yaml --env-file .env \\
        --profiles opencode-go,opencode-go-wiki,gpt
    uv run python scripts/run_evidence_pilot.py --config qua.yaml --env-file .env \\
        --profiles gpt --replay-4155
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from trading_r1.providers import get_profile
from trading_r1.providers.usage import metered
from trading_r1.runtime import model_call
from trading_r1.saas.config import load_env_map
from trading_r1.state import credentials
from trading_r1.state.runtime_config import RuntimeConfig, load_runtime_config

Verdict = Literal["supported", "contradicted", "insufficient_evidence", "invalid_output"]
_NON_SUBSTANTIVE_TOOLS = frozenset(
    {"search", "data_market_news", "data_market_news_radar", "data_market_istfin_news"}
)
_SYSTEM_PROMPT = (
    "You are an evidence-verification judge for Turkish equity diligence. "
    "Given a company ticker, target period, diligence claim, and a single source passage, "
    "decide strictly whether the passage supports the claim.\n"
    "Rules:\n"
    "- Return 'supported' ONLY if the passage explicitly states the claimed fact for the matching "
    "company and period.\n"
    "- Return 'contradicted' if the passage explicitly contradicts the claim.\n"
    "- Return 'insufficient_evidence' if the passage is a search listing, covers a different "
    "period, covers an unrelated section of the filing, or omits the claimed detail.\n"
    'Respond ONLY with JSON: {"verdict": "supported"|"contradicted"|"insufficient_evidence", '
    '"reason": "short reason"}.'
)
_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "verdict": {
            "type": "string",
            "enum": ["supported", "contradicted", "insufficient_evidence"],
        },
        "reason": {"type": "string"},
    },
    "required": ["verdict", "reason"],
    "additionalProperties": False,
}


@dataclass(frozen=True)
class Prediction:
    item_id: str
    split: str
    expected: Verdict
    predicted: Verdict
    latency_s: float
    finish_reason: str = ""
    reason: str = ""


def load_fixture(path: Path, *, replay_4155: bool = False) -> list[dict[str, Any]]:
    rows = [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    return [r for r in rows if r.get("replay_4155")] if replay_4155 else rows


def rule_baseline_predict(row: dict[str, Any]) -> Prediction:
    """Source-type baseline: bare search/news tools -> insufficient_evidence, else supported."""
    verdict: Verdict = (
        "insufficient_evidence" if row.get("source_tool") in _NON_SUBSTANTIVE_TOOLS else "supported"
    )
    return Prediction(
        item_id=str(row["id"]),
        split=str(row["split"]),
        expected=row["expected"],
        predicted=verdict,
        latency_s=0.0,
        reason=f"tool={row.get('source_tool')}",
    )


def _parse_verdict(text: str, finish_reason: str | None = None) -> tuple[Verdict, str]:
    if finish_reason == "length":
        return "invalid_output", "truncated (finish_reason=length)"
    raw = (text or "").strip()
    if not raw:
        return "invalid_output", f"empty_output (finish_reason={finish_reason or 'unknown'})"
    # Strip optional markdown code fence around JSON without accepting partial/truncated text.
    if raw.startswith("```"):
        lines = raw.splitlines()
        if len(lines) >= 3 and lines[-1].strip() == "```":
            raw = "\n".join(lines[1:-1]).strip()
        else:
            return "invalid_output", f"unclosed_fence (finish_reason={finish_reason or 'unknown'})"
    try:
        obj = json.loads(raw)
    except Exception:  # noqa: BLE001
        return "invalid_output", f"malformed_json (finish_reason={finish_reason or 'unknown'})"
    if not isinstance(obj, dict):
        return "invalid_output", "non_object_json"
    v = str(obj.get("verdict") or "").strip().lower()
    if v not in ("supported", "contradicted", "insufficient_evidence"):
        return "invalid_output", f"invalid_verdict={v!r}"
    return v, str(obj.get("reason") or "")[:160]  # type: ignore[return-value]


async def evaluate_profile(
    profile_name: str,
    rows: list[dict[str, Any]],
    *,
    env: dict[str, str],
    config: RuntimeConfig,
    concurrency: int = 4,
) -> tuple[list[Prediction], dict[str, dict[str, int]]]:
    sem = asyncio.Semaphore(concurrency)
    with credentials.scoped(env):
        profile = get_profile(profile_name, env=env)

        async def _one(row: dict[str, Any]) -> Prediction:
            user_prompt = (
                f"Ticker: {row['ticker']}\n"
                f"Target period: {row['period']}\n"
                f"Source tool: {row['source_tool']} ({row['evidence_id']})\n"
                f"Claim: {row['claim']}\n\n"
                f"Passage:\n{row['passage']}"
            )
            async with sem:
                started = time.monotonic()
                done = await model_call.completion(
                    config,
                    profile,
                    [
                        {"role": "system", "content": _SYSTEM_PROMPT},
                        {"role": "user", "content": user_prompt},
                    ],
                    max_tokens=1024,
                    response_schema=_RESPONSE_SCHEMA,
                )
                elapsed = round(time.monotonic() - started, 2)
            verdict, reason = _parse_verdict(done.text, done.finish_reason)
            return Prediction(
                item_id=str(row["id"]),
                split=str(row["split"]),
                expected=row["expected"],
                predicted=verdict,
                latency_s=elapsed,
                finish_reason=str(done.finish_reason or ""),
                reason=reason,
            )

        with metered() as usage:
            preds = list(await asyncio.gather(*(_one(r) for r in rows)))
    return preds, dict(usage)


def summarize(
    name: str, preds: list[Prediction], usage: dict[str, dict[str, int]] | None = None
) -> str:
    total = len(preds)
    correct = sum(1 for p in preds if p.predicted == p.expected)
    dev = [p for p in preds if p.split == "dev"]
    hold = [p for p in preds if p.split == "holdout"]
    dev_acc = (sum(1 for p in dev if p.predicted == p.expected) / len(dev)) if dev else 0.0
    hold_acc = (sum(1 for p in hold if p.predicted == p.expected) / len(hold)) if hold else 0.0

    # Key pilot metrics:
    # - false_resolutions: non-supported examples erroneously marked 'supported'
    # - missed_findings: supported examples not marked 'supported'
    # - correct_abstentions: insufficient_evidence examples correctly marked 'insufficient_evidence'
    non_supported = [p for p in preds if p.expected != "supported"]
    false_res = sum(1 for p in non_supported if p.predicted == "supported")
    supported = [p for p in preds if p.expected == "supported"]
    missed = sum(1 for p in supported if p.predicted != "supported")
    insuff = [p for p in preds if p.expected == "insufficient_evidence"]
    abstain_ok = sum(1 for p in insuff if p.predicted == "insufficient_evidence")
    invalid_cnt = sum(1 for p in preds if p.predicted == "invalid_output")
    avg_lat = (sum(p.latency_s for p in preds) / total) if total else 0.0
    toks = sum(
        int(u.get("prompt", 0)) + int(u.get("completion", 0)) for u in (usage or {}).values()
    )

    lines = [
        f"=== {name} ===",
        f"Accuracy: {correct}/{total} ({100 * correct / max(1, total):.1f}%) "
        f"| dev={100 * dev_acc:.1f}% | holdout={100 * hold_acc:.1f}%",
        f"False resolutions (unsupported -> supported): {false_res}/{len(non_supported)}",
        f"Missed findings (supported -> other):         {missed}/{len(supported)}",
        f"Correct abstentions (insufficient -> same):   {abstain_ok}/{len(insuff)}",
        f"Invalid/empty outputs:                        {invalid_cnt}/{total}",
        f"Avg latency: {avg_lat:.2f}s | Total tokens: {toks}",
    ]
    mismatches = [p for p in preds if p.predicted != p.expected]
    if mismatches:
        lines.append("Disagreements:")
        for m in mismatches[:10]:
            fr = f" finish={m.finish_reason}" if m.finish_reason else ""
            lines.append(
                f"  - {m.item_id} ({m.split}): expected={m.expected} predicted={m.predicted}{fr}"
            )
    return "\n".join(lines)


async def _main() -> None:
    ap = argparse.ArgumentParser(description="Run the BIST evidence-judgment pilot.")
    ap.add_argument(
        "--fixture",
        type=Path,
        default=Path("scripts/pilot_evidence_claims.jsonl"),
        help="Path to the labeled JSONL fixture.",
    )
    ap.add_argument("--config", type=Path, default=None, help="Path to qua.yaml.")
    ap.add_argument("--env-file", type=Path, default=None, help="Path to .env file.")
    ap.add_argument(
        "--profiles",
        default="",
        help="Comma-separated model profiles from qua.yaml to benchmark.",
    )
    ap.add_argument(
        "--replay-4155",
        action="store_true",
        help="Run only the Step 4 session 4155f877 acceptance replay subset.",
    )
    args = ap.parse_args()

    rows = load_fixture(args.fixture, replay_4155=args.replay_4155)
    print(f"Loaded {len(rows)} examples from {args.fixture}")

    rule_preds = [rule_baseline_predict(r) for r in rows]
    print("\n" + summarize("source-type-rule", rule_preds))

    profile_names = [p.strip() for p in args.profiles.split(",") if p.strip()]
    if not profile_names:
        return

    env = load_env_map(env_file=args.env_file, config_file=args.config)
    config = load_runtime_config(env=env)
    for name in profile_names:
        preds, usage = await evaluate_profile(name, rows, env=env, config=config)
        print("\n" + summarize(name, preds, usage))


if __name__ == "__main__":
    asyncio.run(_main())
