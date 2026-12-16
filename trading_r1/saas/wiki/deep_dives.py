# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Build and incrementally update cached structural BIST company deep dives."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncEngine

from trading_r1.assembly import builtin_skill_registry
from trading_r1.providers import get_profile
from trading_r1.research import run_research
from trading_r1.runtime.evidence import EvidenceStore
from trading_r1.runtime.run_state import RunPolicy
from trading_r1.saas.db import utc_now
from trading_r1.saas.wiki import adapters, query
from trading_r1.saas.wiki.service import WikiService
from trading_r1.state import credentials
from trading_r1.state import runtime_config as rc_mod
from trading_r1.state.runtime_config import RuntimeConfig
from trading_r1.tools.data.wiki_port import wiki_scope

_LOG = logging.getLogger(__name__)
type Row = dict[str, Any]
type DeepDiveMode = Literal["full", "delta"]
type ResearchRunner = Callable[..., Awaitable[dict[str, Any]]]

SECTION_KEYS = (
    "business_and_moat",
    "multi_year_history",
    "earnings_quality_and_payout",
    "structural_bear_case",
)
_ANNUAL_FILING_RE = re.compile(
    r"(?:yıllık|yillik|annual|12\s*aylık|12\s*aylik|31\.12\.\d{4}|fy\s*20\d{2})",
    re.IGNORECASE,
)
_MATERIAL_EVENT_KINDS = frozenset({"filing", "earnings", "corporate_action"})
_MATERIAL_NEWS_RE = re.compile(
    r"finansal rapor|faaliyet raporu|kar payı|kâr payı|temettü|sermaye artırım|"
    r"birleşme|devralma|satın alma|sözleşme|ihale|yaptırım|lisans|yatırım",
    re.IGNORECASE,
)
_ROUTINE_ADMIN_RE = re.compile(
    r"spk işlem yasağı|spk islem yasagi|"
    r"borsada işlem gören tipe dönüşüm|borsada islem goren tipe donusum|"
    r"sorumluluk beyanı|sorumluluk beyani|"
    r"şirket genel bilgi formu|sirket genel bilgi formu"
)
_TR_LOWER = str.maketrans("İIŞĞÜÖÇ", "iışğüöç")
_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*\})\s*```", re.DOTALL)
_VOLATILE_CITE_RE = re.compile(
    r"[ \t]*\[(?:\d{1,3}(?:\s*[-\u2013]\s*\d{1,3})?"
    r"(?:\s*,\s*\d{1,3}(?:\s*[-\u2013]\s*\d{1,3})?)*)\](?!\()"
)


def _strip_volatile_citations(text: str) -> str:
    """Drop run-local [N] markers that break once sources are deduplicated or re-indexed."""
    return _VOLATILE_CITE_RE.sub("", text).strip()


@dataclass(frozen=True)
class DeepDiveBuildResult:
    symbol: str
    status: Literal["built", "skipped", "failed"]
    mode: DeepDiveMode | None = None
    version: int | None = None
    as_of_period: str | None = None
    as_of_commit_seq: int = 0
    error: str | None = None


def _parse_ts(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _is_annual_filing(event: Mapping[str, Any]) -> bool:
    if event.get("event_kind") not in ("filing", "earnings"):
        return False
    text = f"{event.get('title') or ''} {event.get('summary') or ''}"
    return bool(_ANNUAL_FILING_RE.search(text))


def _is_material_delta_event(event: Mapping[str, Any]) -> bool:
    title = str(event.get("title") or "")
    text = f"{title} {event.get('summary') or ''}"
    folded_title = title.translate(_TR_LOWER).lower()
    if event.get("event_kind") != "earnings" and _ROUTINE_ADMIN_RE.search(folded_title):
        return False
    if event.get("event_kind") in _MATERIAL_EVENT_KINDS:
        return True
    return bool(_MATERIAL_NEWS_RE.search(text.translate(_TR_LOWER).lower()))


def decide_deep_dive_mode(
    current: Mapping[str, Any] | None,
    new_events: list[Row],
    *,
    now: datetime,
    full_rebuild_days: int = 365,
) -> DeepDiveMode | None:
    """Return 'full', 'delta', or None (skip) for a covered BIST entity."""
    if current is None:
        return "full"
    last_full = _parse_ts(current.get("last_full_built_at")) or _parse_ts(current.get("built_at"))
    if last_full is not None and now - last_full >= timedelta(days=full_rebuild_days):
        return "full"
    if any(_is_annual_filing(event) for event in new_events):
        return "full"
    if any(_is_material_delta_event(event) for event in new_events):
        return "delta"
    return None


def _delta_batch(events: list[Row], high_seq: int) -> tuple[list[Row], int]:
    """Take material events in commit order, keeping each commit indivisible."""
    batch: list[Row] = []
    for event in events:
        if not (_is_annual_filing(event) or _is_material_delta_event(event)):
            continue
        if len(batch) >= 25 and event["commit_seq"] != batch[-1]["commit_seq"]:
            return batch, batch[-1]["commit_seq"]
        batch.append(event)
    return batch, high_seq


def _extract_json_object(text: str) -> dict[str, Any]:
    raw = text.strip()
    if match := _FENCE_RE.search(raw):
        raw = match.group(1).strip()
    elif "{" in raw and "}" in raw:
        raw = raw[raw.find("{") : raw.rfind("}") + 1]
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("Deep-dive output must be a JSON object.")
    return parsed


def _normalize_sources(
    raw_sources: Any,
    run_citations: list[dict[str, Any]],
    previous_sources: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    by_url: dict[str, dict[str, Any]] = {}
    for item in previous_sources:
        if url := str(item.get("url") or "").strip():
            by_url[url] = {
                "title": str(item.get("title") or url).strip(),
                "url": url,
                **(
                    {"source_revision_id": str(item["source_revision_id"])}
                    if item.get("source_revision_id")
                    else {}
                ),
            }
    for cite in run_citations:
        if url := str(cite.get("url") or "").strip():
            by_url[url] = {
                "title": str(cite.get("title") or url).strip(),
                "url": url,
                **(
                    {"source_revision_id": str(cite["wiki_source_revision_id"])}
                    if cite.get("wiki_source_revision_id")
                    else {}
                ),
            }
    if isinstance(raw_sources, list):
        for item in raw_sources:
            if not isinstance(item, Mapping):
                continue
            url = str(item.get("url") or "").strip()
            if not url.startswith(("http://", "https://")):
                continue
            by_url.setdefault(
                url,
                {
                    "title": str(item.get("title") or url).strip(),
                    "url": url,
                },
            )
    return list(by_url.values())


def parse_deep_dive_payload(
    text: str,
    run_citations: list[dict[str, Any]],
    *,
    previous: Mapping[str, Any] | None = None,
    build_mode: DeepDiveMode = "full",
    now: datetime,
) -> tuple[str | None, dict[str, Any], list[dict[str, Any]]]:
    """Parse and normalize the builder's structural JSON payload."""
    data = _extract_json_object(text)
    raw_sections = data.get("sections") if isinstance(data.get("sections"), Mapping) else data
    prev_sections = (
        previous.get("sections")
        if previous and isinstance(previous.get("sections"), Mapping)
        else {}
    )
    sections: dict[str, Any] = {}
    for key in SECTION_KEYS:
        val = raw_sections.get(key)
        text_val = _strip_volatile_citations(str(val)) if isinstance(val, str) else ""
        if not text_val and build_mode == "delta":
            text_val = _strip_volatile_citations(str(prev_sections.get(key) or ""))
        if not text_val:
            raise ValueError(f"Deep-dive payload is missing non-empty section {key!r}.")
        sections[key] = text_val

    triggers: list[dict[str, str]] = []
    raw_triggers = raw_sections.get("watch_triggers")
    if isinstance(raw_triggers, list):
        for item in raw_triggers[:10]:
            if isinstance(item, Mapping):
                triggers.append(
                    {
                        "expected_date": str(item.get("expected_date") or "").strip(),
                        "confirm": _strip_volatile_citations(str(item.get("confirm") or "")),
                        "break": _strip_volatile_citations(str(item.get("break") or "")),
                    }
                )
    sections["watch_triggers"] = triggers

    prev_log = list(prev_sections.get("changelog") or []) if build_mode == "delta" else []
    change_summary = _strip_volatile_citations(
        str(data.get("change_summary") or raw_sections.get("change_summary") or "")
    )
    if not change_summary:
        change_summary = (
            "Initial full structural deep dive."
            if build_mode == "full"
            else "Incremental delta update."
        )
    sections["changelog"] = [
        *prev_log[-11:],
        {"date": now.date().isoformat(), "mode": build_mode, "summary": change_summary},
    ]

    as_of_period = str(data.get("as_of_period") or "").strip() or (
        str(previous.get("as_of_period") or "").strip() if previous else ""
    )
    prev_sources = list(previous.get("sources") or []) if build_mode == "delta" and previous else []
    sources = _normalize_sources(data.get("sources"), run_citations, prev_sources)
    return as_of_period or None, sections, sources


def build_deep_dive_prompt(
    symbol: str,
    *,
    mode: DeepDiveMode,
    current: Mapping[str, Any] | None,
    new_events: list[Row],
) -> str:
    """Build the full or delta instruction prompt for the background dossier builder."""
    schema_note = (
        "Return ONLY valid JSON (no prose outside the JSON object) with keys:\n"
        "{\n"
        '  "as_of_period": "e.g. 2026Q3 or 2025FY",\n'
        '  "change_summary": "1-sentence summary of what was built or changed",\n'
        '  "sections": {\n'
        '    "business_and_moat": "assets, pricing mechanics, licenses, ownership",\n'
        '    "multi_year_history": "operating KPIs, TRY/USD financials, ROIC, FCF, capex",\n'
        '    "earnings_quality_and_payout": "OCF, footnotes, tax/TMS-29/FX, dividends",\n'
        '    "structural_bear_case": "#1 structural threat tested with external data",\n'
        '    "watch_triggers": [\n'
        '      {"expected_date": "YYYY-MM-DD", "confirm": "...", "break": "..."}\n'
        "    ]\n"
        "  }\n"
        "}\n"
        "CRITICAL: Keep ephemeral share prices, current P/E or EV/EBITDA multiples, and target "
        "prices OUT of the cached structural sections. Live valuation is computed fresh at query "
        "time. Keep exact dates, periods, units, and verbatim filing facts. Do NOT write numeric "
        "[N] citation markers in the JSON text; attribute facts inline with plain document names "
        "and page numbers (e.g. (9M2026 Faaliyet Raporu, pp. 11-12)), because sources are stored "
        "separately and numbered dynamically at query time."
    )
    if mode == "full" or current is None:
        return (
            f"Build a price-free structural deep-dive dossier for {symbol}. "
            f"Load `bist-deep-dive` first, inspect primary KAP/IR PDFs verbatim with `visit`, "
            f"test the #1 structural risk against external Turkish/English primary data, and "
            f"output the cached structural dossier JSON.\n\n{schema_note}"
        )
    existing_json = json.dumps(
        {
            "as_of_period": current.get("as_of_period"),
            "built_at": current.get("built_at"),
            "sections": current.get("sections") or {},
        },
        ensure_ascii=False,
        indent=2,
    )
    events_json = json.dumps(
        [
            {
                "event_at": ev.get("event_at"),
                "event_kind": ev.get("event_kind"),
                "title": ev.get("title"),
                "summary": ev.get("summary"),
            }
            for ev in new_events
        ],
        ensure_ascii=False,
        indent=2,
    )
    return (
        f"Run a delta update on the existing structural deep-dive dossier for {symbol}. "
        f"Load `bist-deep-dive-update` first. Inspect ONLY the new filings and material events "
        f"below (do not redo old multi-year research unless restated), grade prior watch "
        f"triggers, update affected sections, and return the complete updated JSON.\n\n"
        f"## Existing structural dossier\n{existing_json}\n\n"
        f"## New events since last build\n{events_json}\n\n{schema_note}"
    )


class CompanyDeepDiveBuilder:
    """Build or delta-update one entity's cached structural deep dive."""

    def __init__(
        self,
        db: AsyncEngine,
        *,
        model_profile: str = "gpt",
        reader_profile: str | None = None,
        enable_istfin: bool = False,
        allowed_tools: tuple[str, ...] | None = None,
        provider_credentials: Mapping[str, str] | None = None,
        full_rebuild_days: int = 365,
        runner: ResearchRunner = run_research,
        now: datetime | None = None,
    ) -> None:
        self.db = db
        self.model_profile = model_profile
        self.reader_profile = reader_profile
        self.enable_istfin = enable_istfin
        self.allowed_tools = allowed_tools
        self.provider_credentials = dict(provider_credentials or {})
        self.full_rebuild_days = full_rebuild_days
        self.runner = runner
        self._now = now

    async def build(
        self,
        symbol: str,
        *,
        force_mode: DeepDiveMode | None = None,
    ) -> DeepDiveBuildResult:
        now = self._now or utc_now()
        key = adapters.bist_key(symbol)
        service = WikiService(self.db, enable_istfin=self.enable_istfin)
        async with self.db.connect() as conn:
            _, entity = await query.resolve_entity_key(conn, key)
        if entity is None:
            await service.read_bist_dossier(key)
            async with self.db.connect() as conn:
                _, entity = await query.resolve_entity_key(conn, key)
        if entity is None:
            return DeepDiveBuildResult(
                symbol=key, status="failed", error=f"Could not resolve wiki entity for {key}."
            )

        entity_id = UUID(str(entity["id"]))
        async with self.db.connect() as conn:
            current = await query.read_active_deep_dive(conn, entity_id)
            high_seq = await query.latest_entity_commit_seq(conn, entity_id)
            after_seq = int(current["as_of_commit_seq"]) if current else 0
            new_events = await query.read_build_events(
                conn, entity_id, after_commit_seq=after_seq, through_commit_seq=high_seq
            )

        mode = force_mode or decide_deep_dive_mode(
            current, new_events, now=now, full_rebuild_days=self.full_rebuild_days
        )
        if mode is None:
            return DeepDiveBuildResult(
                symbol=key,
                status="skipped",
                version=int(current["version"]) if current else None,
                as_of_period=current.get("as_of_period") if current else None,
                as_of_commit_seq=after_seq,
            )

        # Events arriving during research belong to the next build.
        final_seq = high_seq
        if mode == "delta":
            new_events, final_seq = _delta_batch(new_events, high_seq)
        prompt = build_deep_dive_prompt(key, mode=mode, current=current, new_events=new_events)
        runtime_cfg = (
            rc_mod.load_runtime_config(env=self.provider_credentials)
            if self.provider_credentials.get("TR1_CONFIG")
            else RuntimeConfig()
        )
        runtime_cfg = runtime_cfg.model_copy(
            update={"verify": runtime_cfg.verify.model_copy(update={"enabled": True})}
        )
        try:
            with (
                credentials.scoped(self.provider_credentials),
                rc_mod.scoped(runtime_cfg),
                wiki_scope(service),
            ):
                profile = get_profile(self.model_profile, env=self.provider_credentials)
                reader_name = self.reader_profile or profile.reader_profile
                reader = (
                    get_profile(reader_name, env=self.provider_credentials) if reader_name else None
                )
                traj = await self.runner(
                    prompt,
                    profile=profile,
                    reader_profile=reader,
                    mode="auto",
                    config=runtime_cfg,
                    evidence=EvidenceStore(),
                    policy=RunPolicy.UNATTENDED,
                    use_istfin=self.enable_istfin,
                    use_wiki=True,
                    allowed_tools=self.allowed_tools,
                    skill_registry=builtin_skill_registry(),
                )
            text = str(traj.get("text") or "").strip()
            if not text:
                return DeepDiveBuildResult(
                    symbol=key,
                    status="failed",
                    mode=mode,
                    error=str(traj.get("error") or "Empty deep-dive builder output."),
                )
            as_of_period, sections, sources = parse_deep_dive_payload(
                text,
                list(traj.get("citations") or []),
                previous=current,
                build_mode=mode,
                now=now,
            )
            async with self.db.begin() as conn:
                stored = await query.write_company_deep_dive(
                    conn,
                    entity_id=entity_id,
                    build_mode=mode,
                    as_of_period=as_of_period,
                    as_of_commit_seq=final_seq,
                    sections=sections,
                    sources=sources,
                    model=str(traj.get("model") or self.model_profile),
                    verified=bool(traj.get("verified")),
                    now=now,
                )
            return DeepDiveBuildResult(
                symbol=key,
                status="built",
                mode=mode,
                version=int(stored["version"]),
                as_of_period=stored.get("as_of_period"),
                as_of_commit_seq=int(stored["as_of_commit_seq"]),
            )
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("Deep-dive build failed for %s (%s)", key, type(exc).__name__)
            return DeepDiveBuildResult(
                symbol=key,
                status="failed",
                mode=mode,
                error=f"{type(exc).__name__}: {exc}",
            )
