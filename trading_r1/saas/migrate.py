# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Programmatic Alembic and DBOS schema migration, role provisioning, and workspace setup."""

from __future__ import annotations

import re
import uuid
from pathlib import Path
from uuid import UUID

import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from dbos._serialization import DefaultSerializer
from dbos._sys_db import SystemDatabase
from sqlalchemy.dialects import postgresql as pg

from trading_r1.saas.db import current_period_start, normalize_sqlalchemy_url, utc_now
from trading_r1.saas.models import memberships, users, workspace_quota_periods, workspaces

_ROLE_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


def _valid_ident(name: str, kind: str = "role") -> str:
    if not _ROLE_RE.fullmatch(name):
        raise ValueError(f"invalid PostgreSQL {kind} identifier: {name!r}")
    return name


def _sql_literal(value: str) -> str:
    if "\x00" in value:
        raise ValueError("NUL byte not allowed in SQL literal")
    return "'" + value.replace("'", "''") + "'"


def run_migrations(database_url: str) -> None:
    """Apply ``qua`` Alembic migrations and ``dbos`` system migrations."""
    sa_url = normalize_sqlalchemy_url(database_url)
    cfg = Config()
    cfg.set_main_option("script_location", str(_MIGRATIONS_DIR))
    engine = sa.create_engine(sa_url, future=True)
    try:
        with engine.connect() as conn:
            conn.execute(sa.text("SELECT pg_advisory_xact_lock(hashtext('qua.alembic_version'))"))
            cfg.attributes["connection"] = conn
            version = MigrationContext.configure(
                conn, opts={"version_table_schema": "qua"}
            ).get_current_heads()
            # The squashed initial schema reused the original revision ID.
            if version == ("0001_initial_qua_saas",) and conn.scalar(
                sa.text(
                    "SELECT to_regclass('wiki.commit_seq') IS NOT NULL "
                    "AND to_regclass('wiki.commit_counter') IS NULL"
                )
            ):
                command.stamp(cfg, "0012_wiki_cache_schema")
            command.upgrade(cfg, "head")
            conn.commit()
    finally:
        engine.dispose()

    sys_db = SystemDatabase.create(
        system_database_url=sa_url,
        engine_kwargs={},
        engine=None,
        schema="dbos",
        serializer=DefaultSerializer(),
        executor_id="migrator",
        use_listen_notify=False,
    )
    try:
        sys_db.run_migrations()
    finally:
        sys_db.destroy()


def apply_role_grants(
    admin_url: str,
    *,
    api_role: str = "qua_api",
    api_password: str | None = None,
    worker_role: str = "qua_worker",
    worker_password: str | None = None,
) -> None:
    """Create or update non-owner ``NOBYPASSRLS`` runtime roles and scoped grants."""
    api = _valid_ident(api_role)
    worker = _valid_ident(worker_role)
    if api == worker:
        raise ValueError("API and worker roles must be distinct")
    sa_url = normalize_sqlalchemy_url(admin_url)
    engine = sa.create_engine(sa_url, future=True)
    try:
        with engine.begin() as conn:
            for role, pwd in ((api, api_password), (worker, worker_password)):
                exists = conn.execute(
                    sa.text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": role}
                ).scalar()
                if not exists:
                    if pwd is not None:
                        pwd_lit = _sql_literal(pwd)
                        conn.execute(
                            sa.text(
                                f"CREATE ROLE {role} LOGIN PASSWORD {pwd_lit} "
                                "NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS"
                            )
                        )
                    else:
                        conn.execute(
                            sa.text(
                                f"CREATE ROLE {role} LOGIN "
                                "NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS"
                            )
                        )
                else:
                    conn.execute(
                        sa.text(
                            f"ALTER ROLE {role} NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS"
                        )
                    )
                    if pwd is not None:
                        pwd_lit = _sql_literal(pwd)
                        conn.execute(sa.text(f"ALTER ROLE {role} WITH PASSWORD {pwd_lit}"))

            conn.execute(sa.text(f"GRANT USAGE ON SCHEMA qua TO {api}, {worker}"))
            conn.execute(sa.text(f"GRANT USAGE ON SCHEMA wiki TO {api}, {worker}"))
            conn.execute(
                sa.text(
                    "REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON ALL TABLES IN SCHEMA wiki "
                    f"FROM {api}"
                )
            )
            conn.execute(sa.text(f"GRANT SELECT ON ALL TABLES IN SCHEMA wiki TO {api}"))
            conn.execute(
                sa.text(
                    f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA wiki TO {worker}"
                )
            )
            conn.execute(
                sa.text(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA wiki TO {worker}")
            )
            conn.execute(sa.text(f"GRANT SELECT, INSERT, UPDATE ON qua.users TO {api}"))
            conn.execute(
                sa.text(
                    "GRANT SELECT, INSERT, UPDATE ON "
                    "qua.workspaces, qua.memberships, qua.workspace_invites, "
                    "qua.workspace_quota_periods, qua.sessions, qua.runs, qua.run_events "
                    f"TO {api}"
                )
            )
            conn.execute(sa.text(f"GRANT DELETE ON qua.sessions TO {api}"))
            conn.execute(
                sa.text(
                    "GRANT SELECT, INSERT, UPDATE, DELETE ON "
                    f"qua.session_attachments, qua.workspace_ideas TO {api}"
                )
            )
            conn.execute(sa.text(f"GRANT SELECT, INSERT ON qua.run_attachments TO {api}"))
            conn.execute(sa.text(f"GRANT SELECT, INSERT ON qua.audit_events TO {api}"))
            conn.execute(
                sa.text(
                    "GRANT SELECT ON qua.evidence_records, qua.session_sources, qua.reports "
                    f"TO {api}"
                )
            )

            conn.execute(sa.text(f"GRANT USAGE ON SCHEMA dbos TO {api}"))
            conn.execute(
                sa.text(
                    "GRANT SELECT, INSERT, UPDATE ON "
                    "dbos.workflow_status, dbos.workflow_input, dbos.notifications "
                    f"TO {api}"
                )
            )
            conn.execute(
                sa.text(
                    "GRANT SELECT ON "
                    "dbos.operation_outputs, dbos.workflow_output, dbos.queues, "
                    "dbos.application_versions "
                    f"TO {api}"
                )
            )
            conn.execute(sa.text(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA dbos TO {api}"))

            conn.execute(
                sa.text(
                    "GRANT SELECT ON qua.users, qua.workspaces, qua.memberships, "
                    f"qua.session_attachments, qua.run_attachments TO {worker}"
                )
            )
            conn.execute(
                sa.text(
                    "GRANT SELECT, INSERT, UPDATE ON "
                    "qua.workspace_quota_periods, qua.sessions, qua.runs, qua.run_events, "
                    "qua.evidence_records, qua.session_sources, qua.reports "
                    f"TO {worker}"
                )
            )
            conn.execute(sa.text(f"GRANT USAGE ON SCHEMA dbos TO {worker}"))
            conn.execute(
                sa.text(
                    f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA dbos TO {worker}"
                )
            )
            conn.execute(
                sa.text(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA dbos TO {worker}")
            )
            conn.execute(sa.text(f"GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA dbos TO {worker}"))
    finally:
        engine.dispose()


def provision_workspace(
    admin_url: str,
    *,
    slug: str,
    name: str,
    owner_issuer: str,
    owner_subject: str,
    owner_name: str,
    owner_email: str | None = None,
    budget_limit: int = 2_000_000,
) -> tuple[UUID, UUID]:
    """Provision an initial workspace, owner user, active membership, and current quota period."""
    if not _SLUG_RE.fullmatch(slug):
        raise ValueError(f"invalid workspace slug {slug!r}")
    sa_url = normalize_sqlalchemy_url(admin_url)
    engine = sa.create_engine(sa_url, future=True)
    now = utc_now()
    period_start = current_period_start(now)
    wid = uuid.uuid4()
    uid = uuid.uuid4()
    try:
        with engine.begin() as conn:
            existing_uid = conn.scalar(
                sa.select(users.c.id).where(
                    users.c.identity_issuer == owner_issuer,
                    users.c.identity_subject == owner_subject,
                )
            )
            if existing_uid is not None:
                uid = existing_uid
            else:
                conn.execute(
                    pg.insert(users).values(
                        id=uid,
                        identity_issuer=owner_issuer,
                        identity_subject=owner_subject,
                        email=owner_email,
                        display_name=owner_name,
                        created_at=now,
                        updated_at=now,
                    )
                )

            conn.execute(
                sa.text("SELECT set_config('app.workspace_id', :wid, true)"),
                {"wid": str(wid)},
            )
            conn.execute(
                pg.insert(workspaces).values(
                    id=wid,
                    slug=slug,
                    name=name,
                    state="active",
                    default_period_budget=budget_limit,
                    created_at=now,
                    updated_at=now,
                )
            )
            conn.execute(
                pg.insert(memberships).values(
                    workspace_id=wid,
                    user_id=uid,
                    role="owner",
                    created_at=now,
                    revoked_at=None,
                )
            )
            conn.execute(
                pg.insert(workspace_quota_periods).values(
                    workspace_id=wid,
                    period_start=period_start,
                    budget_limit=budget_limit,
                    reserved=0,
                    used=0,
                )
            )
    finally:
        engine.dispose()
    return wid, uid
