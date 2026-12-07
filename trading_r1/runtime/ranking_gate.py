# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Enforceable pre-committed ranking contract and per-company qualification gate.

A ranking run commits its screening buckets, promotion rules, required diligence checks, and
comparable shareholder-return basis before opening dossiers. At final report assembly (covering
council-on, council-off, and timeout fallback alike), :func:`evaluate_ranking_gate` verifies every
``passed`` check against :class:`~trading_r1.runtime.evidence.EvidenceStore` and classifies each
candidate into ``passed``, ``material_concern``, or ``unresolved``.

Kept inside ``runtime/`` with no imports from ``tools/``.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from trading_r1.runtime.evidence import EvidenceRecord, EvidenceStore

Short = Annotated[str, Field(max_length=320)]
EvidenceID = Annotated[str, Field(pattern=r"^e\d+$")]
CheckStatus = Literal["passed", "material_concern", "unresolved"]


class ReturnSpec(BaseModel):
    """Comparable shareholder-return basis shared across all finalists."""

    model_config = ConfigDict(extra="forbid")

    horizon: Short = "12m"
    currency: Short = "USD"
    quote_date: Short = ""
    fx_assumption: Short = ""
    dividend_treatment: Short = "price_return_plus_cash_dividends_separately"
    equity_bridge_rule: Short = "EV multiples must subtract exit net debt to reach equity value"


class CheckOutcome(BaseModel):
    """One evidence-backed diligence check result for a single company."""

    model_config = ConfigDict(extra="forbid")

    check: Short
    outcome: CheckStatus
    filing: Short = ""
    period: Short = ""
    evidence_id: EvidenceID | None = None
    passage: Short = ""
    note: Short = ""


class CandidateQualification(BaseModel):
    """Per-company check ledger evaluated by the qualification gate."""

    model_config = ConfigDict(extra="forbid")

    ticker: Short
    checks: list[CheckOutcome] = Field(default_factory=list, max_length=16)


class RankingContract(BaseModel):
    """Pre-committed screening promotion rules and per-company qualification outcomes."""

    model_config = ConfigDict(extra="forbid")

    buckets: list[Short] = Field(default_factory=list, max_length=8)
    tie_breaker: Short = "ticker_asc"
    overlap_handling: Short = "first_bucket_wins"
    diligence_budget: int = Field(8, ge=1, le=32)
    required_checks: list[Short] = Field(default_factory=list, max_length=12)
    return_spec: ReturnSpec = Field(default_factory=ReturnSpec)
    promoted_tickers: list[Short] = Field(default_factory=list, max_length=32)
    candidates: list[CandidateQualification] = Field(default_factory=list, max_length=32)


def _norm_ticker(raw: str) -> str:
    return raw.strip().upper().replace("XIST:", "").replace(".IS", "")


# Known filing topics can be checked against the source section in either filing language.
_FILING_TOPICS = (
    ("audit", "opinion", "denetçi", "denetim", "görüş"),
    ("related party", "related parties", "ilişkili taraf"),
    ("contingenc", "dispute", "lawsuit", "customs", "litigation", "dava", "gümrük", "koşullu"),
    ("cash flow", "nakit ak", "nakit hareket"),
)


def _topic_text(value: str) -> str:
    return value.casefold().replace("i\u0307", "i").replace("_", " ").replace("-", " ")


def is_filing_check(check: str) -> bool:
    topic = _topic_text(check)
    return any(term in topic for terms in _FILING_TOPICS for term in terms) or any(
        term in topic
        for term in (
            "filing",
            "footnote",
            "disclosure",
            "audit",
            "kap",
            "dipnot",
            "bildirim",
            "financial report",
            "finansal rapor",
        )
    )


def supports_filing_passage(
    record: EvidenceRecord | None, ticker: str, period: str, passage: str, check: str
) -> bool:
    """Bind a verbatim excerpt to a company and reporting period in a primary record."""
    quote = " ".join(passage.split())
    if record is None or not ticker or len(quote) < 8:
        return False
    try:
        day = dt.date.fromisoformat(period)
    except ValueError:
        return False
    topic = _topic_text(check)
    expected_topics = [terms for terms in _FILING_TOPICS if any(t in topic for t in terms)]

    def matches(excerpt: str) -> bool:
        text = _topic_text(excerpt)
        return quote in " ".join(excerpt.split()) and all(
            any(t in text for t in terms) for terms in expected_topics
        )

    payload = record.payload
    if record.tool == "data_market_istfin_filing_passage":
        return (
            _norm_ticker(payload.get("symbol", "")) == ticker
            and payload.get("period") == period
            and any(
                m.get("period_matched") is True and matches(m.get("passage", ""))
                for m in payload.get("matches", [])
            )
        )
    if record.tool == "data_market_istfin_disclosure":
        filing = payload.get("disclosure", {})
        symbols = {_norm_ticker(s) for s in filing.get("symbols", [])}
        parts = [b.get("value") for b in filing.get("content", [])]
        if ticker not in symbols:
            return False
    elif record.tool == "data_market_bist" and record.args.get("dataset") == "disclosure":
        parts = [row.get("text") for row in payload.get("rows", [])]
        parts = [t for t in parts if t and re.search(rf"\b{re.escape(ticker)}\b", t, re.I)]
    else:
        return False
    # Publication dates can be months after the accounting period. Require its date in
    # the quoted excerpt for disclosures without structured reporting-period metadata.
    months = [
        "Ocak",
        "Şubat",
        "Mart",
        "Nisan",
        "Mayıs",
        "Haziran",
        "Temmuz",
        "Ağustos",
        "Eylül",
        "Ekim",
        "Kasım",
        "Aralık",
    ]
    dates = (period, day.strftime("%d.%m.%Y"), f"{day.day} {months[day.month - 1]} {day.year}")
    return (
        any(_topic_text(d) in _topic_text(quote) for d in dates)
        and matches(quote)
        and any(quote in " ".join(t.split()) for t in parts if t)
    )


def supports_check(
    record: EvidenceRecord | None, ticker: str, period: str, passage: str, check: str
) -> bool:
    if record is None:
        return False
    if is_filing_check(check) or record.tool in {
        "data_market_istfin_disclosure",
        "data_market_istfin_filing_passage",
    }:
        return supports_filing_passage(record, ticker, period, passage, check)

    # Non-filing calculations and data lookups still need a verbatim result. Search
    # listings, tool arguments and the verifier's own summary cannot supply the passage.
    if record.tool in {"data_market_news", "data_market_news_radar", "data_market_istfin_news"}:
        return False
    if not (record.tool.startswith(("data_", "compute_")) or record.tool == "calc"):
        return False
    text = " ".join(record.output.split())
    if ticker and not re.search(
        rf"\b{re.escape(ticker)}\b", str(record.provenance.get("subject", "")) + " " + text, re.I
    ):
        return False
    return (
        len(passage) >= 8
        and passage in text
        and (not period or period == record.provenance.get("as_of") or period in text)
    )


def merge_ranking_contract(
    committed: RankingContract | None,
    update: RankingContract,
) -> RankingContract:
    """Preserve pre-committed ranking rules once set; allow promotion list and checks to advance."""
    if committed is None:
        return update
    return committed.model_copy(
        update={
            "promoted_tickers": committed.promoted_tickers or update.promoted_tickers,
            "candidates": update.candidates or committed.candidates,
        }
    )


@dataclass(frozen=True)
class EvaluatedCheck:
    check: str
    outcome: CheckStatus
    filing: str
    period: str
    evidence_id: str | None
    note: str
    passage: str = ""
    downgraded_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "check": self.check,
            "outcome": self.outcome,
            "filing": self.filing,
            "period": self.period,
            "evidence_id": self.evidence_id,
            "note": self.note,
            "passage": self.passage,
            **({"downgraded_reason": self.downgraded_reason} if self.downgraded_reason else {}),
        }


@dataclass(frozen=True)
class EvaluatedCandidate:
    ticker: str
    status: CheckStatus
    checks: tuple[EvaluatedCheck, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticker": self.ticker,
            "status": self.status,
            "checks": [c.to_dict() for c in self.checks],
        }


@dataclass(frozen=True)
class RankingGateResult:
    """Enforced per-company qualification gate outcome for final report assembly."""

    promoted_tickers: tuple[str, ...]
    required_checks: tuple[str, ...]
    qualified: tuple[str, ...]
    material_concerns: tuple[str, ...]
    unresolved: tuple[str, ...]
    candidates: tuple[EvaluatedCandidate, ...]
    downgraded_checks: tuple[str, ...]
    return_spec: ReturnSpec

    def classifications(self) -> dict[str, CheckStatus]:
        return {c.ticker: c.status for c in self.candidates}

    def report_guidance(self) -> str:
        return (
            "Binding ranking classifications: "
            + json.dumps(self.classifications())
            + ". Write the final Markdown report starting with exactly '## Qualified' or "
            "'## Kontrolleri geçenler' (Turkish), then one bare ticker per bullet, in rank "
            "order. Include all and only passed companies. Then use '## Research notes' or "
            "'## Araştırma notları' for your full analysis, including all open checks and "
            "concerns. Keep all tier assignments in the first section."
        )

    def enforce_report(self, report: str, question: str) -> str:
        """Own the ranked list at delivery. Preserve the analyst's order and research notes."""
        heading = re.match(r"^## (Qualified|Kontrolleri geçenler)[ \t]*$", report, re.M | re.I)
        notes = re.search(r"^## (Research notes|Araştırma notları)[ \t]*$", report, re.M | re.I)
        turkish = (
            heading.group(1).casefold() != "qualified"
            if heading
            else bool(
                re.search(r"[çğıöşü]|\b(hisse|hisseleri|getiri|portfoy|borsa)\b", question.lower())
            )
        )
        eligible = list(self.qualified)
        if heading and notes:
            requested = re.findall(
                r"^- ([A-Z0-9]+)[ \t]*$", report[heading.end() : notes.start()], re.M
            )
            eligible = list(dict.fromkeys([*(t for t in requested if t in eligible), *eligible]))
        title = "Kontrolleri geçenler" if turkish else "Qualified"
        empty = (
            "Tüm kontrolleri geçen şirket yok."
            if turkish
            else "No companies passed all required checks."
        )
        lines = [f"## {title}", "", "\n".join(f"- {t}" for t in eligible) or empty]
        for tickers, label in (
            (self.material_concerns, "Önemli bulgu" if turkish else "Material concerns"),
            (self.unresolved, "Kontrolleri açık" if turkish else "Open checks"),
        ):
            if tickers:
                lines.extend(["", f"**{label}**: " + ", ".join(tickers)])
        body = report[notes.end() :].strip() if notes else ""
        if re.search(r"^#{1,6} (?:Qualified|Kontrolleri geçenler)\s*$", body, re.I | re.M):
            body = ""
        if body:
            lines.extend(["", "## Araştırma notları" if turkish else "## Research notes", "", body])
        elif self.candidates:
            # Malformed or truncated drafts can still deliver the underlying check ledger.
            for candidate in self.candidates:
                details = [c for c in candidate.checks if c.outcome != "passed"]
                if details:
                    lines.extend(
                        [
                            "",
                            f"**{candidate.ticker}**",
                            *(
                                f"- {c.check} ({c.outcome})" + (f": {c.note}" if c.note else "")
                                for c in details
                            ),
                        ]
                    )
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return {
            "promoted_tickers": list(self.promoted_tickers),
            "required_checks": list(self.required_checks),
            "qualified": list(self.qualified),
            "material_concerns": list(self.material_concerns),
            "unresolved": list(self.unresolved),
            "downgraded_checks": list(self.downgraded_checks),
            "return_spec": self.return_spec.model_dump(),
            "candidates": [c.to_dict() for c in self.candidates],
        }


def evaluate_ranking_gate(
    contract: RankingContract,
    store: EvidenceStore,
) -> RankingGateResult:
    """Enforce evidence-backed qualification rules across all candidates in ``contract``."""
    required = tuple(c.strip() for c in contract.required_checks if c.strip())
    promoted = tuple(dict.fromkeys(_norm_ticker(t) for t in contract.promoted_tickers if t.strip()))
    evaluated_candidates: list[EvaluatedCandidate] = []
    qualified: list[str] = []
    concerns: list[str] = []
    unresolved_list: list[str] = []
    downgraded: list[str] = []

    ledgers = {_norm_ticker(c.ticker): c.checks for c in contract.candidates}
    for ticker in promoted:
        by_name: dict[str, EvaluatedCheck] = {}
        for item in ledgers.get(ticker, []):
            name = item.check.strip()
            if not name:
                continue
            outcome: CheckStatus = item.outcome
            reason = ""
            if outcome == "passed" and not supports_check(
                store.get(item.evidence_id or ""), ticker, item.period, item.passage, name
            ):
                outcome = "unresolved"
                reason = "Missing matching source passage for this company and period."
                downgraded.append(f"{ticker}:{name}")
            by_name[name.lower()] = EvaluatedCheck(
                check=name,
                outcome=outcome,
                filing=item.filing,
                period=item.period,
                evidence_id=item.evidence_id,
                note=item.note,
                passage=item.passage,
                downgraded_reason=reason,
            )

        # Ensure every required check is explicitly accounted for.
        for req_name in required:
            if req_name.lower() not in by_name:
                by_name[req_name.lower()] = EvaluatedCheck(
                    check=req_name,
                    outcome="unresolved",
                    filing="",
                    period="",
                    evidence_id=None,
                    note="Required check not recorded.",
                )

        checks_tuple = tuple(by_name.values())
        outcomes = {c.outcome for c in checks_tuple}
        if "material_concern" in outcomes:
            status: CheckStatus = "material_concern"
            concerns.append(ticker)
        elif required and checks_tuple and outcomes == {"passed"}:
            status = "passed"
            qualified.append(ticker)
        else:
            status = "unresolved"
            unresolved_list.append(ticker)

        evaluated_candidates.append(
            EvaluatedCandidate(ticker=ticker, status=status, checks=checks_tuple)
        )

    return RankingGateResult(
        promoted_tickers=promoted,
        required_checks=required,
        qualified=tuple(qualified),
        material_concerns=tuple(concerns),
        unresolved=tuple(unresolved_list),
        candidates=tuple(evaluated_candidates),
        downgraded_checks=tuple(downgraded),
        return_spec=contract.return_spec,
    )
