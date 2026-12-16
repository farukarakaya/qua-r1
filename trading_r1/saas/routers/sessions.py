# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Session CRUD and attachment upload/download/delete routes."""

from __future__ import annotations

import uuid
from typing import Annotated, Any
from urllib.parse import quote
from uuid import UUID

import sqlalchemy as sa
from dbos import DBOSClient
from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field, StringConstraints, field_validator
from sqlalchemy.dialects import postgresql as pg
from sqlalchemy.ext.asyncio import AsyncEngine

from trading_r1.runtime.modes import resolve_mode
from trading_r1.saas.attachments import (
    MAX_ATTACHMENT_BYTES,
    MAX_ATTACHMENTS_PER_TURN,
    AttachmentValidationError,
    validate_attachment,
)
from trading_r1.saas.config import HostedConfig
from trading_r1.saas.db import utc_now, workspace_tx
from trading_r1.saas.models import run_attachments, run_events, runs, session_attachments, sessions
from trading_r1.saas.routers.common import (
    CsrfDep,
    MemberDep,
    admit_run_in_tx,
    api_error,
    attachment_payload,
    find_existing_run,
    fingerprint,
    lock_run_request,
    record_audit,
    require_active_member_in_tx,
    run_attachments_map,
    run_cursor,
    run_payload,
    session_payload,
    strip_nonempty,
)

router = APIRouter()


class CreateSessionRequest(BaseModel):
    title: str | None = Field(None, max_length=160)
    question: str | None = Field(None, min_length=1)
    request_key: str | None = Field(None, min_length=1, max_length=128)
    mode: str | None = Field(None, max_length=32)
    attachment_ids: list[UUID] = Field(default_factory=list, max_length=MAX_ATTACHMENTS_PER_TURN)
    idea_id: UUID | None = None

    _check_nonempty = field_validator("question", "request_key")(strip_nonempty)


class RenameSessionRequest(BaseModel):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]

    @field_validator("title")
    @classmethod
    def reject_null_character(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("Null characters are not allowed.")
        return value


@router.post("/api/v1/workspaces/{workspace_id}/sessions", status_code=201)
async def create_session(
    req: CreateSessionRequest,
    request: Request,
    member: MemberDep,
    _csrf: CsrfDep,
) -> dict[str, Any]:
    if req.question is not None and not req.request_key:
        raise api_error(422, "invalid_request", "request_key is required when submitting a run.")
    if req.question is None and req.attachment_ids:
        raise api_error(422, "invalid_request", "question is required when attaching files.")
    if req.question is None and req.idea_id is not None:
        raise api_error(422, "invalid_request", "A question is required when using an Idea.")

    engine: AsyncEngine = request.app.state.engine
    config: HostedConfig = request.app.state.config
    dbos_client: DBOSClient = request.app.state.dbos_client
    now = utc_now()
    session_id = uuid.uuid4()
    raw_title = (req.title or req.question or "New research").strip()
    title = raw_title if len(raw_title) <= 80 else raw_title[:77].rstrip() + "..."
    mode = resolve_mode(req.mode)
    fp = None

    async with workspace_tx(engine, member.workspace_id, member.user_id) as conn:
        await require_active_member_in_tx(conn, member.workspace_id, member.user_id)
        existing = None
        if req.question is not None and req.request_key is not None:
            fp = fingerprint(
                session_id=None,
                question=req.question,
                mode=mode,
                retry_of_run_id=None,
                title=title,
                attachment_ids=req.attachment_ids,
                idea_id=req.idea_id,
            )
            await lock_run_request(conn, member.workspace_id, member.user_id, req.request_key)
            existing = await find_existing_run(
                conn,
                workspace_id=member.workspace_id,
                user_id=member.user_id,
                request_key=req.request_key,
            )

        run_out = None
        if existing is not None:
            if existing["request_fingerprint"] != fp:
                raise api_error(409, "idempotency_conflict", "Request key was already used.")
            sess_row = (
                (
                    await conn.execute(
                        sa.select(sessions).where(
                            sessions.c.workspace_id == member.workspace_id,
                            sessions.c.id == existing["session_id"],
                        )
                    )
                )
                .mappings()
                .one()
            )
            cursor = await run_cursor(conn, member.workspace_id, existing["id"])
            att_map = await run_attachments_map(conn, member.workspace_id, [existing["id"]])
            run_out = run_payload(
                existing,
                cursor=cursor,
                attachments=att_map.get(existing["id"]),
                viewer_id=member.user_id,
            )
        else:
            sess_row = (
                (
                    await conn.execute(
                        pg.insert(sessions)
                        .values(
                            workspace_id=member.workspace_id,
                            id=session_id,
                            title=title,
                            created_by=member.user_id,
                            context_version=0,
                            next_evidence_num=1,
                            created_at=now,
                            updated_at=now,
                        )
                        .returning(sessions)
                    )
                )
                .mappings()
                .one()
            )
            if req.question is not None and req.request_key is not None:
                run_row, _ = await admit_run_in_tx(
                    conn,
                    config=config,
                    dbos_client=dbos_client,
                    workspace_id=member.workspace_id,
                    session_id=session_id,
                    user_id=member.user_id,
                    question=req.question,
                    mode=mode,
                    request_key=req.request_key,
                    request_fingerprint=fp,
                    attachment_ids=req.attachment_ids,
                    idea_id=req.idea_id,
                )
                att_map = await run_attachments_map(conn, member.workspace_id, [run_row["id"]])
                run_out = run_payload(
                    run_row,
                    cursor=1,
                    attachments=att_map.get(run_row["id"]),
                    viewer_id=member.user_id,
                )

    return {"session": session_payload(sess_row), "run": run_out}


@router.get("/api/v1/workspaces/{workspace_id}/sessions")
async def list_sessions(
    request: Request,
    member: MemberDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    engine: AsyncEngine = request.app.state.engine
    async with workspace_tx(engine, member.workspace_id) as conn:
        rows = (
            (
                await conn.execute(
                    sa.select(sessions)
                    .where(sessions.c.workspace_id == member.workspace_id)
                    .order_by(sessions.c.updated_at.desc(), sessions.c.id.asc())
                    .limit(limit)
                    .offset(offset)
                )
            )
            .mappings()
            .all()
        )
        session_ids = [r["id"] for r in rows]
        latest_by_session: dict[UUID, dict[str, Any]] = {}
        if session_ids:
            run_rows = (
                (
                    await conn.execute(
                        sa.select(runs.c.session_id, runs.c.id, runs.c.status, runs.c.session_seq)
                        .ext(pg.distinct_on(runs.c.session_id))
                        .where(
                            runs.c.workspace_id == member.workspace_id,
                            runs.c.session_id.in_(session_ids),
                        )
                        .order_by(runs.c.session_id.asc(), runs.c.session_seq.desc())
                    )
                )
                .mappings()
                .all()
            )
            for r in run_rows:
                latest_by_session[r["session_id"]] = {
                    "id": str(r["id"]),
                    "status": r["status"],
                    "session_seq": int(r["session_seq"]),
                }
    return {
        "sessions": [
            {**session_payload(r), "latest_run": latest_by_session.get(r["id"])} for r in rows
        ]
    }


@router.get("/api/v1/workspaces/{workspace_id}/sessions/{session_id}")
async def get_session(
    session_id: UUID,
    request: Request,
    member: MemberDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    recent: bool = False,
) -> dict[str, Any]:
    engine: AsyncEngine = request.app.state.engine
    # The clarification and its cursor must come from the same database snapshot.
    cursor = (
        sa.select(sa.func.max(run_events.c.seq))
        .where(run_events.c.workspace_id == runs.c.workspace_id, run_events.c.run_id == runs.c.id)
        .scalar_subquery()
        .label("cursor")
    )
    async with workspace_tx(engine, member.workspace_id) as conn:
        sess_row = (
            (
                await conn.execute(
                    sa.select(sessions).where(
                        sessions.c.workspace_id == member.workspace_id,
                        sessions.c.id == session_id,
                    )
                )
            )
            .mappings()
            .first()
        )
        if sess_row is None:
            raise HTTPException(status_code=404, detail="Resource not found.")
        run_rows = (
            (
                await conn.execute(
                    sa.select(runs, cursor)
                    .where(
                        runs.c.workspace_id == member.workspace_id,
                        runs.c.session_id == session_id,
                    )
                    .order_by(runs.c.session_seq.desc() if recent else runs.c.session_seq.asc())
                    .limit(limit)
                    .offset(offset)
                )
            )
            .mappings()
            .all()
        )
        att_map = await run_attachments_map(conn, member.workspace_id, [r["id"] for r in run_rows])
    return {
        "session": session_payload(sess_row),
        "runs": [
            run_payload(
                r,
                cursor=int(r["cursor"] or 0),
                attachments=att_map.get(r["id"]),
                viewer_id=member.user_id,
            )
            for r in (reversed(run_rows) if recent else run_rows)
        ],
    }


@router.patch("/api/v1/workspaces/{workspace_id}/sessions/{session_id}")
async def rename_session(
    session_id: UUID,
    req: RenameSessionRequest,
    request: Request,
    member: MemberDep,
    _csrf: CsrfDep,
) -> dict[str, Any]:
    """Change a session's title."""
    engine: AsyncEngine = request.app.state.engine
    async with workspace_tx(engine, member.workspace_id, member.user_id) as conn:
        await require_active_member_in_tx(conn, member.workspace_id, member.user_id)
        sess_row = (
            (
                await conn.execute(
                    sa.select(sessions)
                    .where(
                        sessions.c.workspace_id == member.workspace_id,
                        sessions.c.id == session_id,
                    )
                    .with_for_update()
                )
            )
            .mappings()
            .first()
        )
        if sess_row is None:
            raise HTTPException(status_code=404, detail="Resource not found.")
        updated = (
            (
                await conn.execute(
                    sa.update(sessions)
                    .where(
                        sessions.c.workspace_id == member.workspace_id,
                        sessions.c.id == session_id,
                    )
                    .values(title=req.title)
                    .returning(sessions)
                )
            )
            .mappings()
            .one()
        )
        await record_audit(
            conn,
            workspace_id=member.workspace_id,
            actor_user_id=member.user_id,
            action="session_renamed",
            target_type="session",
            target_id=str(session_id),
            metadata={"from_title": str(sess_row["title"]), "to_title": req.title},
        )
    return {"session": session_payload(updated)}


@router.delete("/api/v1/workspaces/{workspace_id}/sessions/{session_id}")
async def delete_session(
    session_id: UUID,
    request: Request,
    member: MemberDep,
    _csrf: CsrfDep,
) -> dict[str, Any]:
    engine: AsyncEngine = request.app.state.engine
    async with workspace_tx(engine, member.workspace_id, member.user_id) as conn:
        role = await require_active_member_in_tx(conn, member.workspace_id, member.user_id)
        sess_row = (
            (
                await conn.execute(
                    sa.select(sessions)
                    .where(
                        sessions.c.workspace_id == member.workspace_id,
                        sessions.c.id == session_id,
                    )
                    .with_for_update()
                )
            )
            .mappings()
            .first()
        )
        if sess_row is None:
            raise HTTPException(status_code=404, detail="Resource not found.")
        if role != "owner" and sess_row["created_by"] != member.user_id:
            raise HTTPException(
                status_code=403,
                detail="Only the session creator or a workspace owner can delete this session.",
            )
        active_id = await conn.scalar(
            sa.select(runs.c.id).where(
                runs.c.workspace_id == member.workspace_id,
                runs.c.session_id == session_id,
                runs.c.status.in_(("queued", "running")),
            )
        )
        if active_id is not None:
            raise api_error(
                409,
                "session_busy",
                "Cannot delete a session while a run is queued or running.",
            )
        run_count = int(
            (
                await conn.scalar(
                    sa.select(sa.func.count())
                    .select_from(runs)
                    .where(
                        runs.c.workspace_id == member.workspace_id,
                        runs.c.session_id == session_id,
                    )
                )
            )
            or 0
        )
        await conn.execute(
            sa.delete(sessions).where(
                sessions.c.workspace_id == member.workspace_id,
                sessions.c.id == session_id,
            )
        )
        await record_audit(
            conn,
            workspace_id=member.workspace_id,
            actor_user_id=member.user_id,
            action="session_deleted",
            target_type="session",
            target_id=str(session_id),
            metadata={"title": str(sess_row["title"]), "run_count": run_count},
        )
    return {"deleted": True, "session_id": str(session_id)}


@router.post("/api/v1/workspaces/{workspace_id}/attachments", status_code=201)
async def upload_attachment(
    request: Request,
    member: MemberDep,
    _csrf: CsrfDep,
    filename: Annotated[str, Query(min_length=1, max_length=256)],
    session_id: Annotated[UUID | None, Query()] = None,
) -> dict[str, Any]:
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_ATTACHMENT_BYTES:
            raise api_error(
                413,
                "attachment_too_large",
                "Attachment exceeds the 10 MiB per-file limit.",
            )
        chunks.append(chunk)
    raw = b"".join(chunks)

    try:
        validated = validate_attachment(
            raw,
            filename=filename,
            content_type=request.headers.get("content-type"),
        )
    except AttachmentValidationError as err:
        raise api_error(err.status_code, err.code, str(err)) from err

    engine: AsyncEngine = request.app.state.engine
    attachment_id = uuid.uuid4()
    now = utc_now()
    async with workspace_tx(engine, member.workspace_id, member.user_id) as conn:
        await require_active_member_in_tx(conn, member.workspace_id, member.user_id)
        if session_id is not None:
            exists = await conn.scalar(
                sa.select(sessions.c.id).where(
                    sessions.c.workspace_id == member.workspace_id,
                    sessions.c.id == session_id,
                )
            )
            if exists is None:
                raise HTTPException(status_code=404, detail="Resource not found.")
        else:
            unstaged_count = int(
                (
                    await conn.scalar(
                        sa.select(sa.func.count())
                        .select_from(session_attachments)
                        .where(
                            session_attachments.c.workspace_id == member.workspace_id,
                            session_attachments.c.session_id.is_(None),
                        )
                    )
                )
                or 0
            )
            if unstaged_count >= 50:
                raise api_error(
                    429,
                    "too_many_unstaged_attachments",
                    "Too many pending unstaged uploads in this workspace.",
                )
        row = (
            (
                await conn.execute(
                    pg.insert(session_attachments)
                    .values(
                        workspace_id=member.workspace_id,
                        id=attachment_id,
                        session_id=session_id,
                        uploaded_by=member.user_id,
                        filename=validated.filename,
                        media_type=validated.media_type,
                        kind=validated.kind,
                        size_bytes=validated.size_bytes,
                        sha256=validated.sha256,
                        content_bytes=validated.content_bytes,
                        created_at=now,
                    )
                    .returning(
                        session_attachments.c.id,
                        session_attachments.c.filename,
                        session_attachments.c.media_type,
                        session_attachments.c.kind,
                        session_attachments.c.size_bytes,
                        session_attachments.c.created_at,
                    )
                )
            )
            .mappings()
            .one()
        )
    return {"attachment": attachment_payload(member.workspace_id, row)}


@router.get("/api/v1/workspaces/{workspace_id}/attachments/{attachment_id}")
async def download_attachment(
    attachment_id: UUID,
    request: Request,
    member: MemberDep,
) -> Response:
    engine: AsyncEngine = request.app.state.engine
    async with workspace_tx(engine, member.workspace_id, member.user_id) as conn:
        row = (
            (
                await conn.execute(
                    sa.select(session_attachments).where(
                        session_attachments.c.workspace_id == member.workspace_id,
                        session_attachments.c.id == attachment_id,
                    )
                )
            )
            .mappings()
            .first()
        )
    if row is None or (
        row["session_id"] is None
        and row["uploaded_by"] != member.user_id
        and member.role != "owner"
    ):
        raise HTTPException(status_code=404, detail="Resource not found.")

    disp = "inline" if row["kind"] == "image" else "attachment"
    fname = str(row["filename"])
    ascii_name = fname.encode("ascii", "ignore").decode("ascii").strip() or "attachment"
    content_disp = f"{disp}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(fname)}"
    return Response(
        content=bytes(row["content_bytes"]),
        media_type=str(row["media_type"]),
        headers={
            "Content-Disposition": content_disp,
            "Cache-Control": "private, max-age=3600",
            "Content-Security-Policy": "sandbox",
        },
    )


@router.delete("/api/v1/workspaces/{workspace_id}/attachments/{attachment_id}")
async def delete_attachment(
    attachment_id: UUID,
    request: Request,
    member: MemberDep,
    _csrf: CsrfDep,
) -> dict[str, Any]:
    engine: AsyncEngine = request.app.state.engine
    async with workspace_tx(engine, member.workspace_id, member.user_id) as conn:
        role = await require_active_member_in_tx(conn, member.workspace_id, member.user_id)
        row = (
            (
                await conn.execute(
                    sa.select(
                        session_attachments.c.id,
                        session_attachments.c.session_id,
                        session_attachments.c.uploaded_by,
                    )
                    .where(
                        session_attachments.c.workspace_id == member.workspace_id,
                        session_attachments.c.id == attachment_id,
                    )
                    .with_for_update()
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            raise HTTPException(status_code=404, detail="Resource not found.")
        if role != "owner" and row["uploaded_by"] != member.user_id:
            raise HTTPException(
                status_code=403,
                detail="Only the uploader or a workspace owner can delete this attachment.",
            )
        in_use = await conn.scalar(
            sa.select(run_attachments.c.run_id)
            .where(
                run_attachments.c.workspace_id == member.workspace_id,
                run_attachments.c.attachment_id == attachment_id,
            )
            .limit(1)
        )
        if in_use is not None:
            raise api_error(
                409,
                "attachment_in_use",
                "Attached files on submitted runs cannot be removed separately.",
            )
        await conn.execute(
            sa.delete(session_attachments).where(
                session_attachments.c.workspace_id == member.workspace_id,
                session_attachments.c.id == attachment_id,
            )
        )
    return {"deleted": True, "attachment_id": str(attachment_id)}
