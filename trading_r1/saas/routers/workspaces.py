# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Workspace, Idea, member, invite, usage, and audit routes."""

from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import timedelta
from typing import Annotated, Any, Literal
from uuid import UUID

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field, StringConstraints, field_validator
from sqlalchemy.dialects import postgresql as pg
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from trading_r1.saas.auth import WorkspaceMembership
from trading_r1.saas.db import actor_tx, current_period_start, invite_tx, utc_now, workspace_tx
from trading_r1.saas.models import (
    audit_events,
    memberships,
    runs,
    users,
    workspace_ideas,
    workspace_invites,
    workspace_quota_periods,
    workspaces,
)
from trading_r1.saas.routers.common import (
    ActorDep,
    CsrfDep,
    MemberDep,
    OwnerDep,
    api_error,
    constraint_name,
    idea_scope,
    idea_summary,
    record_audit,
    require_active_member_in_tx,
)

router = APIRouter()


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


class CreateInviteRequest(BaseModel):
    role: Literal["member", "owner"] = "member"
    email_hint: str | None = Field(None, max_length=256)
    expires_hours: int = Field(72, ge=1, le=720)


class AcceptInviteRequest(BaseModel):
    token: str = Field(..., min_length=8, max_length=256)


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
        rows = await conn.execute(
            sa.select(workspace_ideas.c.id, workspace_ideas.c.name, workspace_ideas.c.description)
            .where(workspace_ideas.c.workspace_id == member.workspace_id)
            .order_by(sa.func.lower(workspace_ideas.c.name))
        )
        return {"ideas": [idea_summary(row) for row in rows.mappings()]}


@router.get("/api/v1/workspaces/{workspace_id}/ideas/{idea_id}")
async def get_idea(idea_id: UUID, request: Request, member: MemberDep) -> dict[str, str]:
    async with workspace_tx(request.app.state.engine, member.workspace_id, member.user_id) as conn:
        row = (
            (
                await conn.execute(
                    sa.select(workspace_ideas).where(idea_scope(member.workspace_id, idea_id))
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            raise HTTPException(status_code=404, detail="Idea not found.")
        return {**idea_summary(row), "instructions": row["instructions"]}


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
            await require_active_member_in_tx(
                conn, member.workspace_id, member.user_id, owner_only=True
            )
            row = (
                (await conn.execute(statement.returning(workspace_ideas))).mappings().one_or_none()
            )
            if row is None:
                raise HTTPException(status_code=404, detail="Idea not found.")
            await record_audit(
                conn,
                workspace_id=member.workspace_id,
                actor_user_id=member.user_id,
                action=action,
                target_type="idea",
                target_id=str(row["id"]),
                metadata={"name": row["name"]},
            )
            return {**idea_summary(row), "instructions": row["instructions"]}
    except IntegrityError as exc:
        if constraint_name(exc) == "uq_workspace_ideas_name":
            raise api_error(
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
        .where(idea_scope(member.workspace_id, idea_id))
        .values(**req.model_dump())
    )
    return await _change_idea(request, member, stmt, "idea_updated")


@router.delete("/api/v1/workspaces/{workspace_id}/ideas/{idea_id}")
async def delete_idea(
    idea_id: UUID, request: Request, member: OwnerDep, _csrf: CsrfDep
) -> dict[str, bool]:
    stmt = sa.delete(workspace_ideas).where(idea_scope(member.workspace_id, idea_id))
    await _change_idea(request, member, stmt, "idea_deleted")
    return {"deleted": True}


@router.get("/api/v1/workspaces/{workspace_id}/members")
async def list_members(request: Request, member: MemberDep) -> dict[str, Any]:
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
        await require_active_member_in_tx(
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
        await record_audit(
            conn,
            workspace_id=member.workspace_id,
            actor_user_id=member.user_id,
            action="invite_created",
            target_type="workspace_invite",
            target_id=str(invite_id),
            metadata={"role": req.role, "email_hint": req.email_hint},
            created_at=now,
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
            raise api_error(404, "invite_not_found", "Invitation not found.")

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
            raise api_error(409, "invite_consumed", "Invitation has already been used.")
        if locked["expires_at"] <= now:
            raise api_error(410, "invite_expired", "Invitation has expired.")

        # Serialize changes that can alter the set of active owners.
        ws_state = await conn.scalar(
            sa.select(workspaces.c.state).where(workspaces.c.id == wid).with_for_update()
        )
        if ws_state != "active":
            raise api_error(404, "invite_not_found", "Workspace is unavailable.")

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
        await record_audit(
            conn,
            workspace_id=wid,
            actor_user_id=actor.user_id,
            action="invite_accepted",
            target_type="membership",
            target_id=str(actor.user_id),
            metadata={"invite_id": str(locked["id"]), "role": role},
            created_at=now,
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
        await require_active_member_in_tx(
            conn, member.workspace_id, member.user_id, owner_only=True, lock_workspace=True
        )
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
                raise api_error(409, "last_owner", "Cannot revoke the last active workspace owner.")

        await conn.execute(
            sa.update(memberships)
            .where(
                memberships.c.workspace_id == member.workspace_id,
                memberships.c.user_id == target_user_id,
            )
            .values(revoked_at=now)
        )
        await record_audit(
            conn,
            workspace_id=member.workspace_id,
            actor_user_id=member.user_id,
            action="member_revoked",
            target_type="membership",
            target_id=str(target_user_id),
            metadata={"prior_role": target["role"]},
            created_at=now,
        )
    return {"user_id": str(target_user_id), "revoked_at": now.isoformat()}


@router.get("/api/v1/workspaces/{workspace_id}/usage")
async def get_usage(request: Request, member: OwnerDep) -> dict[str, Any]:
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
