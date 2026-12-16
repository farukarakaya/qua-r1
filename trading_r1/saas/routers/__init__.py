# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Hosted SaaS API router assembling auth, workspace, session, and run routes."""

from __future__ import annotations

from fastapi import APIRouter

from trading_r1.saas.routers import auth, runs, sessions, workspaces

router = APIRouter()
router.include_router(auth.router)
router.include_router(workspaces.router)
router.include_router(sessions.router)
router.include_router(runs.router)
