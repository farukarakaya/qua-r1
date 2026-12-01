# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Shared stock wiki reads for worker and API connections."""

from __future__ import annotations

from collections.abc import Collection
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncConnection

from trading_r1.saas.models import wiki_saved_scans, wiki_scan_runs, wiki_workspace_notes
from trading_r1.saas.wiki import models as db
from trading_r1.saas.wiki.adapters import bist_key

type Row = dict[str, Any]

BRIEF_SECTIONS = ("overview", "latest_earnings", "recent_developments", "risks_and_uncertainties")


def json_row(row: sa.RowMapping) -> Row:
    return {
        key: value.isoformat()
        if isinstance(value, date | datetime)
        else str(value)
        if isinstance(value, UUID | Decimal)
        else value
        for key, value in row.items()
    }


async def resolve_entity_key(conn: AsyncConnection, symbol_or_key: str) -> tuple[str, Row | None]:
    key = bist_key(symbol_or_key)
    row = (
        (await conn.execute(sa.select(db.entities).where(db.entities.c.canonical_key == key)))
        .mappings()
        .one_or_none()
    )
    return key, dict(row) if row is not None else None


def entity_events(entity_id: UUID) -> sa.Select:
    link = db.event_entities
    return sa.select(db.events).where(
        sa.exists().where(link.c.event_id == db.events.c.id, link.c.entity_id == entity_id)
    )


def revision_columns() -> tuple[sa.Column, ...]:
    revision = db.source_revisions.c
    return revision.id, revision.url, revision.title, revision.revision_key, revision.published_at


async def fetch_coverage(conn: AsyncConnection, canonical_key: str) -> list[Row]:
    table = db.source_coverage
    return [
        dict(row)
        for row in (
            await conn.execute(
                sa.select(table)
                .where(table.c.subject_key == canonical_key)
                .order_by(table.c.data_family, table.c.provider)
            )
        ).mappings()
    ]


async def fetch_company_brief_view(conn: AsyncConnection, canonical_key: str) -> Row | None:
    key, entity = await resolve_entity_key(conn, canonical_key)
    if entity is None:
        return None

    sections, state = db.brief_sections, db.brief_section_state
    rows = (
        await conn.execute(
            sa.select(
                sections,
                state.c.section_key.label("state_key"),
                state.c.pending_basis_hash,
                state.c.pending_since,
                state.c.last_error,
            )
            .select_from(state.outerjoin(sections, sections.c.id == state.c.current_section_id))
            .where(state.c.entity_id == entity["id"])
            .order_by(state.c.section_key)
        )
    ).mappings()
    pending = dict.fromkeys(BRIEF_SECTIONS, False)
    current: dict[str, Row] = {}
    key_metrics, revision_ids = [], set()
    for row in rows:
        section_key = row["state_key"]
        if section_key in pending:
            pending[section_key] = row["pending_basis_hash"] is not None
        if row["id"] is None:
            continue
        if section_key == "key_metrics":
            key_metrics = row["structured_data"]["metrics"]
        else:
            current[section_key] = json_row(row)
            current[section_key].pop("state_key")
        revision_ids.update(UUID(ref["source_revision_id"]) for ref in row["citations"])

    event_rows = [
        json_row(row)
        for row in (
            await conn.execute(
                entity_events(entity["id"])
                .order_by(
                    db.events.c.event_at.desc(), db.events.c.commit_seq.desc(), db.events.c.id
                )
                .limit(20)
            )
        ).mappings()
    ]
    event_links = db.event_sources
    event_ids = [UUID(row["id"]) for row in event_rows]
    if event_ids:
        links = await conn.execute(
            sa.select(event_links.c.event_id, event_links.c.source_revision_id)
            .join(db.source_revisions, db.source_revisions.c.id == event_links.c.source_revision_id)
            .where(event_links.c.event_id.in_(event_ids))
            .order_by(db.source_revisions.c.commit_seq.desc(), db.source_revisions.c.id)
        )
        by_event = {row["id"]: row for row in event_rows}
        for event_id, revision_id in links:
            revision_ids.add(revision_id)
            by_event[str(event_id)].setdefault("source_revision_ids", []).append(str(revision_id))

    citations = []
    if revision_ids:
        citations = [
            json_row(row)
            for row in (
                await conn.execute(
                    sa.select(*revision_columns())
                    .where(db.source_revisions.c.id.in_(revision_ids))
                    .order_by(db.source_revisions.c.commit_seq.desc(), db.source_revisions.c.id)
                )
            ).mappings()
        ]
    return {
        "entity": json_row(entity),
        "key_metrics": key_metrics,
        "sections": current,
        "pending_refresh": pending,
        "coverage": [json_row(row) for row in await fetch_coverage(conn, key)],
        "events": event_rows,
        "source_revisions": citations,
    }


async def query_changes(
    conn: AsyncConnection,
    *,
    canonical_key: str | None = None,
    canonical_keys: Collection[str] | None = None,
    since_commit_seq: int = 0,
    limit: int = 50,
) -> Row:
    """Read a single snapshot and preserve commit boundaries across pages."""
    if since_commit_seq < 0 or not 1 <= limit <= 250:
        raise ValueError("Invalid wiki change cursor or limit")
    events, obs = db.events, db.observations
    event_rows = sa.select(
        events.c.commit_seq,
        events.c.id,
        sa.literal("event").label("kind"),
    ).where(events.c.commit_seq > since_commit_seq)
    obs_rows = sa.select(
        obs.c.commit_seq,
        obs.c.id,
        sa.literal("observation").label("kind"),
    ).where(obs.c.commit_seq > since_commit_seq)
    if canonical_key is not None or canonical_keys is not None:
        entity_id = sa.select(db.entities.c.id)
        if canonical_key is not None:
            entity_id = entity_id.where(db.entities.c.canonical_key == canonical_key)
        if canonical_keys is not None:
            entity_id = entity_id.where(db.entities.c.canonical_key.in_(canonical_keys))
        link = db.event_entities
        event_rows = event_rows.where(
            sa.exists().where(link.c.event_id == events.c.id, link.c.entity_id.in_(entity_id))
        )
        obs_rows = obs_rows.where(obs.c.entity_id.in_(entity_id))

    changes = event_rows.union_all(obs_rows).cte("changes")
    page = (
        sa.select(changes).order_by(changes.c.commit_seq).fetch(limit, with_ties=True).cte("page")
    )
    watermark = sa.select(
        sa.select(sa.func.coalesce(sa.func.max(db.commits.c.commit_seq), 0))
        .scalar_subquery()
        .label("latest"),
        sa.select(sa.func.coalesce(sa.func.max(changes.c.commit_seq), 0))
        .scalar_subquery()
        .label("latest_matching"),
    ).subquery()
    obs_payload = sa.func.to_jsonb(obs.table_valued()).op("||")(
        sa.func.jsonb_build_object(
            sa.literal_column("'value_numeric'"), sa.cast(obs.c.value_numeric, sa.Text)
        )
    )
    payload = sa.case(
        (page.c.kind == "event", sa.func.to_jsonb(events.table_valued())), else_=obs_payload
    )
    rows = (
        await conn.execute(
            sa.select(watermark, page, payload.label("payload"))
            .select_from(
                watermark.outerjoin(page, sa.true())
                .outerjoin(events, (page.c.kind == "event") & (events.c.id == page.c.id))
                .outerjoin(obs, (page.c.kind == "observation") & (obs.c.id == page.c.id))
            )
            .order_by(page.c.commit_seq, page.c.kind, page.c.id)
        )
    ).all()
    latest = rows[0].latest
    last_returned = rows[-1].commit_seq or since_commit_seq
    has_more = rows[0].latest_matching > last_returned
    return {
        "canonical_key": canonical_key,
        "since_commit_seq": since_commit_seq,
        "latest_commit_seq": latest,
        "next_since_commit_seq": last_returned if has_more else max(latest, since_commit_seq),
        "has_more": has_more,
        "events": [row.payload for row in rows if row.kind == "event"],
        "observations": [row.payload for row in rows if row.kind == "observation"],
    }


async def list_saved_scans(conn: AsyncConnection, workspace_id: UUID) -> list[Row]:
    table = wiki_saved_scans
    return [
        json_row(row)
        for row in (
            await conn.execute(
                sa.select(table)
                .where(table.c.workspace_id == workspace_id)
                .order_by(table.c.updated_at.desc(), table.c.id)
            )
        ).mappings()
    ]


def _scan_runs(workspace_id: UUID, scan_id: UUID) -> sa.Select:
    table = wiki_scan_runs
    return sa.select(table).where(table.c.workspace_id == workspace_id, table.c.scan_id == scan_id)


async def fetch_scan_run(
    conn: AsyncConnection, workspace_id: UUID, scan_id: UUID, run_id: UUID
) -> Row | None:
    row = (
        (await conn.execute(_scan_runs(workspace_id, scan_id).where(wiki_scan_runs.c.id == run_id)))
        .mappings()
        .one_or_none()
    )
    return json_row(row) if row is not None else None


async def fetch_latest_scan_run(
    conn: AsyncConnection, workspace_id: UUID, scan_id: UUID
) -> Row | None:
    table = wiki_scan_runs
    row = (
        (
            await conn.execute(
                _scan_runs(workspace_id, scan_id)
                .order_by(table.c.created_at.desc(), table.c.id.desc())
                .limit(1)
            )
        )
        .mappings()
        .one_or_none()
    )
    return json_row(row) if row is not None else None


async def fetch_notes(conn: AsyncConnection, workspace_id: UUID, entity_id: UUID) -> list[Row]:
    table = wiki_workspace_notes
    return [
        json_row(row)
        for row in (
            await conn.execute(
                sa.select(table)
                .where(table.c.workspace_id == workspace_id, table.c.entity_id == entity_id)
                .order_by(table.c.created_at, table.c.id)
            )
        ).mappings()
    ]


async def fetch_feed_status(conn: AsyncConnection, *, now: datetime | None = None) -> Row:
    """Return per-feed source lag, errors, pending brief counts, and daily platform budget."""
    current = (now or datetime.now(UTC)).astimezone(UTC)
    cov = db.source_coverage
    feeds = []
    for row in (
        await conn.execute(
            sa.select(cov).order_by(cov.c.provider, cov.c.data_family, cov.c.subject_key)
        )
    ).mappings():
        item = json_row(row)
        item.pop("cursor_state", None)
        covered_through = row["covered_through"]
        item["lag_seconds"] = (
            max(0, int((current - covered_through.astimezone(UTC)).total_seconds()))
            if covered_through is not None
            else None
        )
        feeds.append(item)

    state = db.brief_section_state
    brief_row = (
        await conn.execute(
            sa.select(
                sa.func.count().filter(state.c.pending_basis_hash.is_not(None)).label("pending"),
                sa.func.min(state.c.pending_since)
                .filter(state.c.pending_basis_hash.is_not(None))
                .label("oldest_pending_since"),
                sa.func.count()
                .filter(state.c.last_error.is_not(None), state.c.retry_at.is_(None))
                .label("failed"),
                sa.func.count().filter(state.c.retry_at.is_not(None)).label("deferred"),
            )
        )
    ).one()

    usage_table = db.platform_llm_usage
    usage_row = (
        (
            await conn.execute(
                sa.select(usage_table).where(usage_table.c.usage_date == current.date())
            )
        )
        .mappings()
        .one_or_none()
    )
    return {
        "as_of": current.isoformat(),
        "feeds": feeds,
        "pending_briefs": {
            "count": int(brief_row.pending or 0),
            "oldest_pending_since": (
                brief_row.oldest_pending_since.isoformat()
                if brief_row.oldest_pending_since is not None
                else None
            ),
            "failed_count": int(brief_row.failed or 0),
            "deferred_count": int(brief_row.deferred or 0),
        },
        "platform_llm_usage": json_row(usage_row) if usage_row is not None else None,
    }
