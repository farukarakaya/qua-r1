# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Shared FastAPI dependencies, payloads, audit logging, and run admission helpers."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

import sqlalchemy as sa
from dbos import DBOSClient
from fastapi import Depends, HTTPException
from sqlalchemy.dialects import postgresql as pg
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from trading_r1.runtime.modes import resolve_mode
from trading_r1.saas.auth import (
    Actor,
    WorkspaceMembership,
    require_actor,
    require_workspace_member,
    require_workspace_owner,
    verify_csrf,
)
from trading_r1.saas.config import HostedConfig
from trading_r1.saas.db import (
    current_period_start,
    ensure_and_lock_quota_period,
    utc_now,
    workspace_tx,
)
from trading_r1.saas.events import PROVIDER_FAILURE_MESSAGE
from trading_r1.saas.models import (
    audit_events,
    memberships,
    run_attachments,
    run_events,
    runs,
    session_attachments,
    sessions,
    workspace_ideas,
    workspaces,
)
from trading_r1.saas.worker import enqueue_run_in_transaction, workflow_id_for

ActorDep = Annotated[Actor, Depends(require_actor)]
CsrfDep = Annotated[Actor, Depends(verify_csrf)]
MemberDep = Annotated[WorkspaceMembership, Depends(require_workspace_member)]
OwnerDep = Annotated[WorkspaceMembership, Depends(require_workspace_owner)]


def api_error(status_code: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status_code, detail={"code": code, "message": message})


def constraint_name(exc: IntegrityError) -> str:
    diag = getattr(exc.orig, "diag", None)
    return str(getattr(diag, "constraint_name", "") or "")


def strip_nonempty(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        raise ValueError("must not be empty or whitespace")
    return stripped


def fingerprint(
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


def idea_scope(workspace_id: UUID, idea_id: UUID) -> sa.ColumnElement[bool]:
    return sa.and_(workspace_ideas.c.workspace_id == workspace_id, workspace_ideas.c.id == idea_id)


def idea_summary(row: sa.RowMapping) -> dict[str, str]:
    return {"id": str(row["id"]), "name": row["name"], "description": row["description"]}


def attachment_payload(workspace_id: UUID, row: sa.RowMapping) -> dict[str, Any]:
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


def session_payload(row: sa.RowMapping) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "workspace_id": str(row["workspace_id"]),
        "title": row["title"],
        "created_by": str(row["created_by"]),
        "context_version": int(row["context_version"]),
        "created_at": row["created_at"].isoformat(),
        "updated_at": row["updated_at"].isoformat(),
    }


def pending_clarification(row: sa.RowMapping) -> dict[str, Any] | None:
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


def run_payload(
    row: sa.RowMapping,
    cursor: int = 0,
    attachments: list[dict[str, Any]] | None = None,
    *,
    viewer_id: UUID | None = None,
) -> dict[str, Any]:
    clarification = pending_clarification(row)
    idea = row.get("idea_snapshot")
    return {
        "id": str(row["id"]),
        "workspace_id": str(row["workspace_id"]),
        "session_id": str(row["session_id"]),
        "requested_by": str(row["requested_by"]),
        "retry_of_run_id": str(row["retry_of_run_id"]) if row["retry_of_run_id"] else None,
        "status": str(row["status"]),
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
    }


async def run_cursor(conn: AsyncConnection, workspace_id: UUID, run_id: UUID) -> int:
    val = await conn.scalar(
        sa.select(sa.func.coalesce(sa.func.max(run_events.c.seq), 0)).where(
            run_events.c.workspace_id == workspace_id,
            run_events.c.run_id == run_id,
        )
    )
    return int(val or 0)


async def run_attachments_map(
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
    for row in rows:
        out.setdefault(row["run_id"], []).append(attachment_payload(workspace_id, row))
    return out


async def require_active_member_in_tx(
    conn: AsyncConnection,
    workspace_id: UUID,
    user_id: UUID,
    *,
    owner_only: bool = False,
    lock_workspace: bool = False,
) -> str:
    if lock_workspace:
        state = await conn.scalar(
            sa.select(workspaces.c.state).where(workspaces.c.id == workspace_id).with_for_update()
        )
        if state != "active":
            raise HTTPException(status_code=404, detail="Resource not found.")
        role = await conn.scalar(
            sa.select(memberships.c.role).where(
                memberships.c.workspace_id == workspace_id,
                memberships.c.user_id == user_id,
                memberships.c.revoked_at.is_(None),
            )
        )
        if role is None:
            raise HTTPException(status_code=404, detail="Resource not found.")
    else:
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
        role = row.role
    if owner_only and role != "owner":
        raise HTTPException(status_code=403, detail="Workspace owner access required.")
    return str(role)


async def record_audit(
    conn: AsyncConnection,
    *,
    workspace_id: UUID,
    actor_user_id: UUID,
    action: str,
    target_type: str,
    target_id: str,
    metadata: dict[str, Any] | None = None,
    created_at: datetime | None = None,
) -> None:
    await conn.execute(
        pg.insert(audit_events).values(
            workspace_id=workspace_id,
            id=uuid.uuid4(),
            actor_user_id=actor_user_id,
            action=action,
            target_type=target_type,
            target_id=target_id,
            metadata=metadata or {},
            created_at=created_at or utc_now(),
        )
    )


async def find_existing_run(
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


async def lock_run_request(
    conn: AsyncConnection, workspace_id: UUID, user_id: UUID, request_key: str
) -> None:
    await conn.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"qua:run-request:{workspace_id}:{user_id}:{request_key}"},
    )


async def admit_run_in_tx(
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
    """Check idempotency, verify quota, insert ``qua.runs``, and enqueue in DBOS."""
    resolved_mode = resolve_mode(mode)
    fp = request_fingerprint or fingerprint(
        session_id=session_id,
        question=question,
        mode=resolved_mode,
        retry_of_run_id=retry_of_run_id,
        attachment_ids=attachment_ids,
        idea_id=idea_id,
    )
    await lock_run_request(conn, workspace_id, user_id, request_key)
    existing = await find_existing_run(
        conn, workspace_id=workspace_id, user_id=user_id, request_key=request_key
    )
    if existing is not None:
        if existing["request_fingerprint"] != fp:
            raise api_error(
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
        raise api_error(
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
        raise api_error(
            409,
            "session_busy",
            "Another run is already queued or running in this session.",
        )

    if idea_id is not None:
        idea = (
            (
                await conn.execute(
                    sa.select(workspace_ideas).where(idea_scope(workspace_id, idea_id))
                )
            )
            .mappings()
            .first()
        )
        if idea is None:
            raise api_error(422, "idea_unavailable", "The selected Idea is unavailable.")
        idea_snapshot = {
            "id": str(idea["id"]),
            "name": idea["name"],
            "instructions": idea["instructions"],
        }

    if attachment_ids:
        if len(set(attachment_ids)) != len(attachment_ids):
            raise api_error(422, "invalid_request", "Duplicate attachment IDs are not allowed.")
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
                raise api_error(
                    422, "invalid_attachment", "One or more attachments are unavailable."
                )
            if att["session_id"] is not None:
                if att["session_id"] != session_id:
                    raise api_error(
                        422, "invalid_attachment", "Attachment belongs to a different session."
                    )
            else:
                if att["uploaded_by"] != user_id:
                    raise api_error(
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
    if available <= 0:
        raise api_error(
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

    profile_snap: dict[str, Any] = {
        "profile": config.model_profile,
        "reader_profile": config.reader_profile,
        "enable_istfin": config.enable_istfin,
    }
    if config.allowed_tools is not None:
        profile_snap["allowed_tools"] = list(config.allowed_tools)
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
                    reserved_amount=0,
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


async def handle_run_conflict(
    exc: IntegrityError,
    *,
    engine: AsyncEngine,
    workspace_id: UUID,
    user_id: UUID,
    request_key: str,
    expected_fp: str | None,
) -> dict[str, Any]:
    cname = constraint_name(exc)
    if "uq_runs_active_session" in cname:
        raise api_error(
            409, "session_busy", "Another run is already queued or running in this session."
        ) from exc
    if "uq_runs_idempotency" in cname:
        async with workspace_tx(engine, workspace_id, user_id) as conn:
            existing = await find_existing_run(
                conn, workspace_id=workspace_id, user_id=user_id, request_key=request_key
            )
            if existing is not None:
                if expected_fp is not None and existing["request_fingerprint"] != expected_fp:
                    raise api_error(
                        409,
                        "idempotency_conflict",
                        "request_key was already used with different parameters.",
                    ) from exc
                cursor = await run_cursor(conn, workspace_id, existing["id"])
                att_map = await run_attachments_map(conn, workspace_id, [existing["id"]])
                return {
                    "run": run_payload(
                        existing,
                        cursor=cursor,
                        attachments=att_map.get(existing["id"]),
                        viewer_id=user_id,
                    ),
                    "deduplicated": True,
                }
    raise exc
