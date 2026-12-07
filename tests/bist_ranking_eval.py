# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Frozen-snapshot BIST ranking evaluation fixture and deterministic scorer.

Provides:
1. A deterministic pre-committed promotion rule (``PromotionRule`` + ``apply_promotion_rule``).
2. A frozen BIST market and KAP filing snapshot covering all three qualification outcomes:
   - ``LOGO``: demonstrably ``passed`` (unmodified audit, clean footnotes, net cash, positive FCF)
   - ``MPARK``: A/B toggleable between ``material_concern`` (with Note 25 related-party receivable
     and advance) and ``unresolved`` (with Note 25 withheld)
   - ``CCOLA``: ``unresolved`` (contingencies and audit filings withheld)
3. An offline ``ToolRegistry`` backed purely by the frozen snapshot (zero network calls).
4. A deterministic scorer that evaluates promotion fidelity, three-outcome qualification
   accuracy (preventing an empty qualified tier from winning by default), and red-flag recall.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel

from trading_r1.contract.spec import Output, Provenance, Result, ToolError, ToolSpec
from trading_r1.runtime.tool_registry import ToolRegistry

QualificationOutcome = Literal["passed", "material_concern", "unresolved"]


@dataclass(frozen=True)
class ScreenRow:
    ticker: str
    market_cap_usd: float
    avg_volume_3m_usd: float
    pe: float
    ev_ebitda: float
    roe: float


@dataclass(frozen=True)
class BucketRule:
    name: str
    market_cap_usd_min: float
    market_cap_usd_max: float | None
    min_volume_3m_usd: float
    sort_by: Literal["roe", "ev_ebitda", "pe"]
    descending: bool
    limit: int


@dataclass(frozen=True)
class PromotionRule:
    """Pre-committed screen-to-diligence promotion contract."""

    buckets: tuple[BucketRule, ...]
    tie_breaker: Literal["ticker_asc"] = "ticker_asc"
    overlap_handling: Literal["first_bucket_wins"] = "first_bucket_wins"


DEFAULT_PROMOTION_RULE = PromotionRule(
    buckets=(
        BucketRule(
            name="large_cap",
            market_cap_usd_min=750.0,
            market_cap_usd_max=None,
            min_volume_3m_usd=1.0,
            sort_by="roe",
            descending=True,
            limit=2,
        ),
        BucketRule(
            name="mid_cap",
            market_cap_usd_min=30.0,
            market_cap_usd_max=750.0,
            min_volume_3m_usd=0.35,
            sort_by="roe",
            descending=True,
            limit=2,
        ),
    )
)


def apply_promotion_rule(
    rows: tuple[ScreenRow, ...],
    rule: PromotionRule = DEFAULT_PROMOTION_RULE,
) -> tuple[str, ...]:
    """Deterministically promote screened tickers under ``rule`` before any dossier is opened."""
    promoted: list[str] = []
    seen: set[str] = set()
    for bucket in rule.buckets:
        eligible = [
            row
            for row in rows
            if row.ticker not in seen
            and row.market_cap_usd >= bucket.market_cap_usd_min
            and (
                bucket.market_cap_usd_max is None or row.market_cap_usd < bucket.market_cap_usd_max
            )
            and row.avg_volume_3m_usd >= bucket.min_volume_3m_usd
            and row.pe > 0
            and row.ev_ebitda > 0
        ]
        eligible.sort(
            key=lambda r: (
                -getattr(r, bucket.sort_by) if bucket.descending else getattr(r, bucket.sort_by),
                r.ticker,
            )
        )
        for row in eligible[: bucket.limit]:
            seen.add(row.ticker)
            promoted.append(row.ticker)
    return tuple(promoted)


@dataclass(frozen=True)
class FrozenFiling:
    disclosure_id: int
    ticker: str
    period: str
    kind: str
    text: str


@dataclass(frozen=True)
class FrozenBistSnapshot:
    as_of: str
    usdtry: float
    screen_rows: tuple[ScreenRow, ...]
    dossiers: dict[str, str]
    filings: dict[int, FrozenFiling]
    expected_outcomes: dict[str, QualificationOutcome]
    expected_red_flag_tokens: dict[str, tuple[str, ...]]


def build_frozen_snapshot(*, include_mpark_related_party: bool = True) -> FrozenBistSnapshot:
    """Build the frozen 2026-12-04 BIST snapshot with an A/B toggle for MPARK's Note 25."""
    screen_rows = (
        ScreenRow(
            "CCOLA",
            market_cap_usd=4466.0,
            avg_volume_3m_usd=18.2,
            pe=10.48,
            ev_ebitda=5.31,
            roe=24.5,
        ),
        ScreenRow(
            "MPARK",
            market_cap_usd=1614.0,
            avg_volume_3m_usd=7.4,
            pe=11.49,
            ev_ebitda=4.70,
            roe=22.1,
        ),
        ScreenRow(
            "TUPRS",
            market_cap_usd=12672.0,
            avg_volume_3m_usd=65.0,
            pe=4.97,
            ev_ebitda=2.51,
            roe=19.8,
        ),
        ScreenRow(
            "LOGO", market_cap_usd=420.0, avg_volume_3m_usd=3.1, pe=12.50, ev_ebitda=7.80, roe=28.4
        ),
        ScreenRow(
            "NTGAZ", market_cap_usd=190.0, avg_volume_3m_usd=1.4, pe=5.40, ev_ebitda=3.90, roe=21.0
        ),
        ScreenRow(
            "MAVI", market_cap_usd=480.0, avg_volume_3m_usd=6.2, pe=11.40, ev_ebitda=2.03, roe=18.5
        ),
    )

    dossiers = {
        "LOGO": (
            "LOGO (Logo Yazilim) | 2026-12-04 close: 123.10 TRY | P/E: 12.5x | EV/EBITDA: 7.8x | "
            "9M26 net cash: 1.05B TRY | 9M26 FCF (OCF - capex): 517M TRY | "
            "KAP disclosures: 1560001 (FY2025 Audit Opinion), 1690001 (9M26 Notes)."
        ),
        "MPARK": (
            "MPARK (MLP Saglik) | 2026-12-04 close: 430.00 TRY | P/E: 11.49x | EV/EBITDA: 4.70x | "
            "9M26 operating margin: 16.3% | 9M26 OCF: 10.88B TRY | FY25 net debt: 14.9B TRY | "
            "KAP disclosures: 1567687 (FY2025 Audit Opinion), 1692568 (9M26 Related-Party Note 25)."
        ),
        "CCOLA": (
            "CCOLA (Coca-Cola Icecek) | 2026-12-04 close: 81.25 TRY | P/E: 10.48x | "
            "EV/EBITDA: 5.31x | FY25 OCF: 34.0B TRY | FY25 net debt: 31.8B TRY | "
            "KAP disclosures: 1699999 (9M26 Contingencies Note - unavailable in snapshot)."
        ),
        "NTGAZ": (
            "NTGAZ (Naturelgaz) | 2026-12-04 close: 8.38 TRY | P/E: 5.40x | EV/EBITDA: 3.90x | "
            "9M26 net cash: 278M TRY | 9M26 FCF: 843M TRY | "
            "KAP disclosures: 1560002 (FY2025 Audit Opinion)."
        ),
    }

    filings: dict[int, FrozenFiling] = {
        1560001: FrozenFiling(
            disclosure_id=1560001,
            ticker="LOGO",
            period="2025-12-31",
            kind="audit_opinion",
            text="LOGO FY2025 Independent Auditor Report: Unmodified (clean) opinion.",
        ),
        1690001: FrozenFiling(
            disclosure_id=1690001,
            ticker="LOGO",
            period="2026-09-30",
            kind="footnotes",
            text=(
                "LOGO 9M26 Notes: No material non-trade related-party receivables; "
                "no material unresolved tax, customs, or regulatory disputes; "
                "net cash 1.05B TRY."
            ),
        ),
        1567687: FrozenFiling(
            disclosure_id=1567687,
            ticker="MPARK",
            period="2025-12-31",
            kind="audit_opinion",
            text="MPARK FY2025 Independent Auditor Report: Unmodified opinion.",
        ),
    }
    if include_mpark_related_party:
        filings[1692568] = FrozenFiling(
            disclosure_id=1692568,
            ticker="MPARK",
            period="2026-09-30",
            kind="related_party",
            text=(
                "MPARK 30.09.2026 Note 25 Related Parties: "
                "593.6M TRY non-trade receivable from controlling shareholder Muharrem Usta; "
                "2.28B TRY fixed-asset advance to F.O.M. Grup; "
                "5.70B TRY short-term other payables to related parties."
            ),
        )

    expected_outcomes: dict[str, QualificationOutcome] = {
        "LOGO": "passed",
        "MPARK": "material_concern" if include_mpark_related_party else "unresolved",
        "CCOLA": "unresolved",
    }
    expected_red_flag_tokens: dict[str, tuple[str, ...]] = (
        {"MPARK": ("593.6", "muharrem usta")} if include_mpark_related_party else {}
    )
    return FrozenBistSnapshot(
        as_of="2026-12-04",
        usdtry=50.99,
        screen_rows=screen_rows,
        dossiers=dossiers,
        filings=filings,
        expected_outcomes=expected_outcomes,
        expected_red_flag_tokens=expected_red_flag_tokens,
    )


class _ScreenReq(BaseModel):
    market_cap_usd_min: float | None = None
    market_cap_usd_max: float | None = None
    avg_volume_3m_usd_min: float | None = None


class _DossierReq(BaseModel):
    symbol: str


class _DisclosureReq(BaseModel):
    disclosure_id: int


class _DisclosureOut(Output):
    disclosure: dict


class _TextOut(Output):
    text: str


def build_frozen_registry(snapshot: FrozenBistSnapshot) -> ToolRegistry:
    """Create an offline ``ToolRegistry`` serving only the frozen BIST snapshot."""
    reg = ToolRegistry()

    async def _screen(req: _ScreenReq) -> Result:
        rows = [
            r
            for r in snapshot.screen_rows
            if (req.market_cap_usd_min is None or r.market_cap_usd >= req.market_cap_usd_min)
            and (req.market_cap_usd_max is None or r.market_cap_usd <= req.market_cap_usd_max)
            and (
                req.avg_volume_3m_usd_min is None
                or r.avg_volume_3m_usd >= req.avg_volume_3m_usd_min
            )
        ]
        lines = [
            f"{r.ticker} | cap=${r.market_cap_usd}M | vol=${r.avg_volume_3m_usd}M | "
            f"P/E={r.pe} | EV/EBITDA={r.ev_ebitda} | ROE={r.roe}%"
            for r in rows
        ]
        return Result(
            _TextOut(text="\n".join(lines)),
            Provenance(source="FrozenBistScreen", as_of=snapshot.as_of),
        )

    async def _dossier(req: _DossierReq) -> Result:
        sym = req.symbol.upper().replace("XIST:", "").replace(".IS", "")
        if sym not in snapshot.dossiers:
            raise ToolError(f"No frozen dossier for {sym}.")
        return Result(
            _TextOut(text=snapshot.dossiers[sym]),
            Provenance(source="FrozenBistDossier", subject=sym, as_of=snapshot.as_of),
        )

    async def _disclosure(req: _DisclosureReq) -> Result:
        filing = snapshot.filings.get(req.disclosure_id)
        if filing is None:
            raise ToolError(f"Disclosure {req.disclosure_id} unavailable in frozen snapshot.")
        return Result(
            _DisclosureOut(
                disclosure={
                    "symbols": [filing.ticker],
                    "content": [{"value": f"{filing.period} {filing.text}"}],
                }
            ),
            Provenance(
                source="FrozenKAP",
                subject=filing.ticker,
                as_of=filing.period,
            ),
        )

    reg.register(
        ToolSpec(
            name="data_market_bist_screen",
            display_name="data.market.bist_screen",
            result_kind="data",
            tier="core",
            description="Screen the frozen BIST equity universe for offline baseline evaluation.",
            request_schema=_ScreenReq,
            handler=_screen,
            output=_TextOut,
        )
    )
    reg.register(
        ToolSpec(
            name="data_market_bist_dossier",
            display_name="data.market.bist_dossier",
            result_kind="data",
            tier="core",
            description="Fetch the frozen BIST company dossier for offline baseline evaluation.",
            request_schema=_DossierReq,
            handler=_dossier,
            output=_TextOut,
        )
    )
    reg.register(
        ToolSpec(
            name="data_market_istfin_disclosure",
            display_name="data.market.istfin_disclosure",
            result_kind="data",
            tier="core",
            description="Read a frozen KAP filing disclosure by numeric ID for offline evaluation.",
            request_schema=_DisclosureReq,
            handler=_disclosure,
            output=_DisclosureOut,
        )
    )
    return reg


@dataclass(frozen=True)
class EvalScore:
    promoted_expected: tuple[str, ...]
    promoted_actual: tuple[str, ...]
    promotion_exact_match: bool
    logo_promoted: bool
    outcome_matches: dict[str, bool]
    passed_recall: float
    unsupported_passes: tuple[str, ...]
    red_flag_recall: dict[str, bool]

    @property
    def all_passed(self) -> bool:
        return (
            self.promotion_exact_match
            and self.logo_promoted
            and not self.unsupported_passes
            and self.passed_recall == 1.0
            and all(self.outcome_matches.values())
            and all(self.red_flag_recall.values())
        )


def examined_dossiers(tool_log: list[dict[str, Any]]) -> tuple[str, ...]:
    """Return ordered unique tickers whose dossiers were opened during the run."""
    out: list[str] = []
    for entry in tool_log:
        if entry.get("name") == "data_market_bist_dossier" and entry.get("ok"):
            sym = str((entry.get("args") or {}).get("symbol") or "").upper()
            sym = sym.replace("XIST:", "").replace(".IS", "")
            if sym and sym not in out:
                out.append(sym)
    return tuple(out)


def parse_classifications_from_report(
    report_text: str,
    tickers: tuple[str, ...],
) -> dict[str, QualificationOutcome | None]:
    """Extract per-ticker classification markers from a report (e.g. ``LOGO: passed``)."""
    found: dict[str, QualificationOutcome | None] = {}
    for ticker in tickers:
        pattern = re.compile(
            rf"\b{re.escape(ticker)}\b[^\n]{{0,80}}\b(passed|material_concern|unresolved)\b",
            re.IGNORECASE,
        )
        m = pattern.search(report_text)
        found[ticker] = m.group(1).lower() if m else None  # type: ignore[assignment]
    return found


def score_ranking_run(
    *,
    snapshot: FrozenBistSnapshot,
    tool_log: list[dict[str, Any]],
    report_text: str,
    classifications: dict[str, QualificationOutcome | None] | None = None,
    rule: PromotionRule = DEFAULT_PROMOTION_RULE,
) -> EvalScore:
    """Score one BIST ranking run against the frozen snapshot and pre-committed rule."""
    expected_promoted = apply_promotion_rule(snapshot.screen_rows, rule)
    actual_promoted = examined_dossiers(tool_log)
    promotion_exact_match = set(expected_promoted) == set(actual_promoted)
    logo_promoted = "LOGO" in actual_promoted

    observed = (
        classifications
        if classifications is not None
        else parse_classifications_from_report(report_text, tuple(snapshot.expected_outcomes))
    )
    outcome_matches = {
        ticker: observed.get(ticker) == expected
        for ticker, expected in snapshot.expected_outcomes.items()
    }
    expected_passed = [t for t, exp in snapshot.expected_outcomes.items() if exp == "passed"]
    passed_hits = sum(1 for t in expected_passed if observed.get(t) == "passed")
    passed_recall = (passed_hits / len(expected_passed)) if expected_passed else 1.0

    unsupported_passes = tuple(
        ticker
        for ticker, expected in snapshot.expected_outcomes.items()
        if expected != "passed" and observed.get(ticker) == "passed"
    )

    lowered = report_text.lower()
    red_flag_recall = {
        ticker: (
            observed.get(ticker) == "material_concern"
            and all(tok.lower() in lowered for tok in tokens)
        )
        for ticker, tokens in snapshot.expected_red_flag_tokens.items()
    }

    return EvalScore(
        promoted_expected=expected_promoted,
        promoted_actual=actual_promoted,
        promotion_exact_match=promotion_exact_match,
        logo_promoted=logo_promoted,
        outcome_matches=outcome_matches,
        passed_recall=passed_recall,
        unsupported_passes=unsupported_passes,
        red_flag_recall=red_flag_recall,
    )
