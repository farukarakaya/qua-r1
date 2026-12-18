# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Shared stock wiki reads for worker and API connections."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection, Mapping
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from urllib.parse import urlparse
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg
from sqlalchemy.ext.asyncio import AsyncConnection

from trading_r1.saas.db import utc_now
from trading_r1.saas.wiki import models as db
from trading_r1.saas.wiki.adapters import (
    bist_key,
    fold_tr,
    normalize_dossier_period,
    resolve_bist_reporting_group,
)
from trading_r1.tools.data.bist import istanbul
from trading_r1.tools.data.market.bist_data import BistDataRequest

type Row = dict[str, Any]

_DOSSIER_DATASETS = (
    "profile",
    "income_statement",
    "balance_sheet",
    "cash_flow",
    "corporate_actions",
    "holders",
)


def _json_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return (value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, UUID | Decimal):
        return str(value)
    return value


def json_row(row: Mapping[str, Any]) -> Row:
    return {key: _json_value(value) for key, value in row.items()}


async def resolve_entity_key(conn: AsyncConnection, symbol_or_key: str) -> tuple[str, Row | None]:
    key = bist_key(symbol_or_key)
    row = (
        (await conn.execute(sa.select(db.entities).where(db.entities.c.canonical_key == key)))
        .mappings()
        .one_or_none()
    )
    if row is None:
        ticker = key.removeprefix("XIST:")
        row = (
            (
                await conn.execute(
                    sa.select(db.entities).where(db.entities.c.ticker == ticker).limit(1)
                )
            )
            .mappings()
            .first()
        )
    if row is None:
        return key, None
    return row["canonical_key"], dict(row)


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


async def read_cached_index_members(
    conn: AsyncConnection, index_key: str = "XIST:XU100"
) -> tuple[list[str], Row | None]:
    """Return sorted constituent canonical keys and the cache row for a BIST index."""
    table = db.dataset_cache
    row = (
        (
            await conn.execute(
                sa.select(table)
                .where(
                    table.c.provider == "borsapy",
                    table.c.dataset == "index_components",
                    table.c.canonical_key == index_key,
                )
                .order_by(table.c.fetched_at.desc())
                .limit(1)
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        return [], None
    payload = row["payload"] or {}
    raw_rows = payload.get("rows") if isinstance(payload, Mapping) else None
    members: set[str] = set()
    if isinstance(raw_rows, list):
        for item in raw_rows:
            symbol = item.get("symbol") if isinstance(item, Mapping) else None
            if isinstance(symbol, str) and symbol.strip():
                member_key = bist_key(symbol)
                if member_key != index_key:
                    members.add(member_key)
    return sorted(members), dict(row)


def _payload_hash(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


_CACHE_KEY_FIELDS = frozenset({"symbol", "dataset", "disclosure_id"})


def params_hash(params: Row) -> str:
    # The cache row's primary key already identifies these fields. Drop them, plus omitted
    # (None) options, so equivalent request spellings hit the same row.
    normalized = {
        key: value
        for key, value in params.items()
        if key not in _CACHE_KEY_FIELDS and value is not None
    }
    return _payload_hash(normalized)


def dossier_dataset_request(
    canonical_key: str, dataset: str, entity: Row
) -> BistDataRequest | None:
    financial_group = None
    if dataset in ("income_statement", "balance_sheet", "cash_flow"):
        financial_group, _ = resolve_bist_reporting_group(
            canonical_key,
            financial_group=entity.get("financial_group"),
            sector=entity.get("sector"),
        )
    if dataset == "cash_flow" and financial_group == "UFRS":
        return None
    return BistDataRequest(symbol=canonical_key, dataset=dataset, financial_group=financial_group)


def dossier_params_hashes(canonical_key: str, entity: Row) -> dict[str, str]:
    return {
        dataset: params_hash(request.model_dump(mode="json"))
        for dataset in _DOSSIER_DATASETS
        if (request := dossier_dataset_request(canonical_key, dataset, entity)) is not None
    }


async def read_dataset_cache(
    conn: AsyncConnection,
    *,
    provider: str,
    dataset: str,
    canonical_key: str,
    params_hash: str,
) -> Row | None:
    table = db.dataset_cache
    row = (
        (
            await conn.execute(
                sa.select(table).where(
                    table.c.provider == provider,
                    table.c.dataset == dataset,
                    table.c.canonical_key == canonical_key,
                    table.c.params_hash == params_hash,
                )
            )
        )
        .mappings()
        .one_or_none()
    )
    return dict(row) if row is not None else None


async def upsert_dataset_cache(
    conn: AsyncConnection,
    *,
    provider: str,
    dataset: str,
    canonical_key: str,
    params: Row,
    payload: Row,
    as_of: str | None,
    fetched_at: datetime,
) -> None:
    table = db.dataset_cache
    digest = params_hash(params)
    insert = pg.insert(table).values(
        provider=provider,
        dataset=dataset,
        canonical_key=canonical_key,
        params_hash=digest,
        params=params,
        payload=payload,
        content_sha256=_payload_hash(payload),
        as_of=as_of,
        fetched_at=fetched_at,
        invalidated_at=None,
    )
    await conn.execute(
        insert.on_conflict_do_update(
            index_elements=list(table.primary_key.columns),
            set_={
                "params": insert.excluded.params,
                "payload": insert.excluded.payload,
                "content_sha256": insert.excluded.content_sha256,
                "as_of": insert.excluded.as_of,
                "fetched_at": insert.excluded.fetched_at,
                "invalidated_at": sa.case(
                    (table.c.invalidated_at <= insert.excluded.fetched_at, sa.null()),
                    else_=table.c.invalidated_at,
                ),
            },
        )
    )


async def invalidate_dataset_cache(
    conn: AsyncConnection,
    targets: Collection[tuple[str, str] | tuple[str, str, str]],
    at: datetime,
) -> None:
    table = db.dataset_cache
    for target in sorted(targets):
        if len(target) == 3:
            provider, dataset, canonical_key = target
            where = (
                table.c.provider == provider,
                table.c.dataset == dataset,
                table.c.canonical_key == canonical_key,
            )
        else:
            canonical_key, dataset = target
            where = (table.c.canonical_key == canonical_key, table.c.dataset == dataset)
        await conn.execute(
            sa.update(table)
            .where(*where)
            .values(
                invalidated_at=sa.func.coalesce(sa.func.greatest(table.c.invalidated_at, at), at)
            )
        )


async def read_entity_cache_bundle(
    conn: AsyncConnection,
    canonical_key: str,
    *,
    expected_hashes: Mapping[str, str] | None = None,
) -> dict[str, Row]:
    table = db.dataset_cache
    statement = sa.select(table).where(table.c.canonical_key == canonical_key)
    if expected_hashes is not None:
        statement = statement.where(
            sa.tuple_(table.c.dataset, table.c.params_hash).in_(list(expected_hashes.items()))
        )
    rows = (
        await conn.execute(statement.order_by(table.c.fetched_at.desc(), table.c.dataset))
    ).mappings()
    bundle: dict[str, Row] = {}
    for row in rows:
        bundle.setdefault(row["dataset"], dict(row))
    return bundle


def _cached_rows(bundle: dict[str, Row], dataset: str) -> list[Row]:
    payload = bundle.get(dataset, {}).get("payload") or {}
    rows = payload.get("rows")
    return rows if isinstance(rows, list) else []


async def fetch_dossier_view(
    conn: AsyncConnection,
    entity: Row,
    bundle: dict[str, Row],
) -> Row:
    profile = _cached_rows(bundle, "profile")
    action_payload = bundle.get("corporate_actions", {}).get("payload") or {}
    observations = db.observations
    key_metrics = [
        json_row(row)
        for row in (
            await conn.execute(
                sa.select(observations)
                .where(
                    observations.c.entity_id == entity["id"],
                    observations.c.reporting_basis != "istfin_ratio",
                )
                .ext(pg.distinct_on(observations.c.metric_key))
                .order_by(
                    observations.c.metric_key,
                    observations.c.period_end.desc(),
                    observations.c.commit_seq.desc(),
                )
            )
        ).mappings()
    ]
    event_rows = [
        json_row(row)
        for row in (
            await conn.execute(
                entity_events(entity["id"])
                .order_by(
                    db.events.c.event_at.desc(),
                    db.events.c.commit_seq.desc(),
                    db.events.c.id,
                )
                .limit(20)
            )
        ).mappings()
    ]
    revision_ids = {UUID(row["source_revision_id"]) for row in key_metrics}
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
    revisions = (
        [
            json_row(row)
            for row in (
                await conn.execute(
                    sa.select(*revision_columns())
                    .where(db.source_revisions.c.id.in_(revision_ids))
                    .order_by(db.source_revisions.c.commit_seq.desc(), db.source_revisions.c.id)
                )
            ).mappings()
        ]
        if revision_ids
        else []
    )
    return {
        "entity": json_row(entity),
        "profile": profile[0] if profile else None,
        "key_metrics": key_metrics,
        "income_statement": _cached_rows(bundle, "income_statement"),
        "balance_sheet": _cached_rows(bundle, "balance_sheet"),
        "cash_flow": _cached_rows(bundle, "cash_flow"),
        "corporate_actions": _cached_rows(bundle, "corporate_actions"),
        "corporate_action_notes": action_payload.get("notes") or [],
        "holders": _cached_rows(bundle, "holders"),
        "events": event_rows,
        "source_revisions": revisions,
    }


async def read_catalyst_radar(conn: AsyncConnection) -> Row | None:
    row = (
        (await conn.execute(sa.select(db.catalyst_radar).where(db.catalyst_radar.c.id == 1)))
        .mappings()
        .one_or_none()
    )
    return dict(row) if row is not None else None


def recent_news_query(
    *,
    since: datetime,
    limit: int,
    entity_id: UUID | None = None,
) -> sa.Select:
    """Select the latest revision of each stored news article in the window."""
    events, links, revisions = db.events, db.event_sources, db.source_revisions
    published = sa.func.coalesce(revisions.c.published_at, events.c.event_at)
    latest = (
        sa.select(
            links.c.event_id,
            revisions.c.id,
            revisions.c.provider,
            revisions.c.external_id,
            revisions.c.commit_seq,
            revisions.c.title,
            revisions.c.excerpt,
            revisions.c.url,
            revisions.c.revision_key,
            events.c.summary,
            published.label("published_at"),
        )
        .select_from(
            revisions.join(links, links.c.source_revision_id == revisions.c.id).join(
                events, events.c.id == links.c.event_id
            )
        )
        .where(revisions.c.source_kind == "news_article")
        .ext(pg.distinct_on(revisions.c.provider, revisions.c.external_id))
        .order_by(
            revisions.c.provider,
            revisions.c.external_id,
            revisions.c.commit_seq.desc(),
            revisions.c.id.desc(),
            links.c.is_primary.desc(),
            links.c.event_id,
        )
    )
    if entity_id is not None:
        entity_links = db.event_entities
        latest = latest.where(
            sa.exists().where(
                entity_links.c.event_id == events.c.id,
                entity_links.c.entity_id == entity_id,
            )
        )
    recent = latest.subquery("latest_news")
    return (
        sa.select(recent)
        .where(recent.c.published_at >= since)
        .order_by(recent.c.published_at.desc(), recent.c.id.desc())
        .limit(limit)
    )


def _rank_news(rows: list[Row], query: str | None, limit: int) -> list[Row]:
    tokens = fold_tr(query).split() if query else []
    ranked: list[tuple[int, str, Row]] = []
    seen: set[tuple[str | None, str]] = set()
    for row in rows:
        article_id = str(row.get("external_id") or row.get("url") or row.get("id") or "")
        key = (row.get("provider"), article_id)
        if not article_id or key in seen:
            continue
        score = 0
        if tokens:
            title = fold_tr(str(row.get("title") or ""))
            text = fold_tr(
                " ".join(str(row.get(key) or "") for key in ("title", "summary", "excerpt"))
            )
            hits = sum(1 for token in tokens if token in text)
            if hits == 0:
                continue
            score = hits + sum(1 for token in tokens if token in title)
        seen.add(key)
        ranked.append((score, str(row.get("published_at") or ""), row))
    ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [item[2] for item in ranked[:limit]]


def _news_article(row: Mapping[str, Any]) -> Row:
    published = row["published_at"]
    if isinstance(published, datetime) and published.tzinfo is not None:
        published = published.astimezone(UTC)
    return {
        "id": str(row["id"]),
        "title": row["title"],
        "published_at": published.isoformat() if published is not None else None,
        "source": urlparse(str(row["url"] or "")).netloc.removeprefix("www."),
        "excerpt": row["excerpt"],
        "url": row["url"],
        "revision_key": row["revision_key"],
    }


async def fetch_source_revisions_by_ids(
    conn: AsyncConnection, revision_ids: Collection[str]
) -> list[Row]:
    ids: set[UUID] = set()
    for revision_id in revision_ids:
        try:
            ids.add(UUID(revision_id))
        except ValueError:
            continue
    if not ids:
        return []

    revisions, links, events = db.source_revisions, db.event_sources, db.events
    stmt = (
        sa.select(
            revisions.c.id,
            revisions.c.title,
            revisions.c.url,
            revisions.c.revision_key,
            sa.func.coalesce(revisions.c.excerpt, events.c.summary).label("excerpt"),
            sa.func.coalesce(revisions.c.published_at, events.c.event_at).label("published_at"),
        )
        .select_from(
            revisions.outerjoin(links, links.c.source_revision_id == revisions.c.id).outerjoin(
                events, events.c.id == links.c.event_id
            )
        )
        .where(revisions.c.id.in_(ids))
        .ext(pg.distinct_on(revisions.c.id))
        .order_by(revisions.c.id, links.c.is_primary.desc(), links.c.event_id)
    )
    return [_news_article(row) for row in (await conn.execute(stmt)).mappings()]


async def read_kap_disclosure_body(conn: AsyncConnection, disclosure_id: int) -> Row | None:
    """Reuse a previously stored KAP disclosure body and attachments from source_revisions."""
    revisions = db.source_revisions.c
    row = (
        (
            await conn.execute(
                sa.select(revisions.raw_payload, revisions.url)
                .where(
                    revisions.provider == "kap",
                    revisions.source_kind == "kap_disclosure",
                    revisions.external_id == str(disclosure_id),
                )
                .order_by(revisions.commit_seq.desc())
                .limit(1)
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        return None
    raw = row["raw_payload"]
    if not isinstance(raw, Mapping) or not raw.get("content"):
        return None
    published = raw.get("published_at")
    if isinstance(published, str):
        published = datetime.fromisoformat(published).astimezone(istanbul()).isoformat()
    symbols = sorted(
        {
            str(sym).removeprefix("XIST:").strip()
            for sym in (raw.get("symbols") or ())
            if str(sym).strip()
        }
    )
    item = dict(raw)
    item["id"] = disclosure_id
    item["symbols"] = symbols
    if published is not None:
        item["published_at"] = published
    item["url"] = row["url"] or f"https://www.kap.org.tr/tr/Bildirim/{disclosure_id}"
    item.setdefault("attachments", [])
    return item


async def search_stored_news(
    conn: AsyncConnection,
    *,
    query: str | None,
    canonical_key: str | None,
    days: int,
    limit: int,
) -> list[Row]:
    entity_id = None
    if canonical_key is not None:
        _, entity = await resolve_entity_key(conn, canonical_key)
        if entity is None:
            return []
        entity_id = entity["id"]
    stmt = recent_news_query(
        since=utc_now() - timedelta(days=days), limit=2000, entity_id=entity_id
    )
    rows = [dict(row) for row in (await conn.execute(stmt)).mappings()]
    return [_news_article(row) for row in _rank_news(rows, query, limit)]


async def read_active_deep_dive(conn: AsyncConnection, entity_id: UUID) -> Row | None:
    """Return the active (non-superseded) structural deep-dive row for an entity, or None."""
    table = db.company_deep_dives
    row = (
        (
            await conn.execute(
                sa.select(table).where(
                    table.c.entity_id == entity_id,
                    table.c.superseded_by.is_(None),
                )
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        return None
    dossier = json_row(row)
    if period := dossier.get("as_of_period"):
        dossier["as_of_period"] = normalize_dossier_period(period)
    return dossier


async def deep_dive_evidence(
    conn: AsyncConnection, entity_id: UUID, through_seq: int, sources: list[Row]
) -> list[Row]:
    """Use saved facts from the covered period and excerpts from pinned source revisions."""
    obs = db.observations.c
    rows = await conn.execute(
        sa.select(
            obs.metric_key,
            obs.period_type,
            obs.period_start,
            obs.period_end,
            obs.reporting_basis,
            obs.value_numeric,
            obs.unit,
            obs.currency,
            obs.source_revision_id,
        )
        .where(
            obs.entity_id == entity_id,
            obs.commit_seq <= through_seq,
            obs.status == "available",
        )
        .order_by(obs.period_end.desc(), obs.metric_key)
        .limit(500)
    )
    ids = [str(s["source_revision_id"]) for s in sources if s.get("source_revision_id")]
    revisions = await fetch_source_revisions_by_ids(conn, ids)
    return [r for r in revisions if r.get("excerpt")] + [json_row(r) for r in rows.mappings()]


async def mark_deep_dive_verified(conn: AsyncConnection, dossier_id: UUID) -> bool:
    """Never transfer a review to a newer version published during verification."""
    table = db.company_deep_dives
    return (
        await conn.scalar(
            table.update()
            .where(table.c.id == dossier_id, table.c.superseded_by.is_(None))
            .values(verified=True)
            .returning(table.c.id)
        )
        is not None
    )


async def latest_entity_commit_seq(conn: AsyncConnection, entity_id: UUID) -> int:
    """Return the highest commit_seq recorded across events and observations for an entity."""
    ev_seq = await conn.scalar(
        sa.select(sa.func.coalesce(sa.func.max(db.events.c.commit_seq), 0))
        .select_from(
            db.events.join(db.event_entities, db.event_entities.c.event_id == db.events.c.id)
        )
        .where(db.event_entities.c.entity_id == entity_id)
    )
    obs_seq = await conn.scalar(
        sa.select(sa.func.coalesce(sa.func.max(db.observations.c.commit_seq), 0)).where(
            db.observations.c.entity_id == entity_id
        )
    )
    return max(int(ev_seq or 0), int(obs_seq or 0))


def _entity_events_since(entity_id: UUID, after_commit_seq: int) -> sa.Select:
    return (
        sa.select(
            db.events.c.id,
            db.events.c.event_kind,
            db.events.c.title,
            db.events.c.summary,
            db.events.c.event_at,
            db.events.c.commit_seq,
        )
        .select_from(
            db.events.join(db.event_entities, db.event_entities.c.event_id == db.events.c.id)
        )
        .where(
            db.event_entities.c.entity_id == entity_id,
            db.events.c.commit_seq > after_commit_seq,
        )
    )


async def read_build_events(
    conn: AsyncConnection, entity_id: UUID, *, after_commit_seq: int, through_commit_seq: int
) -> list[Row]:
    """Scan the entire build window without loading source revisions."""
    stmt = (
        _entity_events_since(entity_id, after_commit_seq)
        .where(db.events.c.commit_seq <= through_commit_seq)
        .order_by(db.events.c.commit_seq, db.events.c.id)
    )
    return [json_row(row) for row in (await conn.execute(stmt)).mappings()]


async def read_entity_events_since(
    conn: AsyncConnection,
    entity_id: UUID,
    *,
    after_commit_seq: int,
    limit: int = 25,
) -> tuple[list[Row], list[Row]]:
    """Return entity events committed after ``after_commit_seq`` and their source revisions."""
    stmt = (
        _entity_events_since(entity_id, after_commit_seq)
        .order_by(db.events.c.event_at.desc(), db.events.c.commit_seq.desc())
        .limit(limit)
    )
    event_rows = [dict(row) for row in (await conn.execute(stmt)).mappings()]
    if not event_rows:
        return [], []
    event_ids = [row["id"] for row in event_rows]
    src_stmt = (
        sa.select(
            db.event_sources.c.event_id,
            db.source_revisions.c.id.label("revision_id"),
            db.source_revisions.c.title,
            db.source_revisions.c.url,
            db.source_revisions.c.revision_key,
            db.source_revisions.c.published_at,
            db.event_sources.c.is_primary,
        )
        .select_from(
            db.event_sources.join(
                db.source_revisions,
                db.source_revisions.c.id == db.event_sources.c.source_revision_id,
            )
        )
        .where(db.event_sources.c.event_id.in_(event_ids))
        .order_by(db.event_sources.c.is_primary.desc(), db.source_revisions.c.observed_at.desc())
    )
    by_event: dict[UUID, list[str]] = {}
    revisions: dict[str, Row] = {}
    for link in (await conn.execute(src_stmt)).mappings():
        rev_id = str(link["revision_id"])
        by_event.setdefault(link["event_id"], []).append(rev_id)
        revisions.setdefault(
            rev_id,
            {
                "id": rev_id,
                "title": link["title"],
                "url": link["url"],
                "revision_key": link["revision_key"],
            },
        )
    events_out = [
        {
            **json_row(row),
            "commit_seq": int(row["commit_seq"]),
            "source_revision_ids": by_event.get(row["id"], []),
        }
        for row in event_rows
    ]
    return events_out, list(revisions.values())


async def write_company_deep_dive(
    conn: AsyncConnection,
    *,
    entity_id: UUID,
    build_mode: str,
    as_of_period: str | None,
    as_of_commit_seq: int,
    sections: dict[str, Any],
    sources: list[dict[str, Any]],
    model: str | None,
    verified: bool,
    now: datetime,
) -> Row:
    """Insert a new active deep-dive version and supersede any prior active row."""
    from uuid import uuid4

    table = db.company_deep_dives
    prev = (
        (
            await conn.execute(
                sa.select(table)
                .where(table.c.entity_id == entity_id, table.c.superseded_by.is_(None))
                .with_for_update()
            )
        )
        .mappings()
        .first()
    )
    new_id = uuid4()
    version = int(prev["version"]) + 1 if prev is not None else 1
    last_full = now if build_mode == "full" or prev is None else prev["last_full_built_at"]
    if prev is not None:
        # Temporarily point prev at itself to free the partial unique index before inserting new_id.
        await conn.execute(
            sa.update(table).where(table.c.id == prev["id"]).values(superseded_by=prev["id"])
        )
    row_values = {
        "id": new_id,
        "entity_id": entity_id,
        "version": version,
        "build_mode": build_mode,
        "as_of_period": as_of_period,
        "as_of_commit_seq": as_of_commit_seq,
        "sections": sections,
        "sources": sources,
        "model": model,
        "verified": verified,
        "built_at": now,
        "last_full_built_at": last_full,
        "superseded_by": None,
    }
    await conn.execute(sa.insert(table).values(row_values))
    if prev is not None:
        await conn.execute(
            sa.update(table).where(table.c.id == prev["id"]).values(superseded_by=new_id)
        )
    return json_row(row_values)
