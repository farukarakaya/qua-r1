# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Run lifecycle, SSE streaming, sources, clarification, cancellation, retry, and report routes."""

from __future__ import annotations

import asyncio
import logging
from typing import Annotated, Any, Literal
from uuid import UUID

import sqlalchemy as sa
from dbos import DBOSClient
from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, StringConstraints, field_validator
from sqlalchemy.dialects import postgresql as pg
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from trading_r1.runtime.modes import resolve_mode
from trading_r1.saas.attachments import MAX_ATTACHMENTS_PER_TURN
from trading_r1.saas.config import HostedConfig
from trading_r1.saas.db import ensure_and_lock_quota_period, utc_now, workspace_tx
from trading_r1.saas.models import (
    evidence_records,
    reports,
    run_attachments,
    run_events,
    runs,
    session_sources,
    workspace_quota_periods,
)
from trading_r1.saas.public_sources import market_publications, reader_markdown
from trading_r1.saas.routers.common import (
    CsrfDep,
    MemberDep,
    admit_run_in_tx,
    api_error,
    fingerprint,
    handle_run_conflict,
    pending_clarification,
    require_active_member_in_tx,
    run_attachments_map,
    run_cursor,
    run_payload,
    strip_nonempty,
)
from trading_r1.saas.sse import prepare_sse_cursor, stream_run_events

router = APIRouter()
_LOG = logging.getLogger(__name__)
_RETRYABLE_STATUS = frozenset({"interrupted", "failed", "cancelled"})


class CreateRunRequest(BaseModel):
    question: str = Field(..., min_length=1)
    request_key: str = Field(..., min_length=1, max_length=128)
    mode: str | None = Field(None, max_length=32)
    attachment_ids: list[UUID] = Field(default_factory=list, max_length=MAX_ATTACHMENTS_PER_TURN)
    idea_id: UUID | None = None

    _check_nonempty = field_validator("question", "request_key")(strip_nonempty)


class RetryRunRequest(BaseModel):
    request_key: str = Field(..., min_length=1, max_length=128)

    _check_nonempty = field_validator("request_key")(strip_nonempty)


class ClarificationAnswer(BaseModel):
    id: Literal["0", "1", "2"]
    answer: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


class AnswerRunRequest(BaseModel):
    request_id: UUID
    answers: list[ClarificationAnswer] = Field(min_length=1, max_length=3)


@router.post("/api/v1/workspaces/{workspace_id}/sessions/{session_id}/runs", status_code=202)
async def create_run(
    session_id: UUID,
    req: CreateRunRequest,
    request: Request,
    member: MemberDep,
    _csrf: CsrfDep,
) -> dict[str, Any]:
    engine: AsyncEngine = request.app.state.engine
    config: HostedConfig = request.app.state.config
    dbos_client: DBOSClient = request.app.state.dbos_client
    mode = resolve_mode(req.mode)
    fp = fingerprint(
        session_id=session_id,
        question=req.question,
        mode=mode,
        retry_of_run_id=None,
        attachment_ids=req.attachment_ids,
        idea_id=req.idea_id,
    )
    try:
        async with workspace_tx(engine, member.workspace_id, member.user_id) as conn:
            await require_active_member_in_tx(conn, member.workspace_id, member.user_id)
            run_row, created = await admit_run_in_tx(
                conn,
                config=config,
                dbos_client=dbos_client,
                workspace_id=member.workspace_id,
                session_id=session_id,
                user_id=member.user_id,
                question=req.question,
                mode=mode,
                request_key=req.request_key,
                attachment_ids=req.attachment_ids,
                idea_id=req.idea_id,
            )
            cursor = 1 if created else await run_cursor(conn, member.workspace_id, run_row["id"])
            att_map = await run_attachments_map(conn, member.workspace_id, [run_row["id"]])
    except IntegrityError as exc:
        return await handle_run_conflict(
            exc,
            engine=engine,
            workspace_id=member.workspace_id,
            user_id=member.user_id,
            request_key=req.request_key,
            expected_fp=fp,
        )
    return {
        "run": run_payload(
            run_row,
            cursor=cursor,
            attachments=att_map.get(run_row["id"]),
            viewer_id=member.user_id,
        ),
        "deduplicated": not created,
    }


@router.get("/api/v1/workspaces/{workspace_id}/runs/{run_id}")
async def get_run(run_id: UUID, request: Request, member: MemberDep) -> dict[str, Any]:
    engine: AsyncEngine = request.app.state.engine
    async with workspace_tx(engine, member.workspace_id) as conn:
        row = (
            (
                await conn.execute(
                    sa.select(runs).where(
                        runs.c.workspace_id == member.workspace_id,
                        runs.c.id == run_id,
                    )
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            raise HTTPException(status_code=404, detail="Resource not found.")
        cursor = await run_cursor(conn, member.workspace_id, run_id)
        att_map = await run_attachments_map(conn, member.workspace_id, [row["id"]])
    return {
        "run": run_payload(
            row, cursor=cursor, attachments=att_map.get(row["id"]), viewer_id=member.user_id
        )
    }


@router.post("/api/v1/workspaces/{workspace_id}/runs/{run_id}/answer")
async def answer_run(
    run_id: UUID,
    req: AnswerRunRequest,
    request: Request,
    member: MemberDep,
    _csrf: CsrfDep,
) -> dict[str, bool]:
    engine: AsyncEngine = request.app.state.engine
    scope = (runs.c.workspace_id == member.workspace_id, runs.c.id == run_id)
    async with workspace_tx(engine, member.workspace_id, member.user_id) as conn:
        await require_active_member_in_tx(conn, member.workspace_id, member.user_id)
        row = (
            (await conn.execute(sa.select(runs).where(*scope).with_for_update())).mappings().first()
        )
        if row is None:
            raise HTTPException(status_code=404, detail="Resource not found.")
        if row["requested_by"] != member.user_id:
            raise api_error(403, "answer_forbidden", "Only the run submitter can answer.")
        clarification = pending_clarification(row)
        if clarification is None or clarification["request_id"] != req.request_id.hex:
            raise api_error(409, "clarification_closed", "This question is no longer open.")
        questions = clarification["questions"]
        answers = {item.id: item.answer for item in req.answers}
        if len(req.answers) != len(questions) or answers.keys() != {q["id"] for q in questions}:
            raise api_error(422, "invalid_answers", "Provide one answer for each question.")
        clarification = {
            **clarification,
            "answers": [
                {"id": q["id"], "question": q["question"], "answer": answers[q["id"]]}
                for q in questions
            ],
        }
        await conn.execute(sa.update(runs).where(*scope).values(clarification=clarification))
    return {"answered": True}


@router.get("/api/v1/workspaces/{workspace_id}/runs/{run_id}/events")
async def run_events_sse(
    run_id: UUID,
    request: Request,
    member: MemberDep,
) -> StreamingResponse:
    engine: AsyncEngine = request.app.state.engine
    config: HostedConfig = request.app.state.config
    cursor = await prepare_sse_cursor(
        engine,
        workspace_id=member.workspace_id,
        run_id=run_id,
        last_event_id_raw=request.headers.get("last-event-id"),
    )
    return StreamingResponse(
        stream_run_events(
            engine,
            config=config,
            workspace_id=member.workspace_id,
            user_id=member.user_id,
            run_id=run_id,
            start_cursor=cursor,
            request=request,
        ),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/api/v1/workspaces/{workspace_id}/runs/{run_id}/sources")
async def get_run_sources(run_id: UUID, request: Request, member: MemberDep) -> dict[str, Any]:
    engine: AsyncEngine = request.app.state.engine
    async with workspace_tx(engine, member.workspace_id) as conn:
        run_row = (
            (
                await conn.execute(
                    sa.select(runs.c.session_id).where(
                        runs.c.workspace_id == member.workspace_id,
                        runs.c.id == run_id,
                    )
                )
            )
            .mappings()
            .first()
        )
        if run_row is None:
            raise HTTPException(status_code=404, detail="Resource not found.")
        src_rows = (
            (
                await conn.execute(
                    sa.select(session_sources)
                    .where(
                        session_sources.c.workspace_id == member.workspace_id,
                        session_sources.c.session_id == run_row["session_id"],
                    )
                    .order_by(session_sources.c.source_index.asc())
                )
            )
            .mappings()
            .all()
        )
        provenance = (
            (
                await conn.execute(
                    sa.select(evidence_records.c.provenance)
                    .where(
                        evidence_records.c.workspace_id == member.workspace_id,
                        evidence_records.c.session_id == run_row["session_id"],
                        evidence_records.c.tool.startswith("data_", autoescape=True),
                    )
                    .order_by(evidence_records.c.recorded_at)
                )
            )
            .scalars()
            .all()
        )
    known_urls = {s["url"] for s in src_rows}
    return {
        "publications": [
            p for p in market_publications(provenance) if not p["url"] or p["url"] not in known_urls
        ],
        "sources": [
            {
                "index": int(s["source_index"]),
                "url": s["url"],
                "title": s["title"],
                "as_of": s["as_of"],
                "evidence_id": s["evidence_id"],
                "first_run_id": str(s["first_run_id"]),
                **{
                    key: str(s[key])
                    for key in ("revision_tag", "wiki_source_revision_id")
                    if s[key] is not None
                },
            }
            for s in src_rows
        ],
    }


@router.post("/api/v1/workspaces/{workspace_id}/runs/{run_id}/cancel")
async def cancel_run(
    run_id: UUID,
    request: Request,
    member: MemberDep,
    _csrf: CsrfDep,
) -> dict[str, Any]:
    engine: AsyncEngine = request.app.state.engine
    dbos_client: DBOSClient = request.app.state.dbos_client
    cancel_wf_id: str | None = None
    now = utc_now()

    async with workspace_tx(engine, member.workspace_id, member.user_id) as conn:
        role = await require_active_member_in_tx(conn, member.workspace_id, member.user_id)
        run_row = (
            (
                await conn.execute(
                    sa.select(runs)
                    .where(runs.c.workspace_id == member.workspace_id, runs.c.id == run_id)
                    .with_for_update()
                )
            )
            .mappings()
            .first()
        )
        if run_row is None:
            raise HTTPException(status_code=404, detail="Resource not found.")
        if role != "owner" and run_row["requested_by"] != member.user_id:
            raise HTTPException(
                status_code=403, detail="Only owners can cancel another member's run."
            )

        status = str(run_row["status"])
        if status == "queued":
            if run_row["settled_at"] is None:
                period_row = await ensure_and_lock_quota_period(
                    conn, member.workspace_id, run_row["quota_period_start"]
                )
                new_res = max(0, int(period_row["reserved"]) - int(run_row["reserved_amount"]))
                await conn.execute(
                    sa.update(workspace_quota_periods)
                    .where(
                        workspace_quota_periods.c.workspace_id == member.workspace_id,
                        workspace_quota_periods.c.period_start == run_row["quota_period_start"],
                    )
                    .values(reserved=new_res)
                )
            run_row = (
                (
                    await conn.execute(
                        sa.update(runs)
                        .where(runs.c.workspace_id == member.workspace_id, runs.c.id == run_id)
                        .values(
                            status="cancelled",
                            cancel_requested_at=now,
                            settled_amount=0,
                            settled_at=now,
                            usage_status="reported",
                            error_code="cancelled",
                            error_message="Run cancelled before starting.",
                            finished_at=now,
                        )
                        .returning(runs)
                    )
                )
                .mappings()
                .one()
            )
            max_seq = await run_cursor(conn, member.workspace_id, run_id)
            await conn.execute(
                pg.insert(run_events).values(
                    workspace_id=member.workspace_id,
                    run_id=run_id,
                    seq=max_seq + 1,
                    kind="done",
                    data={
                        "status": "cancelled",
                        "report_available": False,
                        "error_code": "cancelled",
                    },
                    created_at=now,
                )
            )
            cancel_wf_id = str(run_row["workflow_id"])
        elif status == "running":
            had_clarification = run_row["clarification"] is not None
            run_row = (
                (
                    await conn.execute(
                        sa.update(runs)
                        .where(runs.c.workspace_id == member.workspace_id, runs.c.id == run_id)
                        .values(
                            cancel_requested_at=run_row["cancel_requested_at"] or now,
                            clarification=None,
                        )
                        .returning(runs)
                    )
                )
                .mappings()
                .one()
            )
            if had_clarification:
                max_seq = await run_cursor(conn, member.workspace_id, run_id)
                await conn.execute(
                    pg.insert(run_events).values(
                        workspace_id=member.workspace_id,
                        run_id=run_id,
                        seq=max_seq + 1,
                        kind="clarification_changed",
                        data={},
                        created_at=now,
                    )
                )
        cursor = await run_cursor(conn, member.workspace_id, run_id)
        att_map = await run_attachments_map(conn, member.workspace_id, [run_id])

    if cancel_wf_id is not None:
        try:
            await asyncio.to_thread(dbos_client.cancel_workflow, cancel_wf_id)
        except Exception as exc:
            _LOG.warning("DBOS cancel_workflow(%s) returned warning: %s", cancel_wf_id, exc)

    return {
        "run": run_payload(
            run_row, cursor=cursor, attachments=att_map.get(run_id), viewer_id=member.user_id
        )
    }


@router.post("/api/v1/workspaces/{workspace_id}/runs/{run_id}/retry", status_code=202)
async def retry_run(
    run_id: UUID,
    req: RetryRunRequest,
    request: Request,
    member: MemberDep,
    _csrf: CsrfDep,
) -> dict[str, Any]:
    engine: AsyncEngine = request.app.state.engine
    config: HostedConfig = request.app.state.config
    dbos_client: DBOSClient = request.app.state.dbos_client
    orig_fp: str | None = None
    try:
        async with workspace_tx(engine, member.workspace_id, member.user_id) as conn:
            await require_active_member_in_tx(conn, member.workspace_id, member.user_id)
            orig = (
                (
                    await conn.execute(
                        sa.select(runs).where(
                            runs.c.workspace_id == member.workspace_id,
                            runs.c.id == run_id,
                        )
                    )
                )
                .mappings()
                .first()
            )
            if orig is None:
                raise HTTPException(status_code=404, detail="Resource not found.")
            if orig["status"] not in _RETRYABLE_STATUS:
                raise api_error(
                    409,
                    "invalid_retry_state",
                    f"Cannot retry a run in status {orig['status']}.",
                )
            orig_atts = (
                (
                    await conn.execute(
                        sa.select(run_attachments.c.attachment_id)
                        .where(
                            run_attachments.c.workspace_id == member.workspace_id,
                            run_attachments.c.run_id == orig["id"],
                        )
                        .order_by(run_attachments.c.position.asc())
                    )
                )
                .scalars()
                .all()
            )
            orig_fp = fingerprint(
                session_id=orig["session_id"],
                question=str(orig["question"]),
                mode=resolve_mode(str(orig["mode"])),
                retry_of_run_id=orig["id"],
                attachment_ids=orig_atts,
                idea_id=orig["idea_snapshot"]["id"] if orig["idea_snapshot"] else None,
            )
            run_row, created = await admit_run_in_tx(
                conn,
                config=config,
                dbos_client=dbos_client,
                workspace_id=member.workspace_id,
                session_id=orig["session_id"],
                user_id=member.user_id,
                question=str(orig["question"]),
                mode=str(orig["mode"]),
                request_key=req.request_key,
                retry_of_run_id=orig["id"],
                expected_context_version=int(orig["base_context_version"]),
                request_fingerprint=orig_fp,
                attachment_ids=orig_atts,
                idea_snapshot=orig["idea_snapshot"],
            )
            cursor = 1 if created else await run_cursor(conn, member.workspace_id, run_row["id"])
            att_map = await run_attachments_map(conn, member.workspace_id, [run_row["id"]])
    except IntegrityError as exc:
        return await handle_run_conflict(
            exc,
            engine=engine,
            workspace_id=member.workspace_id,
            user_id=member.user_id,
            request_key=req.request_key,
            expected_fp=orig_fp,
        )
    return {
        "run": run_payload(
            run_row,
            cursor=cursor,
            attachments=att_map.get(run_row["id"]),
            viewer_id=member.user_id,
        ),
        "deduplicated": not created,
    }


@router.get("/api/v1/workspaces/{workspace_id}/runs/{run_id}/report")
async def get_report(
    run_id: UUID,
    request: Request,
    member: MemberDep,
    format: Annotated[Literal["json", "markdown"], Query()] = "json",
    inline: bool = False,
) -> Any:
    engine: AsyncEngine = request.app.state.engine
    async with workspace_tx(engine, member.workspace_id) as conn:
        row = (
            (
                await conn.execute(
                    sa.select(reports).where(
                        reports.c.workspace_id == member.workspace_id,
                        reports.c.run_id == run_id,
                    )
                )
            )
            .mappings()
            .first()
        )
    if row is None:
        raise HTTPException(status_code=404, detail="Report not found.")
    body = reader_markdown(
        row["body_markdown"], inline=inline and format == "json", disclaimer=format != "json"
    )
    if format == "markdown":
        return Response(
            content=body,
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="qua-report-{run_id}.md"'},
        )
    return {
        "report": {
            "workspace_id": str(row["workspace_id"]),
            "run_id": str(row["run_id"]),
            "body_markdown": body,
            **(
                {"citations": row["citations"], "data_summary": row["data_summary"]}
                if not inline
                else {}
            ),
            "model": row["model"],
            "mode": row["mode"],
            "elapsed_s": row["elapsed_s"],
            "created_at": row["created_at"].isoformat(),
        }
    }
