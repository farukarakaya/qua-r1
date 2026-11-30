# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Separate hosted FastAPI application factory (distinct from local loopback ``service/app.py``)."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from pathlib import Path

from dbos import DBOSClient
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy.ext.asyncio import AsyncEngine

from trading_r1 import __version__
from trading_r1.saas.auth import FirebaseVerifier
from trading_r1.saas.config import HostedConfig
from trading_r1.saas.db import create_hosted_async_engine, normalize_sqlalchemy_url
from trading_r1.saas.routes import router

_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "base-uri 'none'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)


def create_hosted_app(
    config: HostedConfig | None = None,
    *,
    engine: AsyncEngine | None = None,
    dbos_client: DBOSClient | None = None,
    firebase_verifier: FirebaseVerifier | None = None,
) -> FastAPI:
    """Build the hosted multi-tenant Qua SaaS FastAPI application."""
    cfg = config or HostedConfig.from_env()
    session_secret = cfg.effective_session_secret()
    owns_engine = engine is None
    owns_client = dbos_client is None

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app_engine = engine or create_hosted_async_engine(cfg.database_url)
        client = dbos_client or DBOSClient(
            system_database_url=normalize_sqlalchemy_url(cfg.database_url)
        )
        app.state.engine = app_engine
        app.state.dbos_client = client
        try:
            yield
        finally:
            if owns_client:
                with contextlib.suppress(Exception):
                    client.destroy()
            if owns_engine:
                await app_engine.dispose()

    app = FastAPI(title="Qua SaaS", version=__version__, lifespan=lifespan)
    app.state.config = cfg
    app.state.session_secret = session_secret
    app.state.firebase = firebase_verifier or FirebaseVerifier(cfg)
    if engine is not None:
        app.state.engine = engine
    if dbos_client is not None:
        app.state.dbos_client = dbos_client

    @app.middleware("http")
    async def security_headers(request: Request, call_next: object) -> Response:
        response: Response = await call_next(request)  # type: ignore[operator]
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        if not request.url.path.startswith("/api/"):
            response.headers.setdefault("Content-Security-Policy", _CSP)
        return response

    app.include_router(router)

    static_dir = cfg.static_dir
    if static_dir is not None and static_dir.is_dir():
        _mount_spa(app, static_dir)

    return app


def _mount_spa(app: FastAPI, static_dir: Path) -> None:
    assets_dir = static_dir / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=assets_dir), name="web-assets")

    index_file = static_dir / "index.html"
    root_resolved = static_dir.resolve()

    @app.get("/{full_path:path}", include_in_schema=False)
    async def spa_fallback(full_path: str) -> Response:
        if full_path == "api" or full_path.startswith("api/") or full_path in ("livez", "healthz"):
            raise HTTPException(status_code=404, detail="Not found.")
        candidate = (root_resolved / full_path).resolve()
        if full_path and candidate.is_relative_to(root_resolved) and candidate.is_file():
            return FileResponse(candidate)
        if index_file.is_file():
            return FileResponse(index_file)
        raise HTTPException(status_code=404, detail="Not found.")
