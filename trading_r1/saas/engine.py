# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Hosted research engine wrapping ``run_research`` with per-run scoping and wiki integration."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncEngine

from trading_r1.assembly import builtin_skill_registry
from trading_r1.providers import get_profile
from trading_r1.report.snapshot import snapshot_from_turn
from trading_r1.research import run_research
from trading_r1.runtime.checkpoint import DecisionCheckpoint
from trading_r1.runtime.elicitation import WaitForAnswers
from trading_r1.runtime.evidence import EvidenceStore
from trading_r1.runtime.redact import redact
from trading_r1.runtime.run_state import RunPolicy, strip_system
from trading_r1.saas.attachments import dehydrate_continuation_messages
from trading_r1.saas.db import utc_now
from trading_r1.saas.wiki import query as wiki_query
from trading_r1.saas.wiki.radar import prune_radar_view
from trading_r1.saas.wiki.service import WikiService
from trading_r1.state import credentials
from trading_r1.state import runtime_config as rc_mod
from trading_r1.state.runtime_config import RuntimeConfig
from trading_r1.tools.data.bist import disable_screen_cache
from trading_r1.tools.data.wiki_port import WikiPort, wiki_scope
from trading_r1.tools.web.visit_fetch import pin_public_fetches

EventEmit = Callable[[str, dict[str, Any]], None]
ASK_USER_TIMEOUT_S = 300.0
_LOG = logging.getLogger(__name__)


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
    allowed_tools: tuple[str, ...] | None
    per_run_timeout_s: int
    per_run_tool_limit: int
    provider_credentials: dict[str, str]
    attachments: list[dict[str, Any]] = field(default_factory=list)
    on_evidence: Callable[[dict[str, Any]], None] | None = None
    requested_by: str | None = None
    wait_for_answers: WaitForAnswers | None = None
    idea_snapshot: dict[str, str] | None = None


@dataclass(frozen=True)
class EngineRunOutcome:
    """Normalized execution outcome persisted by the DBOS worker."""

    status: Literal["completed", "failed", "cancelled"]
    report_markdown: str = ""
    citations: list[dict[str, Any]] = field(default_factory=list)
    data_summary: list[dict[str, Any]] = field(default_factory=list)
    continuation_messages: list[dict[str, Any]] = field(default_factory=list)
    evidence_records: list[dict[str, Any]] = field(default_factory=list)
    new_sources: list[dict[str, Any]] = field(default_factory=list)
    token_usage: dict[str, dict[str, int]] = field(default_factory=dict)
    reported_tokens: int = 0
    decision_checkpoint: dict[str, Any] | None = None
    model: str = ""
    elapsed_s: float = 0.0
    error_code: str | None = None
    error_message: str | None = None


def _total_tokens(usage_map: Mapping[str, Mapping[str, Any]]) -> int:
    total = 0
    for row in usage_map.values():
        if isinstance(row, Mapping):
            total += int(row.get("prompt") or 0) + int(row.get("completion") or 0)
    return total


def _citation_pin(source: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if source.get("revision_tag") is not None:
        out["revision_tag"] = str(source["revision_tag"])
    if source.get("wiki_source_revision_id") is not None:
        out["wiki_source_revision_id"] = str(source["wiki_source_revision_id"])
    return out


def _seed_source(source: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "index": int(source["source_index"]),
        "url": str(source["url"]),
        "title": str(source["title"]),
        "record": source.get("evidence_id"),
        **_citation_pin(source),
    }


def _slice_new_messages(
    messages: list[dict[str, Any]], prior_history_len: int
) -> list[dict[str, Any]]:
    if prior_history_len <= 0:
        return list(messages)
    if len(messages) >= prior_history_len:
        return list(messages[prior_history_len:])
    return list(messages)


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
        data_earlier=bool(req.prior_evidence),
    )
    by_index = {
        int(c["index"]): c
        for c in traj.get("citations") or []
        if isinstance(c, dict) and c.get("index") is not None
    }
    by_url = {
        str(c["url"]): c
        for c in traj.get("citations") or []
        if isinstance(c, dict) and c.get("url")
    }
    citations = []
    for src in snap.sources:
        meta = by_index.get(src.index) or by_url.get(src.url) or {}
        citations.append(
            {
                "index": src.index,
                "url": src.url,
                "title": src.title,
                "evidence_id": meta.get("record"),
                **_citation_pin(meta),
            }
        )
    data_summary = [
        {
            "evidence_id": row.evidence,
            "call": row.call,
            "source": row.source,
            "as_of": row.as_of,
            "ok": row.ok,
        }
        for row in snap.data
    ]
    return replace(snap, data=(), data_earlier=False).markdown(), citations, data_summary


class HostedResearchEngine:
    """Adapter around ``trading_r1.research.run_research`` with per-run scoping."""

    def __init__(
        self,
        *,
        client: Any | None = None,
        search_engine: Any | None = None,
        fetcher: Any | None = None,
        worker_db: AsyncEngine | None = None,
        wiki_service_factory: Callable[[EngineRunRequest], WikiPort] | None = None,
        runtime_config: RuntimeConfig | None = None,
    ) -> None:
        self._client = client
        self._search_engine = search_engine
        self._fetcher = fetcher
        self._worker_db = worker_db
        self._wiki_service_factory = wiki_service_factory
        self._runtime_config = runtime_config

    async def _read_radar_prompt(self) -> str:
        if self._worker_db is None:
            return ""
        try:
            async with self._worker_db.begin() as conn:
                row = await wiki_query.read_catalyst_radar(conn)
            if not row:
                return ""
            view = prune_radar_view(row, utc_now())
            return str(view.get("rendered_prompt") or "")
        except Exception:  # noqa: BLE001
            _LOG.warning("Failed to read catalyst radar for turn prompt", exc_info=True)
            return ""

    def _wiki_scope(self, req: EngineRunRequest) -> Any:
        if self._wiki_service_factory is not None:
            return wiki_scope(self._wiki_service_factory(req))
        if self._worker_db is not None and req.requested_by is not None:
            return wiki_scope(WikiService(self._worker_db))
        return nullcontext()

    async def execute(
        self,
        req: EngineRunRequest,
        on_event: EventEmit,
    ) -> EngineRunOutcome:
        base_cfg = (
            self._runtime_config
            if self._runtime_config is not None
            else (
                rc_mod.load_runtime_config(env=req.provider_credentials)
                if req.provider_credentials.get("TR1_CONFIG")
                else RuntimeConfig()
            )
        )
        runtime_cfg = base_cfg.model_copy(
            update={
                "limits": base_cfg.limits.model_copy(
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
                disable_screen_cache(),
                pin_public_fetches(),
                self._wiki_scope(req),
            ):
                profile = get_profile(req.model_profile, env=req.provider_credentials)
                reader = (
                    get_profile(req.reader_profile, env=req.provider_credentials)
                    if req.reader_profile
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
                    elicit_timeout_s=ASK_USER_TIMEOUT_S if interactive else 0.0,
                    wait_for_answers=req.wait_for_answers,
                    evidence=evidence_store,
                    policy=RunPolicy.HOSTED if interactive else RunPolicy.UNATTENDED,
                    sources=seed_sources,
                    turn_guidance=turn_guidance,
                    use_istfin=req.enable_istfin,
                    use_wiki=use_wiki,
                    allowed_tools=req.allowed_tools,
                    skill_registry=builtin_skill_registry(),
                    engine=self._search_engine,
                    fetcher=self._fetcher,
                    attachments=req.attachments or None,
                    checkpoint=checkpoint,
                )
        finally:
            stop_observe()

        usage_map = dict(traj.get("usage") or {})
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
                    redact(str(traj.get("error") or "")),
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
        final_checkpoint = traj.get("checkpoint")
        return EngineRunOutcome(
            status="completed",
            report_markdown=markdown,
            citations=citations,
            data_summary=data_summary,
            continuation_messages=new_messages,
            evidence_records=new_evidence,
            new_sources=new_sources,
            token_usage=usage_map,
            reported_tokens=reported_tokens,
            decision_checkpoint=(
                final_checkpoint.model_dump()
                if isinstance(final_checkpoint, DecisionCheckpoint)
                else None
            ),
            model=str(traj.get("model") or profile.model),
            elapsed_s=float(traj.get("elapsed_s") or 0.0),
        )
