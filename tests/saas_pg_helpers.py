# SPDX-License-Identifier: Apache-2.0

"""Shared PostgreSQL + RLS test harness for hosted SaaS integration tests."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy.engine import make_url

from trading_r1.saas.migrate import apply_role_grants, provision_workspace, run_migrations


def role_url(base_url: str, role: str, password: str) -> str:
    url = make_url(base_url).set(username=role, password=password)
    return url.render_as_string(hide_password=False)


def setup_test_postgres(cls: type[unittest.TestCase]) -> tuple[str, str, str]:
    """Start or attach to a test PostgreSQL server, migrate, and configure runtime roles."""
    admin_url = os.environ.get("QUA_TEST_DATABASE_URL", "").strip()
    if not admin_url:
        try:
            import pgserver
        except ImportError as exc:
            raise unittest.SkipTest("QUA_TEST_DATABASE_URL and pgserver unavailable") from exc
        tmpdir = tempfile.TemporaryDirectory(prefix="qua_pg_")
        cls.addClassCleanup(tmpdir.cleanup)
        server = pgserver.get_server(str(Path(tmpdir.name) / "data"))
        cls.addClassCleanup(server.cleanup)
        admin_url = str(server.get_uri())

    run_migrations(admin_url)
    apply_role_grants(
        admin_url,
        api_role="qua_api",
        api_password="api-test-password",
        worker_role="qua_worker",
        worker_password="worker-test-password",
    )
    return (
        admin_url,
        role_url(admin_url, "qua_api", "api-test-password"),
        role_url(admin_url, "qua_worker", "worker-test-password"),
    )


def provision_test_workspace(
    admin_url: str,
    prefix: str,
    name: str,
    *,
    budget_limit: int = 50_000,
) -> tuple[UUID, UUID, str]:
    subject = f"{prefix}-{name}-{uuid4().hex[:8]}"
    workspace, user = provision_workspace(
        admin_url,
        slug=subject,
        name=name,
        owner_issuer="dev",
        owner_subject=subject,
        owner_name=subject,
        owner_email=f"{subject}@example.com",
        budget_limit=budget_limit,
    )
    return workspace, user, subject
