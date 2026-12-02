# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Shared stock wiki reads for worker and API connections."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection, Mapping
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg
from sqlalchemy.ext.asyncio import AsyncConnection

from trading_r1.saas.wiki import models as db
from trading_r1.saas.wiki.adapters import bist_key, resolve_bist_reporting_group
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
    if row is None:
        alias = db.entity_aliases
        row = (
            (
                await conn.execute(
                    sa.select(db.entities)
                    .select_from(alias.join(db.entities, alias.c.entity_id == db.entities.c.id))
                    .where(
                        alias.c.alias_kind == "ticker",
                        alias.c.alias_value == key.removeprefix("XIST:"),
                    )
                )
            )
            .mappings()
            .one_or_none()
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


async def resolve_active_members(
    conn: AsyncConnection, universe_key: str, as_of: date
) -> dict[str, date]:
    membership = db.universe_memberships
    universe, member = db.entities.alias("universe"), db.entities.alias("member")
    rows = await conn.execute(
        sa.select(member.c.canonical_key, sa.func.max(membership.c.effective_from))
        .select_from(
            membership.join(universe, universe.c.id == membership.c.universe_entity_id).join(
                member, member.c.id == membership.c.member_entity_id
            )
        )
        .where(
            universe.c.canonical_key == universe_key,
            membership.c.effective_from <= as_of,
            sa.or_(membership.c.effective_to.is_(None), membership.c.effective_to > as_of),
        )
        .group_by(member.c.canonical_key)
        .order_by(member.c.canonical_key)
    )
    return {key: start for key, start in rows}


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
    canonical_key: str,
    *,
    expected_hashes: Mapping[str, str] | None = None,
) -> Row | None:
    key, entity = await resolve_entity_key(conn, canonical_key)
    if entity is None:
        return None

    if expected_hashes is None:
        expected_hashes = dossier_params_hashes(key, entity)
    bundle = await read_entity_cache_bundle(conn, key, expected_hashes=expected_hashes)
    profile = _cached_rows(bundle, "profile")
    observations = db.observations
    key_metrics = [
        json_row(row)
        for row in (
            await conn.execute(
                sa.select(observations)
                .where(
                    observations.c.entity_id == entity["id"],
                    observations.c.superseded_by.is_(None),
                )
                .order_by(
                    observations.c.metric_key,
                    observations.c.period_end.desc(),
                    observations.c.commit_seq.desc(),
                )
                .distinct(observations.c.metric_key)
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
        "holders": _cached_rows(bundle, "holders"),
        "events": event_rows,
        "source_revisions": revisions,
        "freshness": {},
        "refresh_errors": {},
    }
