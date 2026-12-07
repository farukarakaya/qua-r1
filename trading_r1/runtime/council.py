# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Shared-evidence LLM council: anonymized multi-model critique and evidence-first synthesis.

Runs after the primary research loop finishes its draft report:
1. Build a bounded shared evidence pack from the current turn's EvidenceRecords and citations.
2. Fan out parallel critique calls to configured reviewer profiles using ``model_call.completion``.
3. Anonymize successful critiques (Reviewer A, Reviewer B, ...) and ask the chairman profile to
   synthesize the final report using evidence-first arbitration.

Kept inside ``runtime/`` with no imports from ``tools/``.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from itertools import zip_longest
from typing import Any, Literal

from trading_r1.contract import events
from trading_r1.providers import ModelProfile
from trading_r1.runtime import model_call
from trading_r1.runtime.evidence import EvidenceRecord
from trading_r1.runtime.ranking_gate import supports_check
from trading_r1.runtime.run_state import EventCallback
from trading_r1.state.runtime_config import CouncilConfig, RuntimeConfig

_LOG = logging.getLogger(__name__)

_REVIEWER_SYSTEM = (
    "You are an independent quantitative research reviewer on a multi-model council. "
    "You receive a user question, an analyst's draft report, and the shared evidence pack "
    "(tool records and numbered sources) from that research run.\n\n"
    "Your job is to stress-test the draft strictly against the shared evidence:\n"
    "1. Verify claims, numbers, and rankings against the evidence records. Call out any "
    "unsupported claim, misread figure, or contradiction.\n"
    "2. Identify blind spots and unverified red flags (for example: missing audit opinions or "
    "footnote checks, narrow screen filters, peak-cycle multiples, rankings anchored on "
    "sell-side target prices instead of fundamentals and explicit scenarios, or overlooked "
    "candidates already present in the evidence).\n"
    "3. Provide your independent assessment and ranking grounded only in the shared evidence. "
    "Do not invent facts or figures outside the evidence pack. Preserve existing [N] citation "
    "numbers when referencing numbered sources.\n"
    "4. If a top-ranked candidate has an unchecked material diligence gap (such as a missing "
    "audit opinion or footnote check, unverified related-party or legal/customs dispute, "
    "conflicting balance-sheet figure, or missing company dossier), end with a short "
    "'## Follow-Up Checks' section listing at most 3 concrete bullet items specifying the exact "
    "ticker, ISO reporting period, and filing or data lookup needed (TICKER: YYYY-MM-DD topic). "
    "Omit that section if no material check is "
    "missing.\n"
    "Be concise, direct, and structured."
)

_CHAIRMAN_SYSTEM = (
    "You are the chairman synthesizing a final research report from an analyst's draft, "
    "shared evidence records, and anonymized independent critiques from council reviewers.\n\n"
    "Arbitration rules:\n"
    "1. Evidence-first: a verified finding from primary records or filings always outweighs an "
    "ungrounded claim, regardless of reviewer majority.\n"
    "2. Do not invent facts, numbers, or citations not present in the draft or shared evidence. "
    "Preserve valid [N] citation markers from the shared source index.\n"
    "3. Where reviewers identify unverified checks or genuine analytical disagreement, state "
    "those gaps and tradeoffs plainly rather than hiding them. Do not anchor rankings on "
    "sell-side/broker target upside; treat broker targets only as a secondary reference with "
    "coverage count and staleness caveats. Keep companies that passed all required checks "
    "separate from companies worth investigating with a known concern or unresolved check; "
    "'no companies passed' is a valid result.\n"
    "4. Write the final report in Markdown in the same language as the user's question, without "
    "exposing internal reviewer labels or meta-commentary about the council process unless "
    "noting a genuine analytical tradeoff."
)


class CouncilError(RuntimeError):
    """Raised when the council cannot meet its minimum reviewer or chairman requirement."""


@dataclass(frozen=True)
class CouncilSpec:
    """Resolved model profiles and limits for one council run."""

    reviewers: tuple[ModelProfile, ...]
    chairman: ModelProfile
    config: CouncilConfig


@dataclass(frozen=True)
class FollowUpOutcome:
    """Verified status of one follow-up diligence check requested by reviewers."""

    check: str
    status: Literal["resolved", "unresolved"]
    evidence_id: str | None = None
    passage: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "check": self.check,
            "status": self.status,
            "evidence_id": self.evidence_id,
            "passage": self.passage,
        }


@dataclass(frozen=True)
class VerificationPassResult:
    """Return value of the bounded ``council_verify`` pass."""

    summary: str
    evidence_ids: tuple[str, ...]
    outcomes: tuple[FollowUpOutcome, ...]


@dataclass(frozen=True)
class CouncilResult:
    """Synthesized report and diagnostics from one council pass."""

    text: str
    reviews: tuple[tuple[str, str], ...]
    reviewer_models: tuple[str, ...]
    chairman_model: str
    failed_reviewers: tuple[str, ...] = ()
    follow_up_checks: tuple[str, ...] = ()
    follow_up_outcomes: tuple[FollowUpOutcome, ...] = ()
    verification_status: str = "not_requested"
    verified_evidence_ids: tuple[str, ...] = ()


_CHECK_OUTCOME_RE = re.compile(
    r"(?im)^\s*(?:[-*]\s*)?(?:\*\*)?CHECK\s+(\d+)\s*:(?:\*\*)?\s*"
    r"(resolved|unresolved)\s*\|\s*evidence\s*=\s*([A-Za-z0-9_-]+)\s*\|\s*passage\s*=\s*(.+?)\s*$"
)


def parse_follow_up_outcomes(
    checks: Sequence[str],
    verifier_text: str,
    *,
    allowed_evidence_ids: set[str],
    records: Mapping[str, EvidenceRecord],
) -> tuple[FollowUpOutcome, ...]:
    """Validate per-check verifier outcomes against substantive retrieved evidence.

    A check counts as ``resolved`` only when it cites an ``evidence_id`` touched during
    verification whose backing tool is substantive (not a bare search/headline listing)
    and supplies a non-empty passage answering the check.
    """
    parsed_by_idx: dict[int, tuple[str, str, str]] = {}
    for match in _CHECK_OUTCOME_RE.finditer(verifier_text or ""):
        idx = int(match.group(1))
        status_raw = match.group(2).lower()
        eid_raw = match.group(3).strip()
        passage = " ".join(match.group(4).split())[:320]
        if idx not in parsed_by_idx:
            parsed_by_idx[idx] = (status_raw, eid_raw, passage)

    outcomes: list[FollowUpOutcome] = []
    for idx, check in enumerate(checks, start=1):
        entry = parsed_by_idx.get(idx)
        if entry is None:
            outcomes.append(FollowUpOutcome(check=check, status="unresolved"))
            continue
        status_raw, eid_raw, passage = entry
        eid = eid_raw if re.fullmatch(r"e\d+", eid_raw) else None
        record = records.get(eid) if eid and eid in allowed_evidence_ids else None
        subject, _ = _split_subject(check)
        dates = set(re.findall(r"\b\d{4}-\d{2}-\d{2}\b", check))
        if (
            status_raw == "resolved"
            and len(dates) <= 1
            and supports_check(record, subject or "", next(iter(dates), ""), passage, check)
        ):
            outcomes.append(
                FollowUpOutcome(
                    check=check,
                    status="resolved",
                    evidence_id=eid,
                    passage=passage,
                )
            )
        else:
            outcomes.append(
                FollowUpOutcome(
                    check=check,
                    status="unresolved",
                    evidence_id=eid if eid in allowed_evidence_ids else None,
                    passage="" if status_raw == "resolved" else passage,
                )
            )
    return tuple(outcomes)


def aggregate_verification_status(
    checks: Sequence[str],
    outcomes: Sequence[FollowUpOutcome],
) -> str:
    """Compute honest run-level verification status from per-check outcomes."""
    if not checks:
        return "not_requested"
    resolved = sum(1 for o in outcomes if o.status == "resolved")
    if resolved == 0:
        return "unresolved"
    if resolved == len(checks):
        return "verified"
    return "partial"


_CITATION_RE = re.compile(r"\[(\d+)\]")
_EVIDENCE_ID_RE = re.compile(r"\be\d+\b")
_FOLLOW_UP_HEADING_RE = re.compile(r"(?im)^#{1,4}\s*follow[- ]up\s+checks\b[^\n]*$")
_NEXT_HEADING_RE = re.compile(r"(?m)^#{1,4}\s+\S")
_BULLET_RE = re.compile(r"^\s*(?:[-*]|\d+[.)])\s+(.+?)\s*$")
_EMPTY_CHECK_RE = re.compile(r"^(?:none|n/a|no\s+follow[- ]up|no\s+additional)\.?\s*$", re.I)
# Split a leading label from its detail without breaking exchange prefixes like "XIST:MAVI".
_LABEL_SPLIT_RE = re.compile(
    r"^(?:(?:\*\*|__)(?P<bold_colon>[^*_]+?):(?:\*\*|__)\s+|"
    r"(?:\*\*|__)(?P<bold>[^*_]+?)(?:\*\*|__)\s*(?::\s*|(?:—|–|-)\s+)|"
    r"(?P<plain>[^:\n—–-]+?)(?::\s+|\s+(?:—|–|-)\s+))(?P<detail>.+)$"
)
_SINGLE_TICKER_RE = re.compile(r"^(?:XIST:)?([A-Z0-9]{2,10})(?:\.IS)?$")
_PER_PART_LIMIT = 400


def _split_subject(item: str) -> tuple[str | None, str]:
    """Extract a single ticker subject when the complete leading label identifies one ticker.

    Multi-company labels such as ``**XIST:MAVI ve XIST:TCELL**`` return ``(None, item)`` so
    they are preserved intact and never merged under an exchange prefix.
    """
    match = _LABEL_SPLIT_RE.match(item)
    if not match:
        return None, item
    raw_label = (
        (match.group("bold_colon") or match.group("bold") or match.group("plain") or "")
        .strip()
        .rstrip(":")
        .strip()
    )
    detail = match.group("detail").strip()
    ticker_match = _SINGLE_TICKER_RE.match(raw_label)
    if not ticker_match or not detail:
        return None, item
    subject = ticker_match.group(1).upper()
    if subject == "XIST":
        return None, item
    return subject, detail


def extract_follow_up_checks(
    reviews: Sequence[tuple[str, str]],
    *,
    max_checks: int = 5,
) -> tuple[str, ...]:
    """Extract concrete follow-up checks from council reviewers.

    Interleaves across reviewers round-robin and merges overlapping checks for the same
    leading ticker subject before applying ``max_checks``.
    """
    per_reviewer: list[list[str]] = []
    for _label, body in reviews:
        match = _FOLLOW_UP_HEADING_RE.search(body)
        if not match:
            continue
        tail = body[match.end() :]
        nxt = _NEXT_HEADING_RE.search(tail)
        section = tail[: nxt.start()] if nxt else tail
        items: list[str] = []
        for raw_line in section.splitlines():
            m = _BULLET_RE.match(raw_line)
            if not m:
                continue
            item = " ".join(m.group(1).split())
            if item and not _EMPTY_CHECK_RE.match(item):
                items.append(item)
        if items:
            per_reviewer.append(items)

    # Interleave across reviewers so one reviewer cannot crowd out another's top check.
    interleaved = [
        item for group in zip_longest(*per_reviewer) for item in group if item is not None
    ]

    slots: list[tuple[str | None, list[str]]] = []
    by_subject: dict[str, int] = {}
    seen_exact: set[str] = set()
    for item in interleaved:
        exact_key = item.lower()
        if exact_key in seen_exact:
            continue
        seen_exact.add(exact_key)
        subject, detail = _split_subject(item)
        if subject is not None and subject in by_subject:
            idx = by_subject[subject]
            existing = slots[idx][1]
            if detail.lower() not in {part.lower() for part in existing}:
                existing.append(detail)
            continue
        if len(slots) >= max_checks:
            continue
        if subject is not None:
            by_subject[subject] = len(slots)
            slots.append((subject, [detail]))
        else:
            slots.append((None, [item]))

    rendered: list[str] = []
    for subject, parts in slots:
        if subject is not None:
            bounded_parts = [part[:_PER_PART_LIMIT] for part in parts]
            rendered.append(f"{subject}: " + "; ".join(bounded_parts))
        else:
            rendered.append(parts[0][:_PER_PART_LIMIT])
    return tuple(rendered)


def _reviewer_label(index: int) -> str:
    if index < 26:
        return f"Reviewer {chr(ord('A') + index)}"
    return f"Reviewer {index + 1}"


def _truncate_text(text: str, limit: int, marker: str) -> tuple[str, bool]:
    if limit <= 0:
        return "", bool(text)
    if len(text) <= limit:
        return text, False
    if limit <= len(marker):
        return marker[:limit], True
    return text[: limit - len(marker)].rstrip() + marker, True


def _format_citation_line(item: dict[str, Any]) -> str:
    idx = item.get("index")
    title = str(item.get("title") or "").strip()
    url = str(item.get("url") or "").strip()
    record = item.get("record")
    suffix = f" (record {record})" if record else ""
    if title and url:
        return f"[{idx}] {title} - {url}{suffix}"
    if url:
        return f"[{idx}] {url}{suffix}"
    if title:
        return f"[{idx}] {title}{suffix}"
    return ""


def _format_citations(
    citations: Sequence[dict[str, Any]],
    *,
    cited_indices: set[int],
    char_budget: int,
) -> tuple[str, set[str]]:
    """Format the source index within ``char_budget``, prioritizing cited sources first.
    Returns ``(formatted_block, linked_record_ids)``."""
    if not citations:
        return "(none)", set()

    cited: list[dict[str, Any]] = []
    uncited: list[dict[str, Any]] = []
    for item in citations:
        try:
            idx = int(item.get("index"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            idx = -1
        if idx in cited_indices:
            cited.append(item)
        else:
            uncited.append(item)

    linked_records = {str(item["record"]) for item in cited if item.get("record")}
    ordered = [*cited, *uncited]
    lines: list[str] = []
    used = 0
    note_reserve = 72
    effective_budget = max(0, char_budget - note_reserve)
    for item in ordered:
        line = _format_citation_line(item)
        if not line:
            continue
        if len(line) > 220:
            line = line[:217].rstrip() + "..."
        extra = len(line) + (1 if lines else 0)
        if used + extra > effective_budget:
            break
        lines.append(line)
        used += extra

    omitted = len(ordered) - len(lines)
    if omitted > 0:
        lines.append(f"... ({omitted} additional sources omitted due to character budget)")
    return ("\n".join(lines) if lines else "(none)"), linked_records


def _format_record(record: EvidenceRecord, *, output_limit: int) -> tuple[str, bool]:
    prov = ", ".join(f"{k}={v}" for k, v in record.provenance.items())
    header = f"### {record.id}: {record.call}"
    if prov:
        header += f"\nProvenance: {prov}"
    body = (record.output or "").strip()
    body, truncated = _truncate_text(body, output_limit, "\n[... record truncated ...]")
    return (f"{header}\n{body}" if body else header), truncated


def build_evidence_pack(
    question: str,
    draft: str,
    records: Sequence[EvidenceRecord],
    citations: Sequence[dict[str, Any]],
    *,
    max_chars: int = 80_000,
    extra_priority_ids: set[str] | None = None,
) -> str:
    """Build a bounded shared evidence pack for council reviewers and the chairman.

    Enforces ``len(result) <= max_chars`` across the entire pack while reserving room for
    evidence records and prioritizing sources cited in the draft, newly verified records, and
    their linked records.
    """
    q_text, _ = _truncate_text(
        question.strip(), max(200, max_chars // 10), "\n[... question truncated ...]"
    )
    draft_text, _ = _truncate_text(
        draft.strip(), max(400, max_chars // 2), "\n[... draft truncated ...]"
    )
    cited_indices = {int(m) for m in _CITATION_RE.findall(draft)}
    source_budget = min(12_000, max(300, max_chars // 5))
    sources_block, linked_records = _format_citations(
        citations,
        cited_indices=cited_indices,
        char_budget=source_budget,
    )
    draft_record_ids = set(_EVIDENCE_ID_RE.findall(draft))
    verified_ids = set(extra_priority_ids or ())
    priority_ids = linked_records | draft_record_ids

    preamble = "\n\n".join(
        [
            f"## Question\n{q_text}",
            f"## Analyst Draft Report\n{draft_text}",
            f"## Shared Source Index\n{sources_block}",
        ]
    )
    section_head = "\n\n## Shared Evidence Records\n"
    if not records:
        pack = f"{preamble}{section_head}(none)"
        return pack[:max_chars]

    # Put newly verified records first, then records linked to cited sources or the draft.
    prioritized = [
        *[r for r in records if r.id in verified_ids],
        *[r for r in records if r.id not in verified_ids and r.id in priority_ids],
        *[r for r in records if r.id not in verified_ids and r.id not in priority_ids],
    ]
    coverage_reserve = 120
    remaining = max_chars - len(preamble) - len(section_head) - coverage_reserve
    if remaining <= 0:
        footer = f"Evidence records included: 0/{len(records)} (omitted due to character budget)."
        pack = f"{preamble}{section_head}{footer}"
        return pack[:max_chars]

    per_record_cap = max(200, min(6_000, (remaining // max(1, len(prioritized))) - 180))
    rendered: list[str] = []
    used = 0
    truncated_count = 0
    for rec in prioritized:
        chunk, was_truncated = _format_record(rec, output_limit=per_record_cap)
        sep = 2 if rendered else 0
        if used + sep + len(chunk) > remaining:
            # Fit a shorter version of a high-priority record if nothing has been added yet.
            if not rendered and remaining > 240:
                shorter_cap = max(80, remaining - 200)
                chunk, was_truncated = _format_record(rec, output_limit=shorter_cap)
                if len(chunk) <= remaining:
                    rendered.append(chunk)
                    used += len(chunk)
                    if was_truncated:
                        truncated_count += 1
            break
        rendered.append(chunk)
        used += sep + len(chunk)
        if was_truncated:
            truncated_count += 1

    omitted = len(prioritized) - len(rendered)
    coverage = (
        f"Evidence records included: {len(rendered)}/{len(prioritized)}"
        f" ({truncated_count} truncated, {omitted} omitted due to character budget)."
    )
    body = "\n\n".join(rendered)
    pack = (
        f"{preamble}{section_head}{coverage}\n\n{body}"
        if body
        else f"{preamble}{section_head}{coverage}"
    )
    if len(pack) > max_chars:
        pack, _ = _truncate_text(pack, max_chars, "\n[... truncated ...]")
    return pack


async def _call_reviewer(
    profile: ModelProfile,
    evidence_pack: str,
    *,
    config: RuntimeConfig,
    max_tokens: int,
    client: Any | None,
) -> str:
    done = await model_call.completion(
        config,
        profile,
        [
            {"role": "system", "content": _REVIEWER_SYSTEM},
            {"role": "user", "content": evidence_pack},
        ],
        client=client,
        max_tokens=max_tokens,
    )
    text = (done.text or "").strip()
    if not text:
        raise CouncilError(f"Reviewer {profile.name} returned an empty response.")
    return text


VerifyGapsCallback = Callable[[tuple[str, ...]], Awaitable[VerificationPassResult]]


async def run_council(
    question: str,
    draft: str,
    records: Sequence[EvidenceRecord],
    citations: Sequence[dict[str, Any]],
    *,
    spec: CouncilSpec,
    config: RuntimeConfig,
    client: Any | None = None,
    on_event: EventCallback | None = None,
    ranking_guidance: str = "",
    verify_gaps: VerifyGapsCallback | None = None,
    records_snapshot: Callable[[], Sequence[EvidenceRecord]] | None = None,
    citations_snapshot: Callable[[], Sequence[dict[str, Any]]] | None = None,
) -> CouncilResult:
    """Run parallel reviewer critiques and chairman synthesis on the shared evidence pack."""
    if not spec.reviewers:
        raise CouncilError("Council requires at least one reviewer profile.")

    evidence_pack = build_evidence_pack(
        question,
        draft,
        records,
        citations,
        max_chars=spec.config.max_evidence_chars,
    )

    async with asyncio.timeout(spec.config.timeout_s):
        if on_event is not None:
            events.send(on_event, events.Phase(label="council_review"))
        tasks = [
            _call_reviewer(
                reviewer,
                evidence_pack,
                config=config,
                max_tokens=spec.config.reviewer_max_tokens,
                client=client,
            )
            for reviewer in spec.reviewers
        ]
        raw_results = await asyncio.gather(*tasks, return_exceptions=True)

        reviews: list[tuple[str, str]] = []
        reviewer_models: list[str] = []
        failed_reviewers: list[str] = []
        for reviewer, outcome in zip(spec.reviewers, raw_results, strict=True):
            if isinstance(outcome, BaseException):
                if isinstance(outcome, asyncio.CancelledError):
                    raise outcome
                _LOG.warning(
                    "Council reviewer %s (%s) failed: %s",
                    reviewer.name,
                    reviewer.model,
                    type(outcome).__name__,
                )
                failed_reviewers.append(reviewer.name)
                continue
            label = _reviewer_label(len(reviews))
            reviews.append((label, outcome))
            reviewer_models.append(reviewer.model)

        if len(reviews) < spec.config.min_reviewers:
            raise CouncilError(
                f"Council review completed {len(reviews)}/{len(spec.reviewers)} reviewers "
                f"(minimum required: {spec.config.min_reviewers})."
            )

        follow_up_checks = extract_follow_up_checks(reviews)
        verified_evidence_ids: tuple[str, ...] = ()
        follow_up_outcomes: tuple[FollowUpOutcome, ...] = tuple(
            FollowUpOutcome(check=c, status="unresolved") for c in follow_up_checks
        )
        touched_ids: tuple[str, ...] = ()
        if follow_up_checks and verify_gaps is not None and spec.config.max_verify_rounds > 0:
            if on_event is not None:
                events.send(on_event, events.Phase(label="council_verify"))
            try:
                vpass = await verify_gaps(follow_up_checks)
                touched_ids = vpass.evidence_ids
                if vpass.outcomes:
                    follow_up_outcomes = vpass.outcomes
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 (best-effort verification; synthesis still runs)
                _LOG.warning(
                    "Council verification pass failed (%s); continuing to synthesis.",
                    type(exc).__name__,
                )
            verified_evidence_ids = tuple(
                dict.fromkeys(
                    o.evidence_id
                    for o in follow_up_outcomes
                    if o.status == "resolved" and o.evidence_id
                )
            )
            priority_verify_ids = set(touched_ids) | set(verified_evidence_ids)
            if priority_verify_ids:
                latest_records = records_snapshot() if records_snapshot is not None else records
                latest_citations = (
                    citations_snapshot() if citations_snapshot is not None else citations
                )
                evidence_pack = build_evidence_pack(
                    question,
                    draft,
                    latest_records,
                    latest_citations,
                    max_chars=spec.config.max_evidence_chars,
                    extra_priority_ids=priority_verify_ids,
                )

        verification_status = aggregate_verification_status(follow_up_checks, follow_up_outcomes)

        if on_event is not None:
            events.send(on_event, events.Phase(label="council_synthesis"))
        critique_block = "\n\n".join(f"### {label}\n{body}" for label, body in reviews)
        resolved_outcomes = [o for o in follow_up_outcomes if o.status == "resolved"]
        unresolved_outcomes = [o for o in follow_up_outcomes if o.status != "resolved"]
        verify_sections: list[str] = []
        if resolved_outcomes:
            lines = [
                f"- {o.check} -> RESOLVED ({o.evidence_id}): {o.passage}" for o in resolved_outcomes
            ]
            verify_sections.append("## Follow-Up Verification Findings\n" + "\n".join(lines))
        if unresolved_outcomes:
            lines = [f"- {o.check}" for o in unresolved_outcomes]
            verify_sections.append(
                "## Unresolved Follow-Up Checks\n"
                "The following requested checks remain UNRESOLVED (no supporting primary filing "
                "or substantive passage was verified). Treat them as unverified:\n"
                + "\n".join(lines)
            )
        verify_block = ("\n\n" + "\n\n".join(verify_sections)) if verify_sections else ""
        chairman_prompt = (
            f"{evidence_pack}{verify_block}\n\n"
            f"## Anonymized Council Critiques\n{critique_block}\n\n"
            "Synthesize the final report now, applying evidence-first arbitration."
        )
        done = await model_call.completion(
            config,
            spec.chairman,
            [
                {"role": "system", "content": _CHAIRMAN_SYSTEM + "\n" + ranking_guidance},
                {"role": "user", "content": chairman_prompt},
            ],
            client=client,
            max_tokens=spec.config.chairman_max_tokens,
        )
        if done.finish_reason == "length":
            raise CouncilError(
                f"Chairman {spec.chairman.name} response was truncated (finish_reason=length)."
            )
        synthesized = (done.text or "").strip()
        if not synthesized:
            raise CouncilError(f"Chairman {spec.chairman.name} returned an empty response.")

    return CouncilResult(
        text=synthesized,
        reviews=tuple(reviews),
        reviewer_models=tuple(reviewer_models),
        chairman_model=spec.chairman.model,
        failed_reviewers=tuple(failed_reviewers),
        follow_up_checks=follow_up_checks,
        follow_up_outcomes=follow_up_outcomes,
        verification_status=verification_status,
        verified_evidence_ids=verified_evidence_ids,
    )
