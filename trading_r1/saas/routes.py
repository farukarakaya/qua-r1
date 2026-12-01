# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Hosted SaaS API routes under ``/api/v1`` plus health probes."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal
from urllib.parse import quote
from uuid import UUID

import sqlalchemy as sa
from dbos import DBOSClient
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, StringConstraints, field_validator
from sqlalchemy.dialects import postgresql as pg
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from trading_r1.contract.spec import ToolError
from trading_r1.runtime.modes import resolve_mode
from trading_r1.saas.attachments import (
    MAX_ATTACHMENT_BYTES,
    MAX_ATTACHMENTS_PER_TURN,
    AttachmentValidationError,
    validate_attachment,
)
from trading_r1.saas.auth import (
    Actor,
    FirebaseVerifier,
    WorkspaceMembership,
    require_actor,
    require_workspace_member,
    require_workspace_owner,
    set_session_cookie,
    upsert_user,
    verify_csrf,
)
from trading_r1.saas.config import HostedConfig
from trading_r1.saas.db import (
    actor_tx,
    current_period_start,
    ensure_and_lock_quota_period,
    invite_tx,
    utc_now,
    workspace_tx,
)
from trading_r1.saas.disposable import is_disposable_email
from trading_r1.saas.events import PROVIDER_FAILURE_MESSAGE
from trading_r1.saas.models import (
    audit_events,
    evidence_records,
    memberships,
    reports,
    run_attachments,
    run_events,
    runs,
    session_attachments,
    session_sources,
    sessions,
    users,
    workspace_ideas,
    workspace_invites,
    workspace_quota_periods,
    workspaces,
)
from trading_r1.saas.public_sources import market_publications, reader_markdown
from trading_r1.saas.sse import prepare_sse_cursor, stream_run_events
from trading_r1.saas.wiki.adapters import bist_key
from trading_r1.saas.wiki.query import (
    fetch_company_brief_view,
    fetch_feed_status,
    fetch_notes,
    fetch_scan_run,
    list_saved_scans,
    query_changes,
)
from trading_r1.saas.worker import enqueue_run_in_transaction, workflow_id_for

router = APIRouter()
_LOG = logging.getLogger(__name__)
_RETRYABLE_STATUS = frozenset({"interrupted", "failed", "cancelled"})

ActorDep = Annotated[Actor, Depends(require_actor)]
CsrfDep = Annotated[Actor, Depends(verify_csrf)]
MemberDep = Annotated[WorkspaceMembership, Depends(require_workspace_member)]
OwnerDep = Annotated[WorkspaceMembership, Depends(require_workspace_owner)]


def _api_error(status_code: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status_code, detail={"code": code, "message": message})


def _fingerprint(
    *,
    session_id: UUID | None,
    question: str,
    mode: str,
    retry_of_run_id: UUID | None,
    title: str | None = None,
    attachment_ids: Sequence[UUID] | None = None,
    idea_id: UUID | str | None = None,
) -> str:
    payload = json.dumps(
        {
            "session_id": str(session_id) if session_id is not None else None,
            "question": " ".join(question.split()),
            "mode": mode,
            "retry_of": str(retry_of_run_id) if retry_of_run_id else None,
            **({"title": title} if title is not None else {}),
            **({"attachment_ids": [str(a) for a in attachment_ids]} if attachment_ids else {}),
            **({"idea_id": str(idea_id)} if idea_id is not None else {}),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _attachment_payload(workspace_id: UUID, row: sa.RowMapping) -> dict[str, Any]:
    wid = str(workspace_id)
    aid = str(row["id"])
    return {
        "id": aid,
        "filename": row["filename"],
        "media_type": row["media_type"],
        "kind": row["kind"],
        "size_bytes": int(row["size_bytes"]),
        "content_url": f"/api/v1/workspaces/{wid}/attachments/{aid}",
        "created_at": row["created_at"].isoformat(),
    }


def _idea_scope(workspace_id: UUID, idea_id: UUID) -> sa.ColumnElement[bool]:
    return sa.and_(workspace_ideas.c.workspace_id == workspace_id, workspace_ideas.c.id == idea_id)


def _idea_summary(row: sa.RowMapping) -> dict[str, str]:
    return {"id": str(row["id"]), "name": row["name"], "description": row["description"]}


async def _run_attachments_map(
    conn: AsyncConnection,
    workspace_id: UUID,
    run_ids: Sequence[UUID],
) -> dict[UUID, list[dict[str, Any]]]:
    if not run_ids:
        return {}
    rows = (
        (
            await conn.execute(
                sa.select(
                    run_attachments.c.run_id,
                    session_attachments.c.id,
                    session_attachments.c.filename,
                    session_attachments.c.media_type,
                    session_attachments.c.kind,
                    session_attachments.c.size_bytes,
                    session_attachments.c.created_at,
                )
                .select_from(
                    run_attachments.join(
                        session_attachments,
                        sa.and_(
                            session_attachments.c.workspace_id == run_attachments.c.workspace_id,
                            session_attachments.c.id == run_attachments.c.attachment_id,
                        ),
                    )
                )
                .where(
                    run_attachments.c.workspace_id == workspace_id,
                    run_attachments.c.run_id.in_(list(run_ids)),
                )
                .order_by(run_attachments.c.run_id.asc(), run_attachments.c.position.asc())
            )
        )
        .mappings()
        .all()
    )
    out: dict[UUID, list[dict[str, Any]]] = {}
    for r in rows:
        out.setdefault(r["run_id"], []).append(_attachment_payload(workspace_id, r))
    return out


def _pending_clarification(row: sa.RowMapping) -> dict[str, Any] | None:
    clarification = row.get("clarification")
    if (
        row["status"] == "running"
        and row.get("cancel_requested_at") is None
        and clarification
        and "answers" not in clarification
        and datetime.fromisoformat(clarification["expires_at"]) > utc_now()
    ):
        return clarification
    return None


def _run_payload(
    row: sa.RowMapping,
    cursor: int = 0,
    attachments: list[dict[str, Any]] | None = None,
    *,
    viewer_id: UUID | None = None,
) -> dict[str, Any]:
    wid = str(row["workspace_id"])
    rid = str(row["id"])
    status = str(row["status"])
    base = f"/api/v1/workspaces/{wid}/runs/{rid}"
    clarification = _pending_clarification(row)
    idea = row.get("idea_snapshot")
    return {
        "id": rid,
        "workspace_id": wid,
        "session_id": str(row["session_id"]),
        "requested_by": str(row["requested_by"]),
        "retry_of_run_id": str(row["retry_of_run_id"]) if row["retry_of_run_id"] else None,
        "status": status,
        "question": row["question"],
        "mode": row["mode"],
        "idea": {"id": idea["id"], "name": idea["name"]} if idea else None,
        "session_seq": int(row["session_seq"]),
        "base_context_version": int(row["base_context_version"]),
        "cursor": cursor,
        "attachments": attachments or [],
        "waiting_for_answer": clarification is not None,
        "pending_clarification": clarification if row["requested_by"] == viewer_id else None,
        "error_code": row["error_code"],
        "error_message": (
            PROVIDER_FAILURE_MESSAGE
            if row["error_code"] == "provider_unavailable"
            else row["error_message"]
        ),
        "created_at": row["created_at"].isoformat(),
        "started_at": row["started_at"].isoformat() if row["started_at"] else None,
        "cancel_requested_at": (
            row["cancel_requested_at"].isoformat() if row.get("cancel_requested_at") else None
        ),
        "finished_at": row["finished_at"].isoformat() if row["finished_at"] else None,
        "status_url": base,
        "events_url": f"{base}/events",
        "sources_url": f"{base}/sources",
        "report_url": f"{base}/report" if status == "completed" else None,
    }


def _constraint_name(exc: IntegrityError) -> str:
    diag = getattr(exc.orig, "diag", None)
    return str(getattr(diag, "constraint_name", "") or "")


def _session_payload(row: sa.RowMapping) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "workspace_id": str(row["workspace_id"]),
        "title": row["title"],
        "created_by": str(row["created_by"]),
        "context_version": int(row["context_version"]),
        "created_at": row["created_at"].isoformat(),
        "updated_at": row["updated_at"].isoformat(),
    }


async def _run_cursor(conn: AsyncConnection, workspace_id: UUID, run_id: UUID) -> int:
    val = await conn.scalar(
        sa.select(sa.func.coalesce(sa.func.max(run_events.c.seq), 0)).where(
            run_events.c.workspace_id == workspace_id,
            run_events.c.run_id == run_id,
        )
    )
    return int(val or 0)


async def _require_active_member_in_tx(
    conn: AsyncConnection, workspace_id: UUID, user_id: UUID, *, owner_only: bool = False
) -> str:
    row = (
        await conn.execute(
            sa.select(memberships.c.role, workspaces.c.state)
            .select_from(
                memberships.join(workspaces, workspaces.c.id == memberships.c.workspace_id)
            )
            .where(
                memberships.c.workspace_id == workspace_id,
                memberships.c.user_id == user_id,
                memberships.c.revoked_at.is_(None),
            )
        )
    ).first()
    if row is None or row.state != "active":
        raise HTTPException(status_code=404, detail="Resource not found.")
    if owner_only and row.role != "owner":
        raise HTTPException(status_code=403, detail="Workspace owner access required.")
    return str(row.role)


def _strip_nonempty(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        raise ValueError("must not be empty or whitespace")
    return stripped


class DevLoginRequest(BaseModel):
    subject: str = Field(..., min_length=1, max_length=128)
    display_name: str = Field(..., min_length=1, max_length=128)
    email: str | None = Field(None, max_length=256)


class IdeaRequest(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
    description: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=240)
    ]
    instructions: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=12000)
    ]

    @field_validator("name", "description", "instructions")
    @classmethod
    def reject_null_character(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("Null characters are not allowed.")
        return value


class CreateSessionRequest(BaseModel):
    title: str | None = Field(None, max_length=160)
    question: str | None = Field(None, min_length=1, max_length=4000)
    request_key: str | None = Field(None, min_length=1, max_length=128)
    mode: str | None = Field(None, max_length=32)
    attachment_ids: list[UUID] = Field(default_factory=list, max_length=MAX_ATTACHMENTS_PER_TURN)
    idea_id: UUID | None = None

    _check_nonempty = field_validator("question", "request_key")(_strip_nonempty)


class RenameSessionRequest(BaseModel):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]

    @field_validator("title")
    @classmethod
    def reject_null_character(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("Null characters are not allowed.")
        return value


class CreateRunRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=4000)
    request_key: str = Field(..., min_length=1, max_length=128)
    mode: str | None = Field(None, max_length=32)
    attachment_ids: list[UUID] = Field(default_factory=list, max_length=MAX_ATTACHMENTS_PER_TURN)
    idea_id: UUID | None = None

    _check_nonempty = field_validator("question", "request_key")(_strip_nonempty)


class RetryRunRequest(BaseModel):
    request_key: str = Field(..., min_length=1, max_length=128)

    _check_nonempty = field_validator("request_key")(_strip_nonempty)


class ClarificationAnswer(BaseModel):
    id: Literal["0", "1", "2"]
    answer: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


class AnswerRunRequest(BaseModel):
    request_id: UUID
    answers: list[ClarificationAnswer] = Field(min_length=1, max_length=3)


class CreateInviteRequest(BaseModel):
    role: Literal["member", "owner"] = "member"
    email_hint: str | None = Field(None, max_length=256)
    expires_hours: int = Field(72, ge=1, le=720)


class AcceptInviteRequest(BaseModel):
    token: str = Field(..., min_length=8, max_length=256)


class EmailCheckRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=254, pattern=r"^[^@\s]+@[^@\s]+$")


class FirebaseLoginRequest(BaseModel):
    id_token: str = Field(..., min_length=20, max_length=8192)


async def _find_existing_run(
    conn: AsyncConnection,
    *,
    workspace_id: UUID,
    user_id: UUID,
    request_key: str,
) -> sa.RowMapping | None:
    return (
        (
            await conn.execute(
                sa.select(runs).where(
                    runs.c.workspace_id == workspace_id,
                    runs.c.requested_by == user_id,
                    runs.c.request_key == request_key,
                )
            )
        )
        .mappings()
        .first()
    )


async def _lock_run_request(
    conn: AsyncConnection, workspace_id: UUID, user_id: UUID, request_key: str
) -> None:
    await conn.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"qua:run-request:{workspace_id}:{user_id}:{request_key}"},
    )


async def _admit_run_in_tx(
    conn: AsyncConnection,
    *,
    config: HostedConfig,
    dbos_client: DBOSClient,
    workspace_id: UUID,
    session_id: UUID,
    user_id: UUID,
    question: str,
    mode: str,
    request_key: str,
    retry_of_run_id: UUID | None = None,
    expected_context_version: int | None = None,
    request_fingerprint: str | None = None,
    attachment_ids: Sequence[UUID] = (),
    idea_id: UUID | None = None,
    idea_snapshot: dict[str, str] | None = None,
) -> tuple[sa.RowMapping, bool]:
    """Check idempotency, reserve quota, insert ``qua.runs``, and enqueue in DBOS."""
    resolved_mode = resolve_mode(mode)
    fp = request_fingerprint or _fingerprint(
        session_id=session_id,
        question=question,
        mode=resolved_mode,
        retry_of_run_id=retry_of_run_id,
        attachment_ids=attachment_ids,
        idea_id=idea_id,
    )
    await _lock_run_request(conn, workspace_id, user_id, request_key)
    existing = await _find_existing_run(
        conn, workspace_id=workspace_id, user_id=user_id, request_key=request_key
    )
    if existing is not None:
        if existing["request_fingerprint"] != fp:
            raise _api_error(
                409,
                "idempotency_conflict",
                "request_key was already used with different parameters.",
            )
        return existing, False

    sess_row = (
        (
            await conn.execute(
                sa.select(sessions)
                .where(sessions.c.workspace_id == workspace_id, sessions.c.id == session_id)
                .with_for_update()
            )
        )
        .mappings()
        .first()
    )
    if sess_row is None:
        raise HTTPException(status_code=404, detail="Resource not found.")
    if (
        expected_context_version is not None
        and int(sess_row["context_version"]) != expected_context_version
    ):
        raise _api_error(
            409,
            "context_advanced",
            "Session context advanced since the original run. Submit a fresh question instead.",
        )

    active_id = await conn.scalar(
        sa.select(runs.c.id).where(
            runs.c.workspace_id == workspace_id,
            runs.c.session_id == session_id,
            runs.c.status.in_(("queued", "running")),
        )
    )
    if active_id is not None:
        raise _api_error(
            409,
            "session_busy",
            "Another run is already queued or running in this session.",
        )

    if idea_id is not None:
        idea = (
            (
                await conn.execute(
                    sa.select(workspace_ideas).where(_idea_scope(workspace_id, idea_id))
                )
            )
            .mappings()
            .first()
        )
        if idea is None:
            raise _api_error(422, "idea_unavailable", "The selected Idea is unavailable.")
        idea_snapshot = {
            "id": str(idea["id"]),
            "name": idea["name"],
            "instructions": idea["instructions"],
        }

    if attachment_ids:
        if len(set(attachment_ids)) != len(attachment_ids):
            raise _api_error(422, "invalid_request", "Duplicate attachment IDs are not allowed.")
        att_rows = (
            (
                await conn.execute(
                    sa.select(
                        session_attachments.c.id,
                        session_attachments.c.session_id,
                        session_attachments.c.uploaded_by,
                    )
                    .where(
                        session_attachments.c.workspace_id == workspace_id,
                        session_attachments.c.id.in_(list(attachment_ids)),
                    )
                    .order_by(session_attachments.c.id.asc())
                    .with_for_update()
                )
            )
            .mappings()
            .all()
        )
        by_id = {r["id"]: r for r in att_rows}
        unstaged_ids: list[UUID] = []
        for aid in attachment_ids:
            att = by_id.get(aid)
            if att is None:
                raise _api_error(
                    422, "invalid_attachment", "One or more attachments are unavailable."
                )
            if att["session_id"] is not None:
                if att["session_id"] != session_id:
                    raise _api_error(
                        422, "invalid_attachment", "Attachment belongs to a different session."
                    )
            else:
                if att["uploaded_by"] != user_id:
                    raise _api_error(
                        403,
                        "invalid_attachment",
                        "Cannot attach another member's unstaged upload.",
                    )
                unstaged_ids.append(aid)
        if unstaged_ids:
            await conn.execute(
                sa.update(session_attachments)
                .where(
                    session_attachments.c.workspace_id == workspace_id,
                    session_attachments.c.id.in_(unstaged_ids),
                    session_attachments.c.session_id.is_(None),
                )
                .values(session_id=session_id)
            )

    now = utc_now()
    period_start = current_period_start(now)
    quota_row = await ensure_and_lock_quota_period(conn, workspace_id, period_start)
    available = int(quota_row["budget_limit"]) - (
        int(quota_row["used"]) + int(quota_row["reserved"])
    )
    reserve_amt = config.per_run_token_limit or 0
    if (reserve_amt > 0 and available < reserve_amt) or (reserve_amt == 0 and available <= 0):
        raise _api_error(
            429,
            "quota_exceeded",
            "Workspace quota exceeded for the current period.",
        )

    max_seq = await conn.scalar(
        sa.select(sa.func.coalesce(sa.func.max(runs.c.session_seq), 0)).where(
            runs.c.workspace_id == workspace_id,
            runs.c.session_id == session_id,
        )
    )
    next_seq = int(max_seq or 0) + 1
    run_id = uuid.uuid4()
    wf_id = workflow_id_for(workspace_id, run_id)

    if reserve_amt > 0:
        await conn.execute(
            sa.update(workspace_quota_periods)
            .where(
                workspace_quota_periods.c.workspace_id == workspace_id,
                workspace_quota_periods.c.period_start == period_start,
            )
            .values(reserved=int(quota_row["reserved"]) + reserve_amt)
        )

    profile_snap = {
        "profile": config.model_profile,
        "reader_profile": config.reader_profile,
        "enable_istfin": config.enable_istfin,
        "allowed_tools": list(config.allowed_tools),
    }
    inserted = (
        (
            await conn.execute(
                pg.insert(runs)
                .values(
                    workspace_id=workspace_id,
                    id=run_id,
                    session_id=session_id,
                    requested_by=user_id,
                    retry_of_run_id=retry_of_run_id,
                    quota_period_start=period_start,
                    workflow_id=wf_id,
                    status="queued",
                    question=question,
                    mode=resolved_mode,
                    profile_snapshot=profile_snap,
                    idea_snapshot=idea_snapshot,
                    request_key=request_key,
                    request_fingerprint=fp,
                    base_context_version=int(sess_row["context_version"]),
                    session_seq=next_seq,
                    reserved_amount=reserve_amt,
                    usage_status="pending",
                    created_at=now,
                )
                .returning(runs)
            )
        )
        .mappings()
        .one()
    )

    await conn.execute(
        pg.insert(run_events).values(
            workspace_id=workspace_id,
            run_id=run_id,
            seq=1,
            kind="phase",
            data={"label": "queued"},
            created_at=now,
        )
    )
    if attachment_ids:
        await conn.execute(
            pg.insert(run_attachments).values(
                [
                    {
                        "workspace_id": workspace_id,
                        "run_id": run_id,
                        "attachment_id": aid,
                        "position": pos,
                    }
                    for pos, aid in enumerate(attachment_ids)
                ]
            )
        )
    await conn.execute(
        sa.update(sessions)
        .where(sessions.c.workspace_id == workspace_id, sessions.c.id == session_id)
        .values(updated_at=now)
    )
    await conn.run_sync(
        lambda sync_conn: enqueue_run_in_transaction(
            sync_conn,
            dbos_client,
            queue_name=config.queue_name,
            workspace_id=workspace_id,
            run_id=run_id,
        )
    )
    return inserted, True


@router.get("/livez")
async def livez() -> dict[str, str]:
    return {"service": "qua-saas", "status": "ok"}


@router.get("/healthz")
async def healthz(request: Request) -> dict[str, str]:
    engine: AsyncEngine = request.app.state.engine
    try:
        async with engine.connect() as conn:
            await conn.execute(sa.text("SELECT 1"))
    except Exception as err:
        raise HTTPException(status_code=503, detail="Database unavailable.") from err
    return {"service": "qua-saas", "status": "ok"}


@router.get("/api/v1/auth/config")
async def auth_config(request: Request) -> dict[str, Any]:
    config: HostedConfig = request.app.state.config
    firebase: FirebaseVerifier = request.app.state.firebase
    return {
        "firebase": firebase.public_config(),
        "dev_auth_enabled": config.dev_auth_enabled,
    }


@router.post("/api/v1/auth/dev-login")
async def dev_login(req: DevLoginRequest, request: Request, response: Response) -> dict[str, Any]:
    config: HostedConfig = request.app.state.config
    if not config.dev_auth_enabled:
        raise HTTPException(status_code=404, detail="Not found.")
    engine: AsyncEngine = request.app.state.engine
    uid = await upsert_user(
        engine,
        issuer="dev",
        subject=req.subject,
        display_name=req.display_name,
        email=req.email,
    )
    csrf = set_session_cookie(
        response, user_id=uid, config=config, secret=request.app.state.session_secret
    )
    return {
        "user": {
            "id": str(uid),
            "display_name": req.display_name,
            "email": req.email,
        },
        "csrf_token": csrf,
    }


def _require_app_origin(request: Request) -> FirebaseVerifier:
    config: HostedConfig = request.app.state.config
    if (request.headers.get("origin") or "").rstrip("/") != config.app_origin.rstrip("/"):
        raise HTTPException(status_code=403, detail="Origin mismatch.")
    firebase: FirebaseVerifier = request.app.state.firebase
    if not firebase.configured():
        raise _api_error(503, "auth_unavailable", "Sign-in is not configured.")
    return firebase


def _reject_disposable(email: str) -> None:
    if is_disposable_email(email):
        raise _api_error(
            400, "email_not_allowed", "Use a permanent email address, not a disposable one."
        )


@router.post("/api/v1/auth/email-check")
async def email_check(req: EmailCheckRequest, request: Request) -> dict[str, bool]:
    """Pre-check before the sign-in link is sent, so no email goes to throwaway addresses."""
    _require_app_origin(request)
    _reject_disposable(req.email)
    return {"ok": True}


@router.post("/api/v1/auth/firebase")
async def firebase_login(
    req: FirebaseLoginRequest, request: Request, response: Response
) -> dict[str, Any]:
    firebase = _require_app_origin(request)
    config: HostedConfig = request.app.state.config
    try:
        claims = await firebase.verify(req.id_token)
    except Exception as err:
        raise HTTPException(status_code=401, detail="Sign-in verification failed.") from err
    email = str(claims["email"])
    _reject_disposable(email)
    name = str(claims.get("name") or email.partition("@")[0])
    uid = await upsert_user(
        request.app.state.engine,
        issuer=f"https://securetoken.google.com/{config.firebase_project_id}",
        subject=str(claims["sub"]),
        display_name=name,
        email=email,
    )
    csrf = set_session_cookie(
        response, user_id=uid, config=config, secret=request.app.state.session_secret
    )
    return {"user": {"id": str(uid), "display_name": name, "email": email}, "csrf_token": csrf}


@router.get("/api/v1/auth/me")
async def auth_me(request: Request, actor: ActorDep) -> dict[str, Any]:
    engine: AsyncEngine = request.app.state.engine
    async with actor_tx(engine, actor.user_id) as conn:
        row = (
            (
                await conn.execute(
                    sa.select(users.c.id, users.c.display_name, users.c.email).where(
                        users.c.id == actor.user_id
                    )
                )
            )
            .mappings()
            .first()
        )
    if row is None:
        raise HTTPException(status_code=401, detail="User not found.")
    return {
        "user": {
            "id": str(row["id"]),
            "display_name": row["display_name"],
            "email": row["email"],
        },
        "csrf_token": actor.csrf_token,
    }


@router.post("/api/v1/auth/logout")
async def auth_logout(
    request: Request,
    response: Response,
    _actor: CsrfDep,
) -> dict[str, bool]:
    config: HostedConfig = request.app.state.config
    response.delete_cookie(
        config.cookie_name,
        path="/",
        secure=config.cookie_secure,
        httponly=True,
        samesite="lax",
    )
    return {"ok": True}


@router.get("/api/v1/workspaces")
async def list_workspaces(request: Request, actor: ActorDep) -> dict[str, Any]:
    engine: AsyncEngine = request.app.state.engine
    async with actor_tx(engine, actor.user_id) as conn:
        rows = (
            (
                await conn.execute(
                    sa.select(
                        workspaces.c.id,
                        workspaces.c.slug,
                        workspaces.c.name,
                        workspaces.c.default_period_budget,
                        memberships.c.role,
                    )
                    .select_from(
                        workspaces.join(memberships, memberships.c.workspace_id == workspaces.c.id)
                    )
                    .where(
                        memberships.c.user_id == actor.user_id,
                        memberships.c.revoked_at.is_(None),
                        workspaces.c.state == "active",
                    )
                    .order_by(workspaces.c.name.asc())
                )
            )
            .mappings()
            .all()
        )
    return {
        "workspaces": [
            {
                "id": str(r["id"]),
                "slug": r["slug"],
                "name": r["name"],
                "role": r["role"],
                "default_period_budget": int(r["default_period_budget"]),
            }
            for r in rows
        ]
    }


@router.get("/api/v1/workspaces/{workspace_id}/ideas")
async def list_ideas(request: Request, member: MemberDep) -> dict[str, Any]:
    async with workspace_tx(request.app.state.engine, member.workspace_id, member.user_id) as conn:
        await _require_active_member_in_tx(conn, member.workspace_id, member.user_id)
        rows = await conn.execute(
            sa.select(workspace_ideas.c.id, workspace_ideas.c.name, workspace_ideas.c.description)
            .where(workspace_ideas.c.workspace_id == member.workspace_id)
            .order_by(sa.func.lower(workspace_ideas.c.name))
        )
        return {"ideas": [_idea_summary(row) for row in rows.mappings()]}


@router.get("/api/v1/workspaces/{workspace_id}/ideas/{idea_id}")
async def get_idea(idea_id: UUID, request: Request, member: MemberDep) -> dict[str, str]:
    async with workspace_tx(request.app.state.engine, member.workspace_id, member.user_id) as conn:
        await _require_active_member_in_tx(conn, member.workspace_id, member.user_id)
        row = (
            (
                await conn.execute(
                    sa.select(workspace_ideas).where(_idea_scope(member.workspace_id, idea_id))
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            raise HTTPException(status_code=404, detail="Idea not found.")
        return {**_idea_summary(row), "instructions": row["instructions"]}


async def _change_idea(
    request: Request,
    member: WorkspaceMembership,
    statement: sa.Insert | sa.Update | sa.Delete,
    action: str,
) -> dict[str, str]:
    try:
        async with workspace_tx(
            request.app.state.engine, member.workspace_id, member.user_id
        ) as conn:
            await _require_active_member_in_tx(
                conn, member.workspace_id, member.user_id, owner_only=True
            )
            result = await conn.execute(statement.returning(workspace_ideas))
            row = result.mappings().one_or_none()
            if row is None:
                raise HTTPException(status_code=404, detail="Idea not found.")
            await conn.execute(
                pg.insert(audit_events).values(
                    workspace_id=member.workspace_id,
                    id=uuid.uuid4(),
                    actor_user_id=member.user_id,
                    action=action,
                    target_type="idea",
                    target_id=str(row["id"]),
                    metadata={"name": row["name"]},
                    created_at=utc_now(),
                )
            )
            return {**_idea_summary(row), "instructions": row["instructions"]}
    except IntegrityError as exc:
        if _constraint_name(exc) == "uq_workspace_ideas_name":
            raise _api_error(
                409, "idea_name_taken", "An Idea with this name already exists."
            ) from exc
        raise


@router.post("/api/v1/workspaces/{workspace_id}/ideas", status_code=201)
async def create_idea(
    req: IdeaRequest, request: Request, member: OwnerDep, _csrf: CsrfDep
) -> dict[str, str]:
    stmt = sa.insert(workspace_ideas).values(
        workspace_id=member.workspace_id, id=uuid.uuid4(), **req.model_dump()
    )
    return await _change_idea(request, member, stmt, "idea_created")


@router.put("/api/v1/workspaces/{workspace_id}/ideas/{idea_id}")
async def update_idea(
    idea_id: UUID, req: IdeaRequest, request: Request, member: OwnerDep, _csrf: CsrfDep
) -> dict[str, str]:
    stmt = (
        sa.update(workspace_ideas)
        .where(_idea_scope(member.workspace_id, idea_id))
        .values(**req.model_dump())
    )
    return await _change_idea(request, member, stmt, "idea_updated")


@router.delete("/api/v1/workspaces/{workspace_id}/ideas/{idea_id}")
async def delete_idea(
    idea_id: UUID, request: Request, member: OwnerDep, _csrf: CsrfDep
) -> dict[str, bool]:
    stmt = sa.delete(workspace_ideas).where(_idea_scope(member.workspace_id, idea_id))
    await _change_idea(request, member, stmt, "idea_deleted")
    return {"deleted": True}


@router.post("/api/v1/workspaces/{workspace_id}/sessions", status_code=201)
async def create_session(
    req: CreateSessionRequest,
    request: Request,
    member: MemberDep,
    _csrf: CsrfDep,
) -> dict[str, Any]:
    if req.question is not None and not req.request_key:
        raise _api_error(422, "invalid_request", "request_key is required when submitting a run.")
    if req.question is None and req.attachment_ids:
        raise _api_error(422, "invalid_request", "question is required when attaching files.")
    if req.question is None and req.idea_id is not None:
        raise _api_error(422, "invalid_request", "A question is required when using an Idea.")

    engine: AsyncEngine = request.app.state.engine
    config: HostedConfig = request.app.state.config
    dbos_client: DBOSClient = request.app.state.dbos_client
    now = utc_now()
    session_id = uuid.uuid4()
    raw_title = (req.title or req.question or "New research").strip()
    title = raw_title if len(raw_title) <= 80 else raw_title[:77].rstrip() + "..."

    mode = resolve_mode(req.mode)
    fingerprint = None
    async with workspace_tx(engine, member.workspace_id, member.user_id) as conn:
        await _require_active_member_in_tx(conn, member.workspace_id, member.user_id)
        existing = None
        if req.question is not None and req.request_key is not None:
            fingerprint = _fingerprint(
                session_id=None,
                question=req.question,
                mode=mode,
                retry_of_run_id=None,
                title=title,
                attachment_ids=req.attachment_ids,
                idea_id=req.idea_id,
            )
            await _lock_run_request(conn, member.workspace_id, member.user_id, req.request_key)
            existing = await _find_existing_run(
                conn,
                workspace_id=member.workspace_id,
                user_id=member.user_id,
                request_key=req.request_key,
            )

        run_out = None
        if existing is not None:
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
            # Earlier releases hashed the allocated session ID for new sessions as well.
            legacy_match = (
                existing["session_seq"] == 1
                and sess_row["created_by"] == member.user_id
                and sess_row["title"] == title
                and existing["request_fingerprint"]
                == _fingerprint(
                    session_id=existing["session_id"],
                    question=req.question or "",
                    mode=mode,
                    retry_of_run_id=None,
                    attachment_ids=req.attachment_ids,
                    idea_id=req.idea_id,
                )
            )
            if existing["request_fingerprint"] != fingerprint and not legacy_match:
                raise _api_error(409, "idempotency_conflict", "Request key was already used.")
            cursor = await _run_cursor(conn, member.workspace_id, existing["id"])
            att_map = await _run_attachments_map(conn, member.workspace_id, [existing["id"]])
            run_out = _run_payload(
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
                run_row, _ = await _admit_run_in_tx(
                    conn,
                    config=config,
                    dbos_client=dbos_client,
                    workspace_id=member.workspace_id,
                    session_id=session_id,
                    user_id=member.user_id,
                    question=req.question,
                    mode=mode,
                    request_key=req.request_key,
                    request_fingerprint=fingerprint,
                    attachment_ids=req.attachment_ids,
                    idea_id=req.idea_id,
                )
                att_map = await _run_attachments_map(conn, member.workspace_id, [run_row["id"]])
                run_out = _run_payload(
                    run_row,
                    cursor=1,
                    attachments=att_map.get(run_row["id"]),
                    viewer_id=member.user_id,
                )

    return {
        "session": _session_payload(sess_row),
        "run": run_out,
    }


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
                        .distinct(runs.c.session_id)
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
            {
                "id": str(r["id"]),
                "title": r["title"],
                "created_by": str(r["created_by"]),
                "context_version": int(r["context_version"]),
                "created_at": r["created_at"].isoformat(),
                "updated_at": r["updated_at"].isoformat(),
                "latest_run": latest_by_session.get(r["id"]),
            }
            for r in rows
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
        att_map = await _run_attachments_map(conn, member.workspace_id, [r["id"] for r in run_rows])
    return {
        "session": _session_payload(sess_row),
        "runs": [
            _run_payload(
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
    """Change a session's title. Any active workspace member may rename it; the
    workspace's RLS decides which sessions they can reach."""
    engine: AsyncEngine = request.app.state.engine
    async with workspace_tx(engine, member.workspace_id, member.user_id) as conn:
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
        await conn.execute(
            pg.insert(audit_events).values(
                workspace_id=member.workspace_id,
                id=uuid.uuid4(),
                actor_user_id=member.user_id,
                action="session_renamed",
                target_type="session",
                target_id=str(session_id),
                metadata={"from_title": str(sess_row["title"]), "to_title": req.title},
                created_at=utc_now(),
            )
        )
    return {"session": _session_payload(updated)}


@router.delete("/api/v1/workspaces/{workspace_id}/sessions/{session_id}")
async def delete_session(
    session_id: UUID,
    request: Request,
    member: MemberDep,
    _csrf: CsrfDep,
) -> dict[str, Any]:
    engine: AsyncEngine = request.app.state.engine
    async with workspace_tx(engine, member.workspace_id, member.user_id) as conn:
        role = await _require_active_member_in_tx(conn, member.workspace_id, member.user_id)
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
            raise _api_error(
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
        await conn.execute(
            pg.insert(audit_events).values(
                workspace_id=member.workspace_id,
                id=uuid.uuid4(),
                actor_user_id=member.user_id,
                action="session_deleted",
                target_type="session",
                target_id=str(session_id),
                metadata={"title": str(sess_row["title"]), "run_count": run_count},
                created_at=utc_now(),
            )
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
            raise _api_error(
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
        raise _api_error(err.status_code, err.code, str(err)) from err

    engine: AsyncEngine = request.app.state.engine
    attachment_id = uuid.uuid4()
    now = utc_now()
    async with workspace_tx(engine, member.workspace_id, member.user_id) as conn:
        await _require_active_member_in_tx(conn, member.workspace_id, member.user_id)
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
                raise _api_error(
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
    return {"attachment": _attachment_payload(member.workspace_id, row)}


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
        role = await _require_active_member_in_tx(conn, member.workspace_id, member.user_id)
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
            raise _api_error(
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
    fp = _fingerprint(
        session_id=session_id,
        question=req.question,
        mode=mode,
        retry_of_run_id=None,
        attachment_ids=req.attachment_ids,
        idea_id=req.idea_id,
    )
    try:
        async with workspace_tx(engine, member.workspace_id, member.user_id) as conn:
            await _require_active_member_in_tx(conn, member.workspace_id, member.user_id)
            run_row, created = await _admit_run_in_tx(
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
            cursor = 1 if created else await _run_cursor(conn, member.workspace_id, run_row["id"])
            att_map = await _run_attachments_map(conn, member.workspace_id, [run_row["id"]])
    except IntegrityError as exc:
        cname = _constraint_name(exc)
        if "uq_runs_active_session" in cname:
            raise _api_error(
                409, "session_busy", "Another run is already queued or running in this session."
            ) from exc
        if "uq_runs_idempotency" in cname:
            async with workspace_tx(engine, member.workspace_id, member.user_id) as conn:
                existing = await _find_existing_run(
                    conn,
                    workspace_id=member.workspace_id,
                    user_id=member.user_id,
                    request_key=req.request_key,
                )
                if existing is not None:
                    if existing["request_fingerprint"] != fp:
                        raise _api_error(
                            409,
                            "idempotency_conflict",
                            "request_key was already used with different parameters.",
                        ) from exc
                    cursor = await _run_cursor(conn, member.workspace_id, existing["id"])
                    att_map = await _run_attachments_map(
                        conn, member.workspace_id, [existing["id"]]
                    )
                    return {
                        "run": _run_payload(
                            existing,
                            cursor=cursor,
                            attachments=att_map.get(existing["id"]),
                            viewer_id=member.user_id,
                        ),
                        "deduplicated": True,
                    }
        raise
    return {
        "run": _run_payload(
            run_row,
            cursor=cursor,
            attachments=att_map.get(run_row["id"]),
            viewer_id=member.user_id,
        ),
        "deduplicated": not created,
    }


@router.get("/api/v1/workspaces/{workspace_id}/runs/{run_id}")
async def get_run(
    run_id: UUID,
    request: Request,
    member: MemberDep,
) -> dict[str, Any]:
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
        cursor = await _run_cursor(conn, member.workspace_id, run_id)
        att_map = await _run_attachments_map(conn, member.workspace_id, [row["id"]])
    return {
        "run": _run_payload(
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
        await _require_active_member_in_tx(conn, member.workspace_id, member.user_id)
        row = (
            (await conn.execute(sa.select(runs).where(*scope).with_for_update())).mappings().first()
        )
        if row is None:
            raise HTTPException(status_code=404, detail="Resource not found.")
        if row["requested_by"] != member.user_id:
            raise _api_error(403, "answer_forbidden", "Only the run submitter can answer.")
        clarification = _pending_clarification(row)
        if clarification is None or clarification["request_id"] != req.request_id.hex:
            raise _api_error(409, "clarification_closed", "This question is no longer open.")
        questions = clarification["questions"]
        answers = {item.id: item.answer for item in req.answers}
        if len(req.answers) != len(questions) or answers.keys() != {q["id"] for q in questions}:
            raise _api_error(422, "invalid_answers", "Provide one answer for each question.")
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
async def get_run_sources(
    run_id: UUID,
    request: Request,
    member: MemberDep,
) -> dict[str, Any]:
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
        ev_rows = (
            (
                await conn.execute(
                    sa.select(
                        evidence_records.c.evidence_id,
                        evidence_records.c.tool,
                        evidence_records.c.provenance,
                        evidence_records.c.recorded_at,
                    )
                    .where(
                        evidence_records.c.workspace_id == member.workspace_id,
                        evidence_records.c.run_id == run_id,
                    )
                    .order_by(evidence_records.c.recorded_at.asc())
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
        "evidence": [
            {
                "id": e["evidence_id"],
                "tool": e["tool"],
                "provenance": e["provenance"],
                "recorded_at": e["recorded_at"].isoformat(),
            }
            for e in ev_rows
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
        role = await _require_active_member_in_tx(conn, member.workspace_id, member.user_id)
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
            max_seq = await _run_cursor(conn, member.workspace_id, run_id)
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
                max_seq = await _run_cursor(conn, member.workspace_id, run_id)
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
        cursor = await _run_cursor(conn, member.workspace_id, run_id)
        att_map = await _run_attachments_map(conn, member.workspace_id, [run_id])

    if cancel_wf_id is not None:
        try:
            await asyncio.to_thread(dbos_client.cancel_workflow, cancel_wf_id)
        except Exception as exc:
            _LOG.warning("DBOS cancel_workflow(%s) returned warning: %s", cancel_wf_id, exc)

    return {
        "run": _run_payload(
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
            await _require_active_member_in_tx(conn, member.workspace_id, member.user_id)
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
                raise _api_error(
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
            orig_fp = _fingerprint(
                session_id=orig["session_id"],
                question=str(orig["question"]),
                mode=resolve_mode(str(orig["mode"])),
                retry_of_run_id=orig["id"],
                attachment_ids=orig_atts,
                idea_id=orig["idea_snapshot"]["id"] if orig["idea_snapshot"] else None,
            )
            run_row, created = await _admit_run_in_tx(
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
            cursor = 1 if created else await _run_cursor(conn, member.workspace_id, run_row["id"])
            att_map = await _run_attachments_map(conn, member.workspace_id, [run_row["id"]])
    except IntegrityError as exc:
        cname = _constraint_name(exc)
        if "uq_runs_active_session" in cname:
            raise _api_error(
                409, "session_busy", "Another run is already queued or running in this session."
            ) from exc
        if "uq_runs_idempotency" in cname:
            async with workspace_tx(engine, member.workspace_id, member.user_id) as conn:
                existing = await _find_existing_run(
                    conn,
                    workspace_id=member.workspace_id,
                    user_id=member.user_id,
                    request_key=req.request_key,
                )
                if existing is not None:
                    if orig_fp is not None and existing["request_fingerprint"] != orig_fp:
                        raise _api_error(
                            409,
                            "idempotency_conflict",
                            "request_key was already used with different parameters.",
                        ) from exc
                    cursor = await _run_cursor(conn, member.workspace_id, existing["id"])
                    att_map = await _run_attachments_map(
                        conn, member.workspace_id, [existing["id"]]
                    )
                    return {
                        "run": _run_payload(
                            existing,
                            cursor=cursor,
                            attachments=att_map.get(existing["id"]),
                            viewer_id=member.user_id,
                        ),
                        "deduplicated": True,
                    }
        raise
    return {
        "run": _run_payload(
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
            "summary": row.get("summary"),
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


@router.get("/api/v1/workspaces/{workspace_id}/members")
async def list_members(
    request: Request,
    member: MemberDep,
) -> dict[str, Any]:
    engine: AsyncEngine = request.app.state.engine
    async with workspace_tx(engine, member.workspace_id, member.user_id) as conn:
        rows = (
            (
                await conn.execute(
                    sa.select(
                        memberships.c.user_id,
                        memberships.c.role,
                        memberships.c.created_at,
                        memberships.c.revoked_at,
                        users.c.display_name,
                        users.c.email,
                    )
                    .select_from(memberships.join(users, users.c.id == memberships.c.user_id))
                    .where(memberships.c.workspace_id == member.workspace_id)
                    .order_by(memberships.c.created_at.asc())
                )
            )
            .mappings()
            .all()
        )
    return {
        "members": [
            {
                "user_id": str(r["user_id"]),
                "display_name": r["display_name"],
                "email": r["email"],
                "role": r["role"],
                "active": r["revoked_at"] is None,
                "created_at": r["created_at"].isoformat(),
                "revoked_at": r["revoked_at"].isoformat() if r["revoked_at"] else None,
            }
            for r in rows
        ]
    }


@router.post("/api/v1/workspaces/{workspace_id}/invites", status_code=201)
async def create_invite(
    req: CreateInviteRequest,
    request: Request,
    member: OwnerDep,
    _csrf: CsrfDep,
) -> dict[str, Any]:
    engine: AsyncEngine = request.app.state.engine
    raw_token = secrets.token_urlsafe(32)
    digest = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    now = utc_now()
    expires_at = now + timedelta(hours=req.expires_hours)
    invite_id = uuid.uuid4()

    async with workspace_tx(engine, member.workspace_id, member.user_id) as conn:
        await _require_active_member_in_tx(
            conn, member.workspace_id, member.user_id, owner_only=True
        )
        await conn.execute(
            pg.insert(workspace_invites).values(
                workspace_id=member.workspace_id,
                id=invite_id,
                token_digest=digest,
                role=req.role,
                email_hint=req.email_hint,
                created_by=member.user_id,
                expires_at=expires_at,
                created_at=now,
            )
        )
        await conn.execute(
            pg.insert(audit_events).values(
                workspace_id=member.workspace_id,
                id=uuid.uuid4(),
                actor_user_id=member.user_id,
                action="invite_created",
                target_type="workspace_invite",
                target_id=str(invite_id),
                metadata={"role": req.role, "email_hint": req.email_hint},
                created_at=now,
            )
        )
    return {
        "invite_id": str(invite_id),
        "token": raw_token,
        "role": req.role,
        "expires_at": expires_at.isoformat(),
    }


@router.post("/api/v1/invites/accept")
async def accept_invite(
    req: AcceptInviteRequest,
    request: Request,
    actor: CsrfDep,
) -> dict[str, Any]:
    engine: AsyncEngine = request.app.state.engine
    digest = hashlib.sha256(req.token.encode("utf-8")).hexdigest()
    now = utc_now()

    async with invite_tx(engine, actor.user_id, digest) as conn:
        user_exists = await conn.scalar(sa.select(users.c.id).where(users.c.id == actor.user_id))
        if user_exists is None:
            raise HTTPException(status_code=401, detail="User not found.")
        row = (
            (
                await conn.execute(
                    sa.select(workspace_invites).where(workspace_invites.c.token_digest == digest)
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            raise _api_error(404, "invite_not_found", "Invitation not found.")

        wid: UUID = row["workspace_id"]
        await conn.execute(
            sa.text("SELECT set_config('app.workspace_id', :wid, true)"),
            {"wid": str(wid)},
        )
        locked = (
            (
                await conn.execute(
                    sa.select(workspace_invites)
                    .where(
                        workspace_invites.c.workspace_id == wid,
                        workspace_invites.c.id == row["id"],
                    )
                    .with_for_update()
                )
            )
            .mappings()
            .one()
        )
        if locked["consumed_at"] is not None:
            raise _api_error(409, "invite_consumed", "Invitation has already been used.")
        if locked["expires_at"] <= now:
            raise _api_error(410, "invite_expired", "Invitation has expired.")

        # Serialize changes that can alter the set of active owners.
        ws_state = await conn.scalar(
            sa.select(workspaces.c.state).where(workspaces.c.id == wid).with_for_update()
        )
        if ws_state != "active":
            raise _api_error(404, "invite_not_found", "Workspace is unavailable.")

        role = await conn.scalar(
            pg.insert(memberships)
            .values(
                workspace_id=wid,
                user_id=actor.user_id,
                role=locked["role"],
                created_at=now,
                revoked_at=None,
            )
            .on_conflict_do_update(
                index_elements=["workspace_id", "user_id"],
                set_={
                    "role": sa.case(
                        (
                            memberships.c.revoked_at.is_(None) & (memberships.c.role == "owner"),
                            "owner",
                        ),
                        else_=locked["role"],
                    ),
                    "revoked_at": None,
                },
            )
            .returning(memberships.c.role)
        )
        await conn.execute(
            sa.update(workspace_invites)
            .where(
                workspace_invites.c.workspace_id == wid,
                workspace_invites.c.id == locked["id"],
            )
            .values(consumed_at=now, consumed_by=actor.user_id)
        )
        await conn.execute(
            pg.insert(audit_events).values(
                workspace_id=wid,
                id=uuid.uuid4(),
                actor_user_id=actor.user_id,
                action="invite_accepted",
                target_type="membership",
                target_id=str(actor.user_id),
                metadata={"invite_id": str(locked["id"]), "role": role},
                created_at=now,
            )
        )
    return {"workspace_id": str(wid), "role": role}


@router.post("/api/v1/workspaces/{workspace_id}/members/{target_user_id}/revoke")
async def revoke_member(
    target_user_id: UUID,
    request: Request,
    member: OwnerDep,
    _csrf: CsrfDep,
) -> dict[str, Any]:
    engine: AsyncEngine = request.app.state.engine
    now = utc_now()

    async with workspace_tx(engine, member.workspace_id, member.user_id) as conn:
        state = await conn.scalar(
            sa.select(workspaces.c.state)
            .where(workspaces.c.id == member.workspace_id)
            .with_for_update()
        )
        if state != "active":
            raise HTTPException(status_code=404, detail="Resource not found.")
        actor_role = await conn.scalar(
            sa.select(memberships.c.role).where(
                memberships.c.workspace_id == member.workspace_id,
                memberships.c.user_id == member.user_id,
                memberships.c.revoked_at.is_(None),
            )
        )
        if actor_role != "owner":
            raise HTTPException(status_code=403, detail="Workspace owner access required.")
        target = (
            (
                await conn.execute(
                    sa.select(memberships)
                    .where(
                        memberships.c.workspace_id == member.workspace_id,
                        memberships.c.user_id == target_user_id,
                    )
                    .with_for_update()
                )
            )
            .mappings()
            .first()
        )
        if target is None or target["revoked_at"] is not None:
            raise HTTPException(status_code=404, detail="Active membership not found.")
        if target["role"] == "owner":
            owners_count = await conn.scalar(
                sa.select(sa.func.count())
                .select_from(memberships)
                .where(
                    memberships.c.workspace_id == member.workspace_id,
                    memberships.c.role == "owner",
                    memberships.c.revoked_at.is_(None),
                )
            )
            if int(owners_count or 0) <= 1:
                raise _api_error(
                    409, "last_owner", "Cannot revoke the last active workspace owner."
                )

        await conn.execute(
            sa.update(memberships)
            .where(
                memberships.c.workspace_id == member.workspace_id,
                memberships.c.user_id == target_user_id,
            )
            .values(revoked_at=now)
        )
        await conn.execute(
            pg.insert(audit_events).values(
                workspace_id=member.workspace_id,
                id=uuid.uuid4(),
                actor_user_id=member.user_id,
                action="member_revoked",
                target_type="membership",
                target_id=str(target_user_id),
                metadata={"prior_role": target["role"]},
                created_at=now,
            )
        )
    return {"user_id": str(target_user_id), "revoked_at": now.isoformat()}


@router.get("/api/v1/workspaces/{workspace_id}/usage")
async def get_usage(
    request: Request,
    member: OwnerDep,
) -> dict[str, Any]:
    engine: AsyncEngine = request.app.state.engine
    period = current_period_start()
    async with workspace_tx(engine, member.workspace_id) as conn:
        quota = (
            (
                await conn.execute(
                    sa.select(
                        workspace_quota_periods.c.budget_limit,
                        workspace_quota_periods.c.reserved,
                        workspace_quota_periods.c.used,
                    ).where(
                        workspace_quota_periods.c.workspace_id == member.workspace_id,
                        workspace_quota_periods.c.period_start == period,
                    )
                )
            )
            .mappings()
            .first()
        )
        if quota is None:
            default_budget = await conn.scalar(
                sa.select(workspaces.c.default_period_budget).where(
                    workspaces.c.id == member.workspace_id
                )
            )
            if default_budget is None:
                raise HTTPException(status_code=404, detail="Resource not found.")
            budget_limit, reserved, used = int(default_budget), 0, 0
        else:
            budget_limit = int(quota["budget_limit"])
            reserved = int(quota["reserved"])
            used = int(quota["used"])
        recent = (
            (
                await conn.execute(
                    sa.select(
                        runs.c.id,
                        runs.c.status,
                        runs.c.reserved_amount,
                        runs.c.settled_amount,
                        runs.c.usage_status,
                        runs.c.created_at,
                    )
                    .where(runs.c.workspace_id == member.workspace_id)
                    .order_by(runs.c.created_at.desc())
                    .limit(20)
                )
            )
            .mappings()
            .all()
        )
    remaining = max(0, budget_limit - (used + reserved))
    return {
        "unit": "tokens",
        "period_start": period.isoformat(),
        "budget_limit": budget_limit,
        "reserved": reserved,
        "used": used,
        "remaining": remaining,
        "recent_runs": [
            {
                "id": str(r["id"]),
                "status": r["status"],
                "reserved_amount": int(r["reserved_amount"]),
                "settled_amount": r["settled_amount"],
                "usage_status": r["usage_status"],
                "created_at": r["created_at"].isoformat(),
            }
            for r in recent
        ],
    }


@router.get("/api/v1/workspaces/{workspace_id}/audit")
async def get_audit(
    request: Request,
    member: OwnerDep,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    engine: AsyncEngine = request.app.state.engine
    async with workspace_tx(engine, member.workspace_id) as conn:
        rows = (
            (
                await conn.execute(
                    sa.select(audit_events)
                    .where(audit_events.c.workspace_id == member.workspace_id)
                    .order_by(audit_events.c.created_at.desc())
                    .limit(limit)
                )
            )
            .mappings()
            .all()
        )
    return {
        "events": [
            {
                "id": str(r["id"]),
                "actor_user_id": str(r["actor_user_id"]) if r["actor_user_id"] else None,
                "action": r["action"],
                "target_type": r["target_type"],
                "target_id": r["target_id"],
                "metadata": r["metadata"],
                "created_at": r["created_at"].isoformat(),
            }
            for r in rows
        ]
    }


@router.get("/api/v1/workspaces/{workspace_id}/wiki/entities/{canonical_key}/brief")
async def wiki_company_brief(
    canonical_key: str,
    request: Request,
    member: MemberDep,
    include_notes: bool = True,
) -> dict[str, Any]:
    engine: AsyncEngine = request.app.state.engine
    async with workspace_tx(engine, member.workspace_id, member.user_id) as conn:
        try:
            view = await fetch_company_brief_view(conn, canonical_key)
        except ToolError as exc:
            raise _api_error(422, "invalid_wiki_symbol", str(exc)) from None
        if view is None:
            raise _api_error(404, "wiki_entity_not_found", "Company is unavailable in the wiki.")
        view["notes"] = (
            await fetch_notes(conn, member.workspace_id, UUID(view["entity"]["id"]))
            if include_notes
            else []
        )
        return view


@router.get("/api/v1/workspaces/{workspace_id}/wiki/changes")
async def wiki_changes(
    request: Request,
    member: MemberDep,
    symbol: str | None = None,
    since_commit_seq: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=250)] = 50,
) -> dict[str, Any]:
    try:
        key = bist_key(symbol) if symbol is not None else None
    except ToolError as exc:
        raise _api_error(422, "invalid_wiki_symbol", str(exc)) from None
    engine: AsyncEngine = request.app.state.engine
    async with workspace_tx(engine, member.workspace_id, member.user_id) as conn:
        return await query_changes(
            conn, canonical_key=key, since_commit_seq=since_commit_seq, limit=limit
        )


@router.get("/api/v1/workspaces/{workspace_id}/wiki/scans")
async def wiki_scans(request: Request, member: MemberDep) -> dict[str, Any]:
    engine: AsyncEngine = request.app.state.engine
    async with workspace_tx(engine, member.workspace_id, member.user_id) as conn:
        return {"scans": await list_saved_scans(conn, member.workspace_id)}


@router.get("/api/v1/workspaces/{workspace_id}/wiki/scans/{scan_id}/runs/{run_id}")
async def wiki_scan_run(
    scan_id: UUID, run_id: UUID, request: Request, member: MemberDep
) -> dict[str, Any]:
    engine: AsyncEngine = request.app.state.engine
    async with workspace_tx(engine, member.workspace_id, member.user_id) as conn:
        run = await fetch_scan_run(conn, member.workspace_id, scan_id, run_id)
    if run is None:
        raise _api_error(404, "wiki_scan_run_not_found", "Saved scan run was not found.")
    return run


@router.get("/api/v1/workspaces/{workspace_id}/wiki/feeds/status")
async def wiki_feeds_status(request: Request, member: MemberDep) -> dict[str, Any]:
    engine: AsyncEngine = request.app.state.engine
    async with workspace_tx(engine, member.workspace_id, member.user_id) as conn:
        return await fetch_feed_status(conn)
