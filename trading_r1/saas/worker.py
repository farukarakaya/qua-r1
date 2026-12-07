# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""DBOS worker lifecycle, partitioned queue execution, cooperative cancellation, and recovery."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import copy
import dataclasses
import logging
import threading
from collections import deque
from dataclasses import dataclass
from datetime import timedelta
from functools import partial
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from dbos import DBOS, DBOSClient, DBOSConfig, EnqueueOptions, WorkflowHandle
from sqlalchemy.dialects import postgresql as pg
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from trading_r1 import __version__
from trading_r1.providers.usage import TokenBudget, TokenBudgetExceeded, bounded, metered
from trading_r1.runtime.session.recorder import failure_text, redact
from trading_r1.runtime.sources import source_event_revision
from trading_r1.saas.attachments import attachment_to_content_block, hydrate_history_messages
from trading_r1.saas.config import HostedConfig
from trading_r1.saas.db import (
    create_hosted_async_engine,
    ensure_and_lock_quota_period,
    normalize_sqlalchemy_url,
    utc_now,
    workspace_tx,
)
from trading_r1.saas.engine import (
    EngineRunOutcome,
    EngineRunRequest,
    HostedResearchEngine,
    ResearchEngine,
    StubResearchEngine,
    _total_tokens,
)
from trading_r1.saas.events import PROVIDER_FAILURE_MESSAGE, sanitize_event, sanitize_questions
from trading_r1.saas.models import (
    evidence_records,
    reports,
    run_attachments,
    run_events,
    runs,
    session_attachments,
    session_sources,
    sessions,
    workspace_quota_periods,
)
from trading_r1.saas.wiki.jobs import (
    register_crawl_workflows,
    register_refresh_workflow,
)
from trading_r1.state import credentials

_LOG = logging.getLogger(__name__)

RESEARCH_WORKFLOW_NAME = "qua_research_run"
RESEARCH_STEP_NAME = "qua_execute_research_step"


def workflow_id_for(workspace_id: UUID | str, run_id: UUID | str) -> str:
    return f"qua:{workspace_id}:{run_id}"


def enqueue_run_in_transaction(
    sync_conn: sa.Connection,
    dbos_client: DBOSClient,
    *,
    queue_name: str,
    workspace_id: UUID | str,
    run_id: UUID | str,
) -> WorkflowHandle[Any]:
    """Enqueue a research workflow atomically inside the caller's PostgreSQL transaction."""
    opts: EnqueueOptions = {
        "workflow_name": RESEARCH_WORKFLOW_NAME,
        "queue_name": queue_name,
        "workflow_id": workflow_id_for(workspace_id, run_id),
        "queue_partition_key": str(workspace_id),
    }
    return dbos_client.enqueue_in_transaction(sync_conn, opts, str(workspace_id), str(run_id))


@dataclass
class WorkerRuntime:
    """Shared configuration and engine dependency held by the DBOS worker process."""

    config: HostedConfig
    engine_factory: Any
    wiki_client: DBOSClient | None = None
    crawl_workflows: tuple[Any, ...] | None = None


_ACTIVE_RUNTIME: WorkerRuntime | None = None
_RECONCILER: tuple[threading.Event, threading.Thread] | None = None


def build_research_engine(
    config: HostedConfig,
    *,
    worker_db: AsyncEngine | None = None,
) -> ResearchEngine:
    if config.engine_mode == "stub":
        return StubResearchEngine()
    return HostedResearchEngine(
        worker_db=worker_db,
    )


async def _append_events(
    conn: AsyncConnection,
    *,
    workspace_id: UUID,
    run_id: UUID,
    items: list[tuple[str, dict[str, Any]]],
) -> int:
    if not items:
        return 0
    max_seq = await conn.scalar(
        sa.select(sa.func.coalesce(sa.func.max(run_events.c.seq), 0)).where(
            run_events.c.workspace_id == workspace_id,
            run_events.c.run_id == run_id,
        )
    )
    seq = int(max_seq or 0)
    now = utc_now()
    rows = []
    for kind, data in items:
        seq += 1
        rows.append(
            {
                "workspace_id": workspace_id,
                "run_id": run_id,
                "seq": seq,
                "kind": kind,
                "data": data,
                "created_at": now,
            }
        )
    await conn.execute(pg.insert(run_events).values(rows))
    return seq


async def _wait_for_answers(
    db: AsyncEngine,
    workspace_id: UUID,
    run_id: UUID,
    poll_s: float,
    questions: list[dict[str, Any]],
    timeout_s: float,
) -> list[dict[str, Any]]:
    scope = (runs.c.workspace_id == workspace_id, runs.c.id == run_id)
    select = (
        sa.select(runs.c.status, runs.c.cancel_requested_at, runs.c.clarification)
        .where(*scope)
        .with_for_update()
    )
    update = sa.update(runs).where(*scope)
    request_id = uuid4().hex
    expires_at = utc_now() + timedelta(seconds=timeout_s)
    clarification = {
        "request_id": request_id,
        "expires_at": expires_at.isoformat(),
        "questions": sanitize_questions(questions),
    }
    async with workspace_tx(db, workspace_id) as conn:
        row = (await conn.execute(select)).one_or_none()
        if row is None or row.status != "running" or row.cancel_requested_at is not None:
            raise asyncio.CancelledError
        await conn.execute(update.values(clarification=clarification))
        await _append_events(
            conn, workspace_id=workspace_id, run_id=run_id, items=[("clarification_changed", {})]
        )

    try:
        while True:
            delay = max(0.0, (expires_at - utc_now()).total_seconds())
            await asyncio.sleep(min(poll_s, delay))
            async with workspace_tx(db, workspace_id) as conn:
                row = (await conn.execute(select)).one_or_none()
                if row is None or row.status != "running" or row.cancel_requested_at is not None:
                    raise asyncio.CancelledError
                current = row.clarification
                if not isinstance(current, dict) or current.get("request_id") != request_id:
                    return []
                answers = current.get("answers")
                if answers is not None or utc_now() >= expires_at:
                    await conn.execute(update.values(clarification=None))
                    await _append_events(
                        conn,
                        workspace_id=workspace_id,
                        run_id=run_id,
                        items=[("clarification_changed", {})],
                    )
                    return answers or []
    except Exception as exc:
        _LOG.warning("Clarification polling failed for run %s (%s).", run_id, type(exc).__name__)
        with contextlib.suppress(Exception):
            async with workspace_tx(db, workspace_id) as conn:
                row = (await conn.execute(select)).one_or_none()
                if (
                    row is not None
                    and isinstance(row.clarification, dict)
                    and row.clarification.get("request_id") == request_id
                ):
                    await conn.execute(update.values(clarification=None))
                    await _append_events(
                        conn,
                        workspace_id=workspace_id,
                        run_id=run_id,
                        items=[("clarification_changed", {})],
                    )
        return []


async def _persist_live_items(
    conn: AsyncConnection,
    *,
    workspace_id: UUID,
    session_id: UUID,
    run_id: UUID,
    items: list[tuple[str, Any]],
    id_remap: dict[str, str],
) -> None:
    """Persist evidence records and session sources before the run events that reference them."""
    if not items:
        return
    sess_row = (
        (
            await conn.execute(
                sa.select(sessions.c.next_evidence_num)
                .where(sessions.c.workspace_id == workspace_id, sessions.c.id == session_id)
                .with_for_update()
            )
        )
        .mappings()
        .one()
    )
    next_ev_num = int(sess_row["next_evidence_num"])
    now = utc_now()
    ev_rows: list[dict[str, Any]] = []
    events_batch: list[tuple[str, dict[str, Any]]] = []

    for item_type, payload in items:
        if item_type == "evidence":
            old_id = str(payload["id"])
            if old_id in id_remap:
                continue
            new_id = f"e{next_ev_num}"
            next_ev_num += 1
            id_remap[old_id] = new_id
            mapped_inputs = [id_remap.get(str(i), str(i)) for i in (payload.get("inputs") or [])]
            ev_rows.append(
                {
                    "workspace_id": workspace_id,
                    "session_id": session_id,
                    "evidence_id": new_id,
                    "run_id": run_id,
                    "tool": str(payload.get("tool") or ""),
                    "args": payload.get("args") or {},
                    "payload": payload.get("payload") or {},
                    "output": str(payload.get("output") or ""),
                    "inputs": mapped_inputs,
                    "provenance": payload.get("provenance") or {},
                    "recorded_at": now,
                }
            )
        elif item_type == "event":
            kind, data = payload
            if kind == "record" and data.get("id"):
                data = {**data, "id": id_remap.get(str(data["id"]), str(data["id"]))}
            elif kind == "source" and data.get("url"):
                data = dict(data)
                revision_tag = data.pop("revision_tag", None)
                revision_id = data.pop("wiki_source_revision_id", None)
                await conn.execute(
                    pg.insert(session_sources)
                    .values(
                        workspace_id=workspace_id,
                        session_id=session_id,
                        source_index=int(data.get("index") or 0),
                        url=str(data["url"]),
                        title=str(data.get("title") or data["url"]),
                        published_at=None,
                        as_of=data.get("as_of"),
                        evidence_id=None,
                        revision_tag=revision_tag,
                        wiki_source_revision_id=revision_id,
                        first_run_id=run_id,
                        created_at=now,
                    )
                    .on_conflict_do_nothing()
                )
            events_batch.append((kind, data))

    if ev_rows:
        await conn.execute(pg.insert(evidence_records).values(ev_rows))
        await conn.execute(
            sa.update(sessions)
            .where(sessions.c.workspace_id == workspace_id, sessions.c.id == session_id)
            .values(next_evidence_num=next_ev_num, updated_at=now)
        )
    if events_batch:
        await _append_events(conn, workspace_id=workspace_id, run_id=run_id, items=events_batch)


async def _flush_live_batch(
    db: AsyncEngine,
    workspace_id: UUID,
    session_id: UUID,
    run_id: UUID,
    items: list[tuple[str, Any]],
    id_remap: dict[str, str],
) -> None:
    if not items:
        return
    working_remap = dict(id_remap)
    async with workspace_tx(db, workspace_id) as conn:
        status = await conn.scalar(
            sa.select(runs.c.status)
            .where(runs.c.workspace_id == workspace_id, runs.c.id == run_id)
            .with_for_update()
        )
        if status == "running":
            await _persist_live_items(
                conn,
                workspace_id=workspace_id,
                session_id=session_id,
                run_id=run_id,
                items=items,
                id_remap=working_remap,
            )
    id_remap.update(working_remap)


async def _settle_quota(
    conn: AsyncConnection,
    *,
    workspace_id: UUID,
    run_row: sa.RowMapping,
    settled_amount: int,
    usage_status: str,
    token_usage: dict[str, Any] | None,
) -> None:
    if run_row["settled_at"] is not None:
        return
    period_row = await ensure_and_lock_quota_period(
        conn, workspace_id, run_row["quota_period_start"]
    )
    reserved_amt = int(run_row["reserved_amount"])
    new_reserved = max(0, int(period_row["reserved"]) - reserved_amt)
    new_used = int(period_row["used"]) + max(0, int(settled_amount))
    await conn.execute(
        sa.update(workspace_quota_periods)
        .where(
            workspace_quota_periods.c.workspace_id == workspace_id,
            workspace_quota_periods.c.period_start == run_row["quota_period_start"],
        )
        .values(reserved=new_reserved, used=new_used)
    )
    await conn.execute(
        sa.update(runs)
        .where(
            runs.c.workspace_id == workspace_id,
            runs.c.id == run_row["id"],
            runs.c.settled_at.is_(None),
        )
        .values(
            settled_amount=max(0, int(settled_amount)),
            settled_at=utc_now(),
            usage_status=usage_status,
            token_usage=token_usage,
        )
    )


async def _finish_unfinished_run(
    conn: AsyncConnection,
    config: HostedConfig,
    run_row: sa.RowMapping,
    *,
    cancelled: bool = False,
) -> str:
    """Settle a run that can no longer be completed by the original attempt."""
    workspace_id, run_id = run_row["workspace_id"], run_row["id"]
    started = run_row["status"] == "running"
    cancelled = cancelled or run_row["cancel_requested_at"] is not None
    status = "cancelled" if cancelled else "interrupted"
    code = "cancelled" if cancelled else "worker_interrupted"
    message = (
        "Run cancelled by user."
        if cancelled
        else "Worker stopped before saving a report. Retry to start a new run."
    )
    charge = 0
    if started:
        reserved = int(run_row["reserved_amount"])
        if reserved > 0:
            charge = (
                reserved
                if config.engine_mode == "research"
                else min(reserved, config.conservative_cancel_cost)
            )
        else:
            charge = config.conservative_cancel_cost
    await _settle_quota(
        conn,
        workspace_id=workspace_id,
        run_row=run_row,
        settled_amount=charge,
        usage_status="unknown" if started else "reported",
        token_usage=run_row["token_usage"],
    )
    await conn.execute(
        sa.update(runs)
        .where(runs.c.workspace_id == workspace_id, runs.c.id == run_id)
        .values(
            status=status,
            error_code=code,
            error_message=message,
            clarification=None,
            finished_at=utc_now(),
        )
    )
    items = [] if cancelled else [("error", {"code": code, "message": message})]
    items.append(("done", {"status": status, "report_available": False, "error_code": code}))
    await _append_events(conn, workspace_id=workspace_id, run_id=run_id, items=items)
    return status


async def _claim_or_recover(
    db: AsyncEngine,
    config: HostedConfig,
    workspace_id: UUID,
    run_id: UUID,
) -> EngineRunRequest | str:
    """Claim a queued run, or resolve terminal/crashed/pre-cancelled states idempotently."""
    async with workspace_tx(db, workspace_id) as conn:
        run_row = (
            (
                await conn.execute(
                    sa.select(runs)
                    .where(runs.c.workspace_id == workspace_id, runs.c.id == run_id)
                    .with_for_update()
                )
            )
            .mappings()
            .first()
        )
        if run_row is None:
            return "missing"

        status = str(run_row["status"])
        if status in ("completed", "failed", "interrupted", "cancelled"):
            return status

        if status == "running" or run_row["cancel_requested_at"] is not None:
            return await _finish_unfinished_run(conn, config, run_row)

        session_id: UUID = run_row["session_id"]
        sess_row = (
            (
                await conn.execute(
                    sa.select(sessions)
                    .where(sessions.c.workspace_id == workspace_id, sessions.c.id == session_id)
                    .with_for_update()
                )
            )
            .mappings()
            .one()
        )

        completed_q = sa.select(runs.c.continuation_messages).where(
            runs.c.workspace_id == workspace_id,
            runs.c.session_id == session_id,
            runs.c.status == "completed",
            runs.c.session_seq < run_row["session_seq"],
        )
        through_seq = sess_row["compaction_through_seq"]
        history: list[dict[str, Any]] = []
        if sess_row["compaction_summary"]:
            history.extend(list(sess_row["compaction_summary"]))
        if through_seq is not None:
            completed_q = completed_q.where(runs.c.session_seq > int(through_seq))
        completed_q = completed_q.order_by(runs.c.session_seq.asc())
        for (msgs,) in (await conn.execute(completed_q)).all():
            if isinstance(msgs, list):
                history.extend(msgs)

        run_att_rows = (
            (
                await conn.execute(
                    sa.select(run_attachments.c.attachment_id)
                    .where(
                        run_attachments.c.workspace_id == workspace_id,
                        run_attachments.c.run_id == run_id,
                    )
                    .order_by(run_attachments.c.position.asc())
                )
            )
            .scalars()
            .all()
        )
        needed_att_ids: set[UUID] = set(run_att_rows)
        for msg in history:
            content = msg.get("content")
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "attachment_ref":
                        with contextlib.suppress(ValueError):
                            needed_att_ids.add(UUID(str(block.get("attachment_id") or "")))
        att_by_id: dict[str, sa.RowMapping] = {}
        if needed_att_ids:
            att_rows = (
                (
                    await conn.execute(
                        sa.select(session_attachments).where(
                            session_attachments.c.workspace_id == workspace_id,
                            session_attachments.c.session_id == session_id,
                            session_attachments.c.id.in_(list(needed_att_ids)),
                        )
                    )
                )
                .mappings()
                .all()
            )
            att_by_id = {str(a["id"]): a for a in att_rows}
        history = hydrate_history_messages(history, att_by_id)
        run_att_blocks = [
            attachment_to_content_block(att_by_id[str(aid)])
            for aid in run_att_rows
            if str(aid) in att_by_id
        ]

        ev_rows = (
            (
                await conn.execute(
                    sa.select(evidence_records)
                    .where(
                        evidence_records.c.workspace_id == workspace_id,
                        evidence_records.c.session_id == session_id,
                    )
                    .order_by(
                        evidence_records.c.recorded_at.asc(),
                        evidence_records.c.evidence_id.asc(),
                    )
                )
            )
            .mappings()
            .all()
        )
        prior_evidence = [
            {
                "id": r["evidence_id"],
                "tool": r["tool"],
                "args": r["args"],
                "payload": r["payload"],
                "output": r["output"],
                "inputs": r["inputs"],
                "provenance": r["provenance"],
                "run": str(r["run_id"]),
                "recorded_at": r["recorded_at"].isoformat(),
            }
            for r in ev_rows
        ]

        src_rows = (
            (
                await conn.execute(
                    sa.select(session_sources)
                    .where(
                        session_sources.c.workspace_id == workspace_id,
                        session_sources.c.session_id == session_id,
                    )
                    .order_by(session_sources.c.source_index.asc())
                )
            )
            .mappings()
            .all()
        )
        prior_sources = [
            {
                "source_index": int(s["source_index"]),
                "url": s["url"],
                "title": s["title"],
                "as_of": s["as_of"],
                "evidence_id": s["evidence_id"],
                "revision_tag": s["revision_tag"],
                "wiki_source_revision_id": (
                    str(s["wiki_source_revision_id"]) if s["wiki_source_revision_id"] else None
                ),
            }
            for s in src_rows
        ]

        now = utc_now()
        await conn.execute(
            sa.update(runs)
            .where(runs.c.workspace_id == workspace_id, runs.c.id == run_id)
            .values(status="running", started_at=now)
        )
        await _append_events(
            conn,
            workspace_id=workspace_id,
            run_id=run_id,
            items=[
                (
                    "run_start",
                    {
                        "version": "0.1",
                        "question": redact(str(run_row["question"])),
                        "mode": run_row["mode"],
                    },
                )
            ],
        )

        profile_snap = dict(run_row["profile_snapshot"] or {})
        reserved_amt = int(run_row["reserved_amount"])
        return EngineRunRequest(
            workspace_id=str(workspace_id),
            session_id=str(session_id),
            run_id=str(run_id),
            question=str(run_row["question"]),
            mode=str(run_row["mode"]),
            idea_snapshot=run_row["idea_snapshot"],
            history=history,
            prior_evidence=prior_evidence,
            next_evidence_num=int(sess_row["next_evidence_num"]),
            prior_sources=prior_sources,
            decision_checkpoint=sess_row["decision_checkpoint"],
            model_profile=str(profile_snap.get("profile") or config.model_profile),
            reader_profile=profile_snap.get("reader_profile") or config.reader_profile,
            council=bool(profile_snap.get("council", False)),
            council_reviewers=tuple(profile_snap.get("council_reviewers") or ()),
            council_chairman=profile_snap.get("council_chairman"),
            enable_istfin=bool(profile_snap.get("enable_istfin", config.enable_istfin)),
            allowed_tools=tuple(profile_snap.get("allowed_tools") or config.allowed_tools),
            per_run_timeout_s=config.per_run_timeout_s,
            per_run_tool_limit=config.per_run_tool_limit,
            per_run_token_limit=reserved_amt if reserved_amt > 0 else config.per_run_token_limit,
            provider_credentials=dict(config.provider_credentials),
            attachments=run_att_blocks,
            requested_by=str(run_row["requested_by"]),
        )


async def _is_cancel_requested(db: AsyncEngine, workspace_id: UUID, run_id: UUID) -> bool:
    async with workspace_tx(db, workspace_id) as conn:
        val = await conn.scalar(
            sa.select(runs.c.cancel_requested_at).where(
                runs.c.workspace_id == workspace_id, runs.c.id == run_id
            )
        )
        return val is not None


async def _finalize_run(
    db: AsyncEngine,
    config: HostedConfig,
    workspace_id: UUID,
    run_id: UUID,
    *,
    final_status: str,
    outcome: EngineRunOutcome | None,
    live_usage: dict[str, dict[str, int]],
    leftover_items: list[tuple[str, Any]],
    id_remap: dict[str, str],
    error_code: str | None = None,
    error_message: str | None = None,
    token_budget: TokenBudget | None = None,
) -> str:
    now = utc_now()
    async with workspace_tx(db, workspace_id) as conn:
        run_row = (
            (
                await conn.execute(
                    sa.select(runs)
                    .where(runs.c.workspace_id == workspace_id, runs.c.id == run_id)
                    .with_for_update()
                )
            )
            .mappings()
            .first()
        )
        if run_row is None:
            return "missing"
        if run_row["status"] != "running":
            return str(run_row["status"])

        if run_row["cancel_requested_at"] is not None:
            final_status, error_code, error_message = (
                "cancelled",
                "cancelled",
                "Run cancelled by user.",
            )

        session_id: UUID = run_row["session_id"]
        if leftover_items:
            await _persist_live_items(
                conn,
                workspace_id=workspace_id,
                session_id=session_id,
                run_id=run_id,
                items=leftover_items,
                id_remap=id_remap,
            )

        sess_row = (
            (
                await conn.execute(
                    sa.select(sessions)
                    .where(sessions.c.workspace_id == workspace_id, sessions.c.id == session_id)
                    .with_for_update()
                )
            )
            .mappings()
            .one()
        )

        ev_list = list(outcome.evidence_records) if outcome else []
        remaining_ev = [("evidence", rec) for rec in ev_list if str(rec["id"]) not in id_remap]
        if remaining_ev:
            await _persist_live_items(
                conn,
                workspace_id=workspace_id,
                session_id=session_id,
                run_id=run_id,
                items=remaining_ev,
                id_remap=id_remap,
            )

        src_list = list(outcome.new_sources) if outcome else []
        if src_list:
            existing_src_rows = (
                await conn.execute(
                    sa.select(
                        session_sources.c.source_index,
                        session_sources.c.url,
                        session_sources.c.revision_tag,
                    ).where(
                        session_sources.c.workspace_id == workspace_id,
                        session_sources.c.session_id == session_id,
                    )
                )
            ).all()
            existing_by_url_rev = {
                (str(r.url), str(r.revision_tag or "")): int(r.source_index)
                for r in existing_src_rows
            }
            for src in src_list:
                ev_ref = src.get("evidence_id")
                mapped_ref = id_remap.get(str(ev_ref), ev_ref) if ev_ref else None
                src_url = str(src["url"])
                rev_tag = src.get("revision_tag")
                rev_id = src.get("wiki_source_revision_id")
                url_rev_key = (src_url, str(rev_tag or ""))
                target_idx = existing_by_url_rev.get(url_rev_key)
                if target_idx is not None:
                    await conn.execute(
                        sa.update(session_sources)
                        .where(
                            session_sources.c.workspace_id == workspace_id,
                            session_sources.c.session_id == session_id,
                            session_sources.c.source_index == target_idx,
                        )
                        .values(
                            revision_tag=rev_tag,
                            wiki_source_revision_id=rev_id,
                            as_of=sa.func.coalesce(session_sources.c.as_of, src.get("as_of")),
                            evidence_id=sa.func.coalesce(session_sources.c.evidence_id, mapped_ref),
                        )
                    )
                    continue
                src_idx = int(src["source_index"])
                insert = pg.insert(session_sources).values(
                    workspace_id=workspace_id,
                    session_id=session_id,
                    source_index=src_idx,
                    url=src_url,
                    title=str(src["title"]),
                    published_at=None,
                    as_of=src.get("as_of"),
                    evidence_id=mapped_ref,
                    revision_tag=rev_tag,
                    wiki_source_revision_id=rev_id,
                    first_run_id=run_id,
                    created_at=now,
                )
                await conn.execute(
                    insert.on_conflict_do_update(
                        index_elements=["workspace_id", "session_id", "source_index"],
                        set_={
                            "url": src_url,
                            "revision_tag": insert.excluded.revision_tag,
                            "wiki_source_revision_id": insert.excluded.wiki_source_revision_id,
                            "as_of": sa.func.coalesce(session_sources.c.as_of, src.get("as_of")),
                            "evidence_id": sa.func.coalesce(
                                session_sources.c.evidence_id, mapped_ref
                            ),
                        },
                    )
                )
                existing_by_url_rev[url_rev_key] = src_idx

        usage_map = outcome.token_usage if (outcome and outcome.token_usage) else live_usage
        reported = outcome.reported_tokens if outcome else _total_tokens(live_usage)
        if token_budget is not None and token_budget.attempted:
            settled = max(reported, token_budget.charged)
            usage_status = "unknown" if token_budget.unknown else "reported"
        elif reported == 0 and (usage_map or final_status in ("cancelled", "failed")):
            reserved = int(run_row["reserved_amount"])
            settled = (
                min(reserved, config.conservative_cancel_cost)
                if reserved > 0
                else config.conservative_cancel_cost
            )
            usage_status = "unknown"
        else:
            settled = reported
            usage_status = "reported"

        await _settle_quota(
            conn,
            workspace_id=workspace_id,
            run_row=run_row,
            settled_amount=settled,
            usage_status=usage_status,
            token_usage=usage_map,
        )

        if final_status == "completed" and outcome is not None:
            citations = [
                {
                    **c,
                    "evidence_id": (
                        id_remap.get(str(c["evidence_id"]), c["evidence_id"])
                        if c.get("evidence_id")
                        else None
                    ),
                }
                for c in outcome.citations
            ]
            data_summary = [
                {
                    **row,
                    "evidence_id": id_remap.get(str(row["evidence_id"]), row["evidence_id"])
                    if row.get("evidence_id")
                    else "",
                }
                for row in outcome.data_summary
            ]
            await conn.execute(
                pg.insert(reports)
                .values(
                    workspace_id=workspace_id,
                    run_id=run_id,
                    body_markdown=outcome.report_markdown,
                    citations=citations,
                    data_summary=data_summary,
                    summary=outcome.report_summary,
                    model=outcome.model
                    or str((run_row["profile_snapshot"] or {}).get("profile") or ""),
                    mode=str(run_row["mode"]),
                    elapsed_s=outcome.elapsed_s,
                    created_at=now,
                )
                .on_conflict_do_nothing(index_elements=["workspace_id", "run_id"])
            )
            sess_updates: dict[str, Any] = {
                "context_version": int(sess_row["context_version"]) + 1,
                "updated_at": now,
            }
            if outcome.decision_checkpoint is not None:
                sess_updates["decision_checkpoint"] = outcome.decision_checkpoint
            await conn.execute(
                sa.update(sessions)
                .where(sessions.c.workspace_id == workspace_id, sessions.c.id == session_id)
                .values(**sess_updates)
            )
            run_updates: dict[str, Any] = {
                "status": "completed",
                "continuation_messages": outcome.continuation_messages,
                "clarification": None,
                "error_code": None,
                "error_message": None,
                "finished_at": now,
            }
            snap = dict(run_row["profile_snapshot"] or {})
            if outcome.ranking_gate is not None:
                gate = copy.deepcopy(outcome.ranking_gate)
                for candidate in gate["candidates"]:
                    for check in candidate["checks"]:
                        if eid := check.get("evidence_id"):
                            check["evidence_id"] = id_remap.get(eid, eid)
                snap["ranking_gate"] = gate
                run_updates["profile_snapshot"] = snap
            if outcome.council_trace is not None:
                trace = dict(outcome.council_trace)
                if trace.get("verified_evidence_ids"):
                    trace["verified_evidence_ids"] = [
                        id_remap.get(str(eid), str(eid)) for eid in trace["verified_evidence_ids"]
                    ]
                if trace.get("follow_up_outcomes"):
                    trace["follow_up_outcomes"] = [
                        {
                            **item,
                            "evidence_id": (
                                id_remap.get(str(item["evidence_id"]), str(item["evidence_id"]))
                                if item.get("evidence_id")
                                else None
                            ),
                        }
                        for item in trace["follow_up_outcomes"]
                        if isinstance(item, dict)
                    ]
                snap["council_trace"] = trace
                run_updates["profile_snapshot"] = snap
            await conn.execute(
                sa.update(runs)
                .where(runs.c.workspace_id == workspace_id, runs.c.id == run_id)
                .values(**run_updates)
            )
        else:
            await conn.execute(
                sa.update(runs)
                .where(runs.c.workspace_id == workspace_id, runs.c.id == run_id)
                .values(
                    status=final_status,
                    error_code=error_code,
                    error_message=error_message,
                    clarification=None,
                    finished_at=now,
                )
            )

        terminal_events: list[tuple[str, dict[str, Any]]] = []
        if final_status != "completed" and error_message:
            terminal_events.append(
                ("error", {"code": error_code or "provider_unavailable", "message": error_message})
            )
        terminal_events.append(
            (
                "done",
                {
                    "status": final_status,
                    "report_available": final_status == "completed",
                    "error_code": error_code,
                },
            )
        )
        await _append_events(conn, workspace_id=workspace_id, run_id=run_id, items=terminal_events)
        return final_status


async def execute_run_async(runtime: WorkerRuntime, workspace_id: str, run_id: str) -> str:
    """Async execution body for one DBOS research step."""
    wid = UUID(workspace_id)
    rid = UUID(run_id)
    db = create_hosted_async_engine(
        runtime.config.effective_worker_url(),
        poolclass=sa.pool.NullPool,
    )
    try:
        claimed = await _claim_or_recover(db, runtime.config, wid, rid)
        if isinstance(claimed, str):
            return claimed

        sid = UUID(claimed.session_id)
        pending_q: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
        id_remap: dict[str, str] = {}

        def on_evidence(rec_dict: dict[str, Any]) -> None:
            pending_q.put_nowait(("evidence", rec_dict))

        def on_event(kind: str, data: dict[str, Any]) -> None:
            if kind in ("run_start", "error", "done"):
                return
            sanitized = sanitize_event(kind, data)
            if sanitized is not None:
                if kind == "source":
                    revision_tag, revision_id = source_event_revision()
                    if revision_tag is not None or revision_id is not None:
                        _, clean = sanitized
                        sanitized = (
                            kind,
                            {
                                **clean,
                                "revision_tag": revision_tag,
                                "wiki_source_revision_id": revision_id,
                            },
                        )
                pending_q.put_nowait(("event", sanitized))

        def drain() -> list[tuple[str, Any]]:
            out: list[tuple[str, Any]] = []
            while True:
                try:
                    out.append(pending_q.get_nowait())
                except asyncio.QueueEmpty:
                    return out

        req = dataclasses.replace(
            claimed,
            on_evidence=on_evidence,
            wait_for_answers=partial(_wait_for_answers, db, wid, rid, runtime.config.cancel_poll_s),
        )
        if (
            runtime.engine_factory is build_research_engine
            and runtime.config.engine_mode == "research"
        ):
            engine = build_research_engine(runtime.config, worker_db=db)
        else:
            engine = runtime.engine_factory(runtime.config)
        limit = (
            claimed.per_run_token_limit
            if claimed.per_run_token_limit is not None
            else runtime.config.per_run_token_limit
        )
        outcome = None
        error_code = error_message = None
        final_status = "failed"
        budget_ctx = bounded(limit) if limit is not None else contextlib.nullcontext(None)
        with metered() as live_usage, budget_ctx as token_budget:
            task = asyncio.create_task(engine.execute(req, on_event))
            try:
                while not task.done():
                    await asyncio.sleep(min(runtime.config.cancel_poll_s, 0.15))
                    batch = drain()
                    if batch:
                        await _flush_live_batch(db, wid, sid, rid, batch, id_remap)
                    if await _is_cancel_requested(db, wid, rid):
                        final_status = "cancelled"
                        break
                    if (
                        limit is not None
                        and max(
                            token_budget.charged if token_budget is not None else 0,
                            _total_tokens(live_usage),
                        )
                        > limit
                    ):
                        error_code = "token_limit_exceeded"
                        break
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        if final_status == "cancelled":
            error_code, error_message = "cancelled", "Run cancelled by user."
        elif error_code or isinstance(
            None if task.cancelled() else task.exception(), TokenBudgetExceeded
        ):
            error_code = "token_limit_exceeded"
            error_message = "Run reached its token limit."
        elif task.cancelled():
            final_status, error_code, error_message = "cancelled", "cancelled", "Run cancelled."
        elif (exc := task.exception()) is not None:
            with credentials.scoped(claimed.provider_credentials):
                _LOG.warning("Research run %s failed: %s", rid, failure_text(exc))
            error_code = "provider_unavailable"
            error_message = PROVIDER_FAILURE_MESSAGE
        else:
            outcome = task.result()
            final_status = outcome.status
            error_code = outcome.error_code
            # Engine messages may contain upstream details. The hosted API publishes safe copy.
            if final_status == "cancelled" and error_code == "cancelled":
                error_message = "Run cancelled."
            elif error_code:
                error_message = PROVIDER_FAILURE_MESSAGE
        return await _finalize_run(
            db,
            runtime.config,
            wid,
            rid,
            final_status=final_status,
            outcome=outcome,
            live_usage=live_usage,
            leftover_items=drain(),
            id_remap=id_remap,
            error_code=error_code,
            error_message=error_message,
            token_budget=token_budget,
        )
    except Exception as exc:
        _LOG.error(
            "Could not persist research run %s (%s)",
            rid,
            failure_text(exc),
            exc_info=True,
        )
        raise RuntimeError("Qua could not persist the research run.") from None
    finally:
        await db.dispose()


async def reconcile_terminal_runs(
    db: AsyncEngine,
    config: HostedConfig,
    *,
    stop: threading.Event,
    completed_after: str | None = None,
    seen_ids: deque[str] | None = None,
    seen_set: set[str] | None = None,
) -> None:
    """Project terminal DBOS failures onto any Qua run still holding its reservation."""
    offset = 0
    while not stop.is_set():
        records = await DBOS.list_workflows_async(
            name=RESEARCH_WORKFLOW_NAME,
            status=["ERROR", "CANCELLED", "MAX_RECOVERY_ATTEMPTS_EXCEEDED"],
            workflow_id_prefix="qua:",
            completed_after=completed_after,
            load_input=False,
            load_output=False,
            limit=100,
            offset=offset,
        )
        for record in records:
            if stop.is_set():
                return
            if seen_set is not None and record.workflow_id in seen_set:
                continue
            try:
                _, wid, rid = record.workflow_id.split(":")
                workspace_id, run_id = UUID(wid), UUID(rid)
            except ValueError:
                continue
            async with workspace_tx(db, workspace_id) as conn:
                row = (
                    (
                        await conn.execute(
                            sa.select(runs)
                            .where(
                                runs.c.workspace_id == workspace_id,
                                runs.c.id == run_id,
                                runs.c.workflow_id == record.workflow_id,
                                runs.c.status.in_(("queued", "running")),
                            )
                            .with_for_update()
                        )
                    )
                    .mappings()
                    .first()
                )
                if row is not None:
                    await _finish_unfinished_run(
                        conn, config, row, cancelled=record.status == "CANCELLED"
                    )
            if seen_ids is not None and seen_set is not None:
                if len(seen_ids) >= 10_000:
                    seen_set.discard(seen_ids.popleft())
                seen_ids.append(record.workflow_id)
                seen_set.add(record.workflow_id)
        if len(records) < 100:
            return
        offset += len(records)


def _reconcile_worker(config: HostedConfig, stop: threading.Event) -> None:
    async def run() -> None:
        db = create_hosted_async_engine(config.effective_worker_url())
        seen_ids: deque[str] = deque()
        seen_set: set[str] = set()
        watermark: str | None = None
        try:
            while not stop.is_set():
                next_watermark = (utc_now() - timedelta(seconds=60)).isoformat()
                try:
                    await reconcile_terminal_runs(
                        db,
                        config,
                        stop=stop,
                        completed_after=watermark,
                        seen_ids=seen_ids,
                        seen_set=seen_set,
                    )
                    watermark = next_watermark
                except Exception as exc:
                    _LOG.warning("Could not reconcile Qua workflows (%s)", type(exc).__name__)
                stop.wait(2)
        finally:
            await db.dispose()

    asyncio.run(run())


def _init_dbos(
    config: HostedConfig,
    *,
    engine_factory: Any,
    run_dbos_migrations: bool,
) -> DBOS:
    global _ACTIVE_RUNTIME
    wiki_client = DBOSClient(
        system_database_url=normalize_sqlalchemy_url(config.effective_worker_url()),
        application_name="qua-saas",
        lazy=True,
        retry_connection_errors=False,
    )
    _ACTIVE_RUNTIME = WorkerRuntime(config, engine_factory, wiki_client)

    dbos_cfg: DBOSConfig = {
        "name": "qua-saas",
        "system_database_url": normalize_sqlalchemy_url(config.effective_worker_url()),
        "executor_id": config.executor_id,
        "application_version": __version__,
        "run_migrations": run_dbos_migrations,
        "use_listen_notify": False,
    }
    instance = DBOS(config=dbos_cfg)

    @DBOS.step(name=RESEARCH_STEP_NAME)
    def research_step(workspace_id: str, run_id: str) -> str:
        assert _ACTIVE_RUNTIME is not None
        return asyncio.run(execute_run_async(_ACTIVE_RUNTIME, workspace_id, run_id))

    @DBOS.workflow(name=RESEARCH_WORKFLOW_NAME)
    def research_workflow(workspace_id: str, run_id: str) -> str:
        return research_step(workspace_id, run_id)

    register_refresh_workflow(config)
    _ACTIVE_RUNTIME.crawl_workflows = register_crawl_workflows(config, wiki_client)
    return instance


def start_worker(
    config: HostedConfig,
    *,
    engine_factory: Any = build_research_engine,
    run_dbos_migrations: bool = False,
    queue_poll_interval_s: float = 0.25,
) -> DBOS:
    """Initialize DBOS, register workflow and partitioned queue, and launch the worker."""
    global _RECONCILER
    instance = _init_dbos(
        config,
        engine_factory=engine_factory,
        run_dbos_migrations=run_dbos_migrations,
    )
    try:
        DBOS.launch()
        DBOS.register_queue(
            config.queue_name,
            global_concurrency=config.queue_concurrency,
            partition_concurrency=config.workspace_concurrency,
            polling_interval_sec=queue_poll_interval_s,
        )
        for queue, concurrency in (
            (config.wiki_refresh_queue, config.wiki_refresh_concurrency),
            (config.wiki_crawl_queue, config.wiki_crawl_concurrency),
        ):
            DBOS.register_queue(
                queue, global_concurrency=concurrency, polling_interval_sec=queue_poll_interval_s
            )
        assert _ACTIVE_RUNTIME is not None
        # Remove the retired brief recovery schedule from existing deployments.
        with contextlib.suppress(Exception):
            DBOS.delete_schedule("qua_wiki_brief_recovery")
        if config.wiki_crawl_enabled and _ACTIVE_RUNTIME.crawl_workflows is not None:
            news_wf, fetch_wf, radar_wf = _ACTIVE_RUNTIME.crawl_workflows
            DBOS.apply_schedules(
                [
                    {
                        "schedule_name": "qua_wiki_news_poll",
                        "workflow_fn": news_wf,
                        "schedule": config.wiki_news_poll_cron,
                        "automatic_backfill": False,
                        "cron_timezone": "Europe/Istanbul",
                        "queue_name": config.wiki_crawl_queue,
                    },
                    {
                        "schedule_name": "qua_wiki_periodic_fetch",
                        "workflow_fn": fetch_wf,
                        "schedule": config.wiki_periodic_fetch_cron,
                        "automatic_backfill": False,
                        "cron_timezone": "Europe/Istanbul",
                        "queue_name": config.wiki_crawl_queue,
                    },
                    {
                        "schedule_name": "qua_wiki_catalyst_radar",
                        "workflow_fn": radar_wf,
                        "schedule": config.wiki_radar_cron,
                        "automatic_backfill": False,
                        "cron_timezone": "Europe/Istanbul",
                        "queue_name": config.wiki_crawl_queue,
                    },
                ]
            )
        else:
            for schedule_name in (
                "qua_wiki_news_poll",
                "qua_wiki_periodic_fetch",
                "qua_wiki_catalyst_radar",
            ):
                with contextlib.suppress(Exception):
                    DBOS.delete_schedule(schedule_name)
        stop = threading.Event()
        thread = threading.Thread(
            target=_reconcile_worker, args=(config, stop), name="qua-reconcile", daemon=True
        )
        thread.start()
        _RECONCILER = stop, thread
    except Exception:
        stop_worker()
        raise
    return instance


async def start_worker_async(
    config: HostedConfig,
    *,
    engine_factory: Any = build_research_engine,
    run_dbos_migrations: bool = False,
    queue_poll_interval_s: float = 0.25,
) -> DBOS:
    """Async counterpart to :func:`start_worker` when an event loop is already running."""
    loop = asyncio.get_running_loop()
    with concurrent.futures.ThreadPoolExecutor(
        max_workers=1, thread_name_prefix="qua-dbos"
    ) as pool:
        return await loop.run_in_executor(
            pool,
            lambda: start_worker(
                config,
                engine_factory=engine_factory,
                run_dbos_migrations=run_dbos_migrations,
                queue_poll_interval_s=queue_poll_interval_s,
            ),
        )


def stop_worker() -> None:
    """Shut down DBOS cleanly and clear active runtime state."""
    global _ACTIVE_RUNTIME, _RECONCILER
    if _RECONCILER is not None:
        stop, thread = _RECONCILER
        stop.set()
        thread.join(timeout=3)
        _RECONCILER = None
    runtime, _ACTIVE_RUNTIME = _ACTIVE_RUNTIME, None
    with contextlib.suppress(Exception):
        DBOS.destroy(destroy_registry=True)
    if runtime is not None and runtime.wiki_client is not None:
        with contextlib.suppress(Exception):
            runtime.wiki_client.destroy()


async def stop_worker_async() -> None:
    """Async counterpart to :func:`stop_worker` without touching the default executor."""
    loop = asyncio.get_running_loop()
    with concurrent.futures.ThreadPoolExecutor(
        max_workers=1, thread_name_prefix="qua-dbos"
    ) as pool:
        await loop.run_in_executor(pool, stop_worker)
