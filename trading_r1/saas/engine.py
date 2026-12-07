# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Research engine adapters (deterministic stub and hosted ``run_research`` runner)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from typing import Any, Literal, Protocol

from sqlalchemy.ext.asyncio import AsyncEngine

from trading_r1.assembly import builtin_skill_registry
from trading_r1.contract import events
from trading_r1.providers import get_profile
from trading_r1.providers.usage import metered
from trading_r1.report import snapshot_from_turn
from trading_r1.research import run_research
from trading_r1.runtime.checkpoint import DecisionCheckpoint
from trading_r1.runtime.elicitation import WaitForAnswers
from trading_r1.runtime.evidence import EvidenceStore
from trading_r1.runtime.run_state import RunPolicy
from trading_r1.runtime.session import recorder
from trading_r1.runtime.session.recorder import Recording
from trading_r1.runtime.session.store import strip_system
from trading_r1.saas.attachments import dehydrate_continuation_messages
from trading_r1.saas.db import utc_now
from trading_r1.saas.wiki import query as wiki_query
from trading_r1.saas.wiki.radar import prune_radar_view
from trading_r1.saas.wiki.service import WikiService
from trading_r1.state import credentials
from trading_r1.state import runtime_config as rc_mod
from trading_r1.state.runtime_config import RuntimeConfig
from trading_r1.tools.data.bist import disable_screen_cache
from trading_r1.tools.data.reuse import reuse_scope
from trading_r1.tools.data.wiki_port import WikiPort, wiki_scope
from trading_r1.tools.web.cache import Citation
from trading_r1.tools.web.references import validate_and_append_references
from trading_r1.tools.web.visit_fetch import pin_public_fetches

EventEmit = Callable[[str, dict[str, Any]], None]
ASK_USER_TIMEOUT_S = 60.0
_LOG = logging.getLogger(__name__)


class HostedRecording(Recording):
    """No-disk recording adapter that holds ``DecisionCheckpoint`` in memory."""

    def __init__(self, checkpoint: DecisionCheckpoint | None = None) -> None:
        super().__init__(lambda _entries: [], lambda: {})
        self.checkpoint = checkpoint

    def load_checkpoint(self) -> DecisionCheckpoint | None:
        return self.checkpoint

    def save_checkpoint(self, checkpoint: DecisionCheckpoint) -> None:
        self.checkpoint = checkpoint


@dataclass(frozen=True)
class EngineRunRequest:
    """Versioned inputs passed to an engine execution attempt."""

    workspace_id: str
    session_id: str
    run_id: str
    question: str
    mode: str
    history: list[dict[str, Any]]
    prior_evidence: list[dict[str, Any]]
    next_evidence_num: int
    prior_sources: list[dict[str, Any]]
    decision_checkpoint: dict[str, Any] | None
    model_profile: str
    reader_profile: str | None
    enable_istfin: bool
    allowed_tools: tuple[str, ...]
    per_run_timeout_s: int
    per_run_tool_limit: int
    provider_credentials: dict[str, str]
    attachments: list[dict[str, Any]] = field(default_factory=list)
    on_evidence: Callable[[dict[str, Any]], None] | None = None
    per_run_token_limit: int | None = None
    requested_by: str | None = None
    wait_for_answers: WaitForAnswers | None = None
    idea_snapshot: dict[str, str] | None = None
    council: bool = False
    council_reviewers: tuple[str, ...] = ()
    council_chairman: str | None = None


_REPORT_SUMMARY_FIELDS = ("ticker", "rating", "confidence", "price", "as_of")


def normalize_report_summary(raw: Mapping[str, Any] | None) -> dict[str, str] | None:
    """Keep only non-empty allowlisted verdict header fields; return None when empty."""
    if not isinstance(raw, Mapping):
        return None
    out: dict[str, str] = {}
    for key in _REPORT_SUMMARY_FIELDS:
        val = raw.get(key)
        if val is None or isinstance(val, bool):
            continue
        text = str(val).strip()
        if text:
            out[key] = text[:120]
    return out or None


@dataclass
class EngineRunOutcome:
    """Normalized outcome of one research engine execution."""

    status: Literal["completed", "failed", "cancelled"]
    report_markdown: str = ""
    citations: list[dict[str, Any]] = field(default_factory=list)
    data_summary: list[dict[str, Any]] = field(default_factory=list)
    report_summary: dict[str, str] | None = None
    continuation_messages: list[dict[str, Any]] = field(default_factory=list)
    evidence_records: list[dict[str, Any]] = field(default_factory=list)
    new_sources: list[dict[str, Any]] = field(default_factory=list)
    token_usage: dict[str, dict[str, int]] = field(default_factory=dict)
    reported_tokens: int = 0
    decision_checkpoint: dict[str, Any] | None = None
    ranking_gate: dict[str, Any] | None = None
    council_trace: dict[str, Any] | None = None
    model: str = ""
    elapsed_s: float = 0.0
    error_code: str | None = None
    error_message: str | None = None


class ResearchEngine(Protocol):
    async def execute(self, req: EngineRunRequest, on_event: EventEmit) -> EngineRunOutcome: ...


def _total_tokens(usage: dict[str, dict[str, int]]) -> int:
    return sum(int(u.get("prompt", 0)) + int(u.get("completion", 0)) for u in usage.values())


def _citation_pin(source: dict[str, Any]) -> dict[str, str]:
    return {
        key: str(source[key])
        for key in ("revision_tag", "wiki_source_revision_id")
        if source.get(key) is not None
    }


def _seed_source(source: dict[str, Any]) -> dict[str, Any]:
    return {
        "index": int(source["source_index"]),
        "url": str(source["url"]),
        "title": str(source["title"]),
        "record": source.get("evidence_id"),
        **_citation_pin(source),
    }


def _build_report_artifacts(
    req: EngineRunRequest,
    traj: dict[str, Any],
    all_evidence: list[dict[str, Any]],
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
    snap = snapshot_from_turn(
        question=req.question,
        trajectory=traj,
        evidence=all_evidence,
        mode=req.mode,
        model=str(traj.get("model") or req.model_profile),
        termination=str(traj.get("termination") or "answer"),
    )
    by_index = {int(c["index"]): c for c in traj.get("citations") or []}
    citations = [
        {
            "index": s.index,
            "title": s.title,
            "url": s.url,
            "evidence_id": by_index.get(s.index, {}).get("record"),
            **_citation_pin(by_index.get(s.index, {})),
        }
        for s in snap.sources
    ]
    data_summary = [
        {
            "label": row.label,
            "evidence_id": row.evidence,
            "call": row.call,
            "source": row.source,
            "as_of": row.as_of,
            "ok": row.ok,
        }
        for row in snap.data
    ]
    return replace(snap, data=(), data_earlier=False).markdown(), citations, data_summary


class StubResearchEngine:
    """Deterministic offline engine for Milestone B PostgreSQL + DBOS verification."""

    def __init__(self, *, step_delay_s: float = 0.02) -> None:
        self.step_delay_s = step_delay_s

    async def execute(self, req: EngineRunRequest, on_event: EventEmit) -> EngineRunOutcome:
        events.send(on_event, events.Phase(label="gathering_sources"))
        events.send(
            on_event,
            events.Plan(
                items=[
                    events.PlanItem(step="Review latest KAP filings", status="in_progress"),
                    events.PlanItem(step="Verify BIST price history", status="pending"),
                ]
            ),
        )
        await asyncio.sleep(self.step_delay_s)

        if "[stub:slow]" in req.question:
            for _ in range(200):
                await asyncio.sleep(0.05)

        store = EvidenceStore.from_list(req.prior_evidence)
        store._last = max(store._last, req.next_evidence_num - 1)
        if req.on_evidence is not None:
            store.observe(lambda r: req.on_evidence(r.to_dict()))
        rec = store.add(
            tool="data_market_bist",
            args={"symbol": "XIST:THYAO", "dataset": "profile"},
            payload={"symbol": "XIST:THYAO", "revenue_try_b": 6.8},
            meta={"source": "Stub BIST feed", "subject": "XIST:THYAO", "as_of": "2026-11-25"},
            output="Stub BIST financial snapshot for XIST:THYAO.",
            run=req.run_id[:8],
        )

        events.send(
            on_event,
            events.ToolCall(
                name="data_market_bist",
                call_id="stub-call-1",
                args={"symbol": "XIST:THYAO"},
                round=1,
            ),
        )
        events.send(
            on_event,
            events.ToolResult(
                name="data_market_bist",
                call_id="stub-call-1",
                ok=True,
                elapsed_s=round(self.step_delay_s, 3),
                round=1,
                result=None,
            ),
        )
        events.send(
            on_event,
            events.DataRecord(
                call_id="stub-call-1",
                id=rec.id,
                tool="market_bist",
                subject="XIST:THYAO",
                view="profile",
                as_of="2026-11-25",
                source="Stub BIST feed",
            ),
        )

        if "[stub:fail]" in req.question:
            return EngineRunOutcome(
                status="failed",
                evidence_records=[rec.to_dict()],
                token_usage={"stub": {"calls": 1, "prompt": 300, "completion": 50}},
                reported_tokens=350,
                model="stub-bist-1",
                elapsed_s=round(self.step_delay_s, 3),
                error_code="provider_unavailable",
                error_message="Stub provider returned an explicit failure.",
            )

        next_idx = max((int(s["source_index"]) for s in req.prior_sources), default=0) + 1
        source_url = f"https://www.kap.org.tr/tr/Bildirim/{900000 + next_idx}"
        source_title = f"KAP disclosure for {req.question[:48]}"
        events.send(
            on_event,
            events.Source(
                index=next_idx,
                url=source_url,
                title=source_title,
                headline="Quarterly revenue and margin note.",
            ),
        )
        await asyncio.sleep(self.step_delay_s)
        events.send(on_event, events.Phase(label="drafting_report"))
        if req.council:
            events.send(on_event, events.Phase(label="council_review"))
            await asyncio.sleep(self.step_delay_s)
            events.send(on_event, events.Phase(label="council_synthesis"))

        raw_answer = (
            f"# Research brief\n\n"
            f"Question: {req.question}\n\n"
            f"Observed BIST evidence `{rec.id}` supports the summary [{next_idx}]."
        )
        seeded = [Citation(**_seed_source(s)) for s in req.prior_sources]
        seeded.append(Citation(index=next_idx, url=source_url, title=source_title, record=rec.id))
        final_text, _ = validate_and_append_references(raw_answer, seeded)

        traj = {
            "question": req.question,
            "text": final_text,
            "termination": "answer",
            "model": "stub-bist-1",
            "elapsed_s": round(self.step_delay_s * 2, 3),
            "tool_log": [
                {
                    "name": "data_market_bist",
                    "args": {"symbol": "XIST:THYAO", "dataset": "profile"},
                    "ok": True,
                    "evidence": rec.id,
                }
            ],
            "citations": [c.to_dict() for c in seeded],
        }
        all_evidence = [*req.prior_evidence, rec.to_dict()]
        markdown, citations, data_summary = _build_report_artifacts(req, traj, all_evidence)
        user_content: Any = (
            [{"type": "text", "text": req.question}, *req.attachments]
            if req.attachments
            else req.question
        )
        continuation = dehydrate_continuation_messages(
            [
                {"role": "user", "content": user_content},
                {"role": "assistant", "content": final_text},
            ]
        )
        usage = {"stub": {"calls": 1, "prompt": 800, "completion": 400}}
        return EngineRunOutcome(
            status="completed",
            report_markdown=markdown,
            citations=citations,
            data_summary=data_summary,
            report_summary=normalize_report_summary(
                {
                    "ticker": "XIST:THYAO",
                    "rating": "Constructive",
                    "confidence": "Medium",
                    "price": "312.50 TRY",
                    "as_of": "2026-11-25",
                }
            ),
            continuation_messages=continuation,
            evidence_records=[rec.to_dict()],
            new_sources=[
                {
                    "source_index": next_idx,
                    "url": source_url,
                    "title": source_title,
                    "as_of": "2026-11-25",
                    "evidence_id": rec.id,
                }
            ],
            token_usage=usage,
            reported_tokens=_total_tokens(usage),
            model="stub-bist-1",
            elapsed_s=traj["elapsed_s"],
        )


def _slice_new_messages(
    raw_messages: list[dict[str, Any]], history_len: int
) -> list[dict[str, Any]]:
    if history_len == 0:
        return raw_messages
    if len(raw_messages) > history_len and raw_messages[history_len].get("role") == "user":
        return raw_messages[history_len:]
    for idx in range(len(raw_messages) - 1, -1, -1):
        if raw_messages[idx].get("role") == "user":
            return raw_messages[idx:]
    return raw_messages


class HostedResearchEngine:
    """Runs Qua's ``run_research`` engine isolated from local disk and process globals."""

    def __init__(
        self,
        *,
        client: Any | None = None,
        search_engine: Any | None = None,
        fetcher: Any | None = None,
        wiki_service_factory: Callable[[EngineRunRequest], WikiPort] | None = None,
        worker_db: AsyncEngine | None = None,
    ) -> None:
        self._client = client
        self._search_engine = search_engine
        self._fetcher = fetcher
        self._wiki_service_factory = wiki_service_factory
        self._worker_db = worker_db

    async def _read_radar_prompt(self) -> str:
        if self._worker_db is None:
            return ""
        try:
            async with self._worker_db.connect() as conn:
                row = await wiki_query.read_catalyst_radar(conn)
        except Exception as exc:
            _LOG.warning("Could not read the catalyst radar (%s)", type(exc).__name__)
            return ""
        return str(prune_radar_view(row, utc_now()).get("rendered_prompt") or "")

    def _wiki_scope(self, req: EngineRunRequest):
        if self._wiki_service_factory is not None:
            return wiki_scope(self._wiki_service_factory(req))
        if self._worker_db is not None and req.requested_by is not None:
            return wiki_scope(
                WikiService(
                    self._worker_db,
                    enable_istfin=req.enable_istfin,
                )
            )
        return nullcontext()

    async def execute(
        self,
        req: EngineRunRequest,
        on_event: EventEmit,
    ) -> EngineRunOutcome:
        runtime_cfg = (
            rc_mod.load_runtime_config(env=req.provider_credentials)
            if req.provider_credentials.get("TR1_CONFIG")
            else RuntimeConfig()
        )
        runtime_cfg = runtime_cfg.model_copy(
            update={
                "limits": runtime_cfg.limits.model_copy(
                    update={
                        "run_timeout_s": req.per_run_timeout_s,
                        "max_tool_calls": req.per_run_tool_limit,
                    }
                )
            }
        )
        checkpoint = (
            DecisionCheckpoint.model_validate(req.decision_checkpoint)
            if req.decision_checkpoint
            else None
        )
        hosted_rec = HostedRecording(checkpoint)
        evidence_store = EvidenceStore.from_list(req.prior_evidence)
        evidence_store._last = max(evidence_store._last, req.next_evidence_num - 1)
        stop_observe = (
            evidence_store.observe(lambda r: req.on_evidence(r.to_dict()))
            if req.on_evidence is not None
            else (lambda: None)
        )
        start_ev_count = len(evidence_store)

        seed_sources = [_seed_source(s) for s in req.prior_sources]
        prior_keys = {(s["url"], s.get("revision_tag") or "") for s in seed_sources}

        try:
            with (
                credentials.scoped(req.provider_credentials),
                rc_mod.scoped(runtime_cfg),
                reuse_scope(),
                disable_screen_cache(),
                pin_public_fetches(),
                self._wiki_scope(req),
                recorder.bind(hosted_rec),
                metered() as spent,
            ):
                profile = get_profile(req.model_profile, env=req.provider_credentials)
                reader = (
                    get_profile(req.reader_profile, env=req.provider_credentials)
                    if req.reader_profile
                    else get_profile(profile.reader_profile, env=req.provider_credentials)
                    if profile.reader_profile
                    else None
                )
                use_wiki = self._wiki_service_factory is not None or (
                    self._worker_db is not None and req.requested_by is not None
                )
                interactive = req.wait_for_answers is not None
                idea = req.idea_snapshot
                idea_guidance = (
                    "Use the selected workspace Idea to guide this question within the existing "
                    f"research rules.\n\n{idea['name']}\n\n{idea['instructions']}"
                    if idea
                    else ""
                )
                radar_prompt = ""
                if use_wiki and (
                    req.allowed_tools is None
                    or "data.market.news_radar" in req.allowed_tools
                    or "data_market_news_radar" in req.allowed_tools
                ):
                    radar_prompt = await self._read_radar_prompt()
                turn_guidance = "\n\n".join(filter(None, (radar_prompt, idea_guidance)))
                council_reviewers = (
                    tuple(
                        get_profile(name, env=req.provider_credentials)
                        for name in req.council_reviewers
                    )
                    if req.council and req.council_reviewers
                    else None
                )
                council_chairman = (
                    get_profile(req.council_chairman, env=req.provider_credentials)
                    if req.council and req.council_chairman
                    else None
                )
                traj = await run_research(
                    req.question,
                    profile=profile,
                    reader_profile=reader,
                    history=req.history or None,
                    mode=req.mode,
                    client=self._client,
                    conversation_id=req.session_id,
                    config=runtime_cfg,
                    on_event=on_event,
                    stream_tokens=False,
                    elicit_timeout_s=ASK_USER_TIMEOUT_S if interactive else 0.0,
                    wait_for_answers=req.wait_for_answers,
                    memory=None,
                    evidence=evidence_store,
                    policy=RunPolicy.HOSTED if interactive else RunPolicy.UNATTENDED,
                    sources=seed_sources,
                    turn_guidance=turn_guidance,
                    use_istfin=req.enable_istfin,
                    use_wiki=use_wiki,
                    allow_istfin_unattended=req.enable_istfin,
                    allowed_tools=req.allowed_tools,
                    skill_registry=builtin_skill_registry(),
                    engine=self._search_engine,
                    fetcher=self._fetcher,
                    attachments=req.attachments or None,
                    council=req.council,
                    council_reviewers=council_reviewers,
                    council_chairman=council_chairman,
                )
        finally:
            stop_observe()

        usage_map = dict(traj.get("usage") or spent)
        reported_tokens = _total_tokens(usage_map)
        new_evidence = evidence_store.to_list(since=start_ev_count)
        new_sources = [
            {
                "source_index": int(c["index"]),
                "url": str(c["url"]),
                "title": str(c["title"]),
                "as_of": None,
                "evidence_id": c.get("record"),
                **_citation_pin(c),
            }
            for c in traj.get("citations") or []
            if c.get("url") and (str(c["url"]), c.get("revision_tag") or "") not in prior_keys
        ]

        termination = str(traj.get("termination") or "error")
        completed_ok = termination in ("answer", "budget_report") and bool(traj.get("text"))
        if not completed_ok:
            with credentials.scoped(req.provider_credentials):
                _LOG.warning(
                    "Hosted research run %s stopped without a report (termination=%s, error=%s)",
                    req.run_id,
                    termination,
                    recorder.redact(str(traj.get("error") or "")),
                )
            return EngineRunOutcome(
                status="failed",
                evidence_records=new_evidence,
                new_sources=new_sources,
                token_usage=usage_map,
                reported_tokens=reported_tokens,
                model=str(traj.get("model") or profile.model),
                elapsed_s=float(traj.get("elapsed_s") or 0.0),
                error_code="provider_unavailable",
                error_message="Research stopped before producing a report.",
            )

        all_evidence = [*req.prior_evidence, *new_evidence]
        markdown, citations, data_summary = _build_report_artifacts(req, traj, all_evidence)
        raw_messages = strip_system(traj.get("messages"))
        new_messages = dehydrate_continuation_messages(
            _slice_new_messages(raw_messages, len(req.history))
        )
        return EngineRunOutcome(
            status="completed",
            report_markdown=markdown,
            citations=citations,
            data_summary=data_summary,
            report_summary=normalize_report_summary(traj.get("report_summary")),
            continuation_messages=new_messages,
            evidence_records=new_evidence,
            new_sources=new_sources,
            token_usage=usage_map,
            reported_tokens=reported_tokens,
            decision_checkpoint=(
                hosted_rec.checkpoint.model_dump() if hosted_rec.checkpoint else None
            ),
            ranking_gate=traj.get("ranking_gate"),
            council_trace=traj.get("council_trace"),
            model=str(traj.get("model") or profile.model),
            elapsed_s=float(traj.get("elapsed_s") or 0.0),
        )
