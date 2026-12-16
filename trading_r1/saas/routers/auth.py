# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Health probe and authentication routes."""

from __future__ import annotations

from typing import Any

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncEngine

from trading_r1.saas.auth import FirebaseVerifier, set_session_cookie, upsert_user
from trading_r1.saas.config import HostedConfig
from trading_r1.saas.db import actor_tx
from trading_r1.saas.disposable import is_disposable_email
from trading_r1.saas.models import users
from trading_r1.saas.routers.common import ActorDep, CsrfDep, api_error

router = APIRouter()


class DevLoginRequest(BaseModel):
    subject: str = Field(..., min_length=1, max_length=128)
    display_name: str = Field(..., min_length=1, max_length=128)
    email: str | None = Field(None, max_length=256)


class EmailCheckRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=254, pattern=r"^[^@\s]+@[^@\s]+$")


class FirebaseLoginRequest(BaseModel):
    id_token: str = Field(..., min_length=20, max_length=8192)


def _require_app_origin(request: Request) -> FirebaseVerifier:
    config: HostedConfig = request.app.state.config
    if (request.headers.get("origin") or "").rstrip("/") != config.app_origin.rstrip("/"):
        raise HTTPException(status_code=403, detail="Origin mismatch.")
    firebase: FirebaseVerifier = request.app.state.firebase
    if not firebase.configured():
        raise api_error(503, "auth_unavailable", "Sign-in is not configured.")
    return firebase


def _reject_disposable(email: str) -> None:
    if is_disposable_email(email):
        raise api_error(
            400, "email_not_allowed", "Use a permanent email address, not a disposable one."
        )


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
