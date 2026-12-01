# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Transactional ingestion of normalized public wiki data."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg
from sqlalchemy.ext.asyncio import AsyncConnection

from trading_r1.saas.db import utc_now
from trading_r1.saas.wiki import models as db
from trading_r1.saas.wiki.commits import _lock_commit_counter, allocate_commit_seq

type SourceKey = tuple[str, str, str, str]
type Row = dict[str, Any]

_SOURCE_KEY = ("provider", "source_kind", "external_id", "revision_key")
_OBSERVATION_VALUE = ("value_numeric", "status", "inapplicable_reason", "source_revision_id")
_METRIC_BASES = ("XI_29", "UFRS", "market_bar_split_adj", "istfin_ratio")
_METRIC_SOURCES = ("statement", "price_series", "ratio_series")
_METRIC_FAMILIES = ("financial_statements", "daily_prices", "daily_ratios")


@dataclass(frozen=True, kw_only=True)
class EntityInput:
    canonical_key: str
    entity_kind: str
    name: str
    exchange: str | None = None
    ticker: str | None = None
    isin: str | None = None
    currency: str | None = None
    sector: str | None = None
    financial_group: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    aliases: tuple[tuple[str, str], ...] = ()
    merge_existing: bool = False


@dataclass(frozen=True, kw_only=True)
class SourceRevisionInput:
    provider: str
    source_kind: str
    external_id: str
    revision_key: str
    content_sha256: str
    reuse_policy: str
    retention_mode: str
    title: str
    url: str | None = None
    published_at: datetime | None = None
    observed_at: datetime | None = None
    raw_payload: Any = None
    excerpt: str | None = None
    is_update: bool = False
    is_correction: bool = False
    supersedes: SourceKey | None = None
    disclosure_type: str | None = None
    entity_keys: tuple[str, ...] = ()

    @property
    def key(self) -> SourceKey:
        return self.provider, self.source_kind, self.external_id, self.revision_key


@dataclass(frozen=True, kw_only=True)
class ObservationInput:
    entity_key: str
    metric_key: str
    period_type: str
    period_end: date
    reporting_basis: str
    status: str
    unit: str
    source_key: SourceKey
    value_numeric: Decimal | int | None = None
    inapplicable_reason: str | None = None
    period_start: date | None = None
    currency: str | None = None
    derived_from: list[str] | None = None
    published_at: datetime | None = None
    observed_at: datetime | None = None


@dataclass(frozen=True, kw_only=True)
class EventEntityInput:
    entity_key: str
    role: str = "subject"
    confidence: Decimal = Decimal("1.00")


@dataclass(frozen=True, kw_only=True)
class EventSourceInput:
    source_key: SourceKey
    is_primary: bool = False
    attribution: str | None = None


@dataclass(frozen=True, kw_only=True)
class EventInput:
    event_kind: str
    title: str
    summary: str
    event_at: datetime
    entities: tuple[EventEntityInput, ...] = ()
    sources: tuple[EventSourceInput, ...] = ()
    primary_filing_key: str | None = None
    event_id: UUID | None = None
    observed_at: datetime | None = None
    confidence: Decimal = Decimal("1.00")
    grouping_tier: str = "deterministic"
    disclosure_type: str | None = None
    major_corporate_event: bool = False
    material_risk: bool = False


@dataclass(frozen=True, kw_only=True)
class UniverseMembershipInput:
    universe_key: str
    member_key: str
    effective_from: date
    source_key: SourceKey
    effective_to: date | None = None


@dataclass(frozen=True, kw_only=True)
class CoverageWindow:
    provider: str
    data_family: str
    subject_key: str
    covered_from: datetime | None = None
    covered_through: datetime | None = None
    cursor_state: dict[str, Any] | None = None
    scope_params: dict[str, Any] | None = None
    error_code: str | None = None
    error_message: str | None = None


@dataclass(frozen=True, kw_only=True)
class IngestBatch:
    actor_kind: str
    summary: str
    coverage: CoverageWindow
    entities: tuple[EntityInput, ...] = ()
    source_revisions: tuple[SourceRevisionInput, ...] = ()
    observations: tuple[ObservationInput, ...] = ()
    events: tuple[EventInput, ...] = ()
    universe_memberships: tuple[UniverseMembershipInput, ...] = ()
    checked_at: datetime | None = None


@dataclass(frozen=True)
class IngestResult:
    commit_seq: int | None
    source_revision_ids: dict[SourceKey, UUID]

    @property
    def changed(self) -> bool:
        return self.commit_seq is not None


@dataclass
class _Changes:
    rows: dict[sa.Table, list[Row]] = field(default_factory=lambda: defaultdict(list))
    observations: list[tuple[Row, UUID | None]] = field(default_factory=list)
    metrics: set[UUID] = field(default_factory=set)
    dirty: dict[tuple[UUID, str], set[str]] = field(default_factory=lambda: defaultdict(set))
    invalidations: set[tuple[str, str, str]] = field(default_factory=set)
    source_ids: dict[SourceKey, UUID] = field(default_factory=dict)

    @property
    def changed(self) -> bool:
        return bool(self.observations or any(self.rows.values()))

    def flag(self, entity_id: UUID, basis: str, *sections: str) -> None:
        for section in sections:
            self.dirty[entity_id, section].add(basis)


def _columns(table: sa.Table, keys: tuple[str, ...]) -> tuple[sa.Column, ...]:
    return tuple(table.c[key] for key in keys)


def _key(row: Mapping[str, Any], keys: tuple[str, ...]) -> tuple[Any, ...]:
    return tuple(row[key] for key in keys)


def _differs(prior: Mapping[str, Any] | None, values: Row) -> bool:
    return prior is None or any(prior[key] != value for key, value in values.items())


def _hash(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


async def _load(
    conn: AsyncConnection, table: sa.Table, keys: tuple[str, ...], values: set[tuple[Any, ...]]
) -> list[sa.RowMapping]:
    if not values:
        return []
    columns = _columns(table, keys)
    criterion = (
        columns[0].in_([value[0] for value in values])
        if len(keys) == 1
        else sa.tuple_(*columns).in_(values)
    )
    return list((await conn.execute(sa.select(table).where(criterion))).mappings())


async def _plan_entities(
    conn: AsyncConnection, batch: IngestBatch, changes: _Changes, at: datetime
) -> dict[str, UUID]:
    inputs = {item.canonical_key: item for item in batch.entities}
    keys = (
        set(inputs)
        | {o.entity_key for o in batch.observations}
        | {e.entity_key for event in batch.events for e in event.entities}
        | {key for m in batch.universe_memberships for key in (m.universe_key, m.member_key)}
        | {key for source in batch.source_revisions for key in source.entity_keys}
    )
    lookup = keys | {batch.coverage.subject_key} if batch.source_revisions else keys
    known = {
        row["canonical_key"]: row
        for row in await _load(conn, db.entities, ("canonical_key",), {(key,) for key in lookup})
    }
    if missing := keys - known.keys() - inputs.keys():
        raise ValueError(f"Unknown wiki entities: {', '.join(sorted(missing))}")

    ids = {key: row["id"] for key, row in known.items()}
    aliases: dict[tuple[str, str], UUID] = {}
    for key, item in inputs.items():
        prior = known.get(key)
        entity_id = ids.setdefault(key, uuid.uuid4())
        values = {
            "entity_kind": item.entity_kind,
            "exchange": item.exchange,
            "ticker": item.ticker,
            "isin": item.isin,
            "name": item.name,
            "currency": item.currency,
            "sector": item.sector,
            "financial_group": item.financial_group,
            "metadata": item.metadata,
        }
        if prior is not None and item.merge_existing:
            for field in ("isin", "sector", "financial_group"):
                if values[field] is None:
                    values[field] = prior[field]
            if item.name == item.ticker:
                values["name"] = prior["name"]
                values["entity_kind"] = prior["entity_kind"]
            values["metadata"] = {**prior["metadata"], **item.metadata}
        if _differs(prior, values):
            changes.rows[db.entities].append(
                dict(
                    values,
                    id=entity_id,
                    canonical_key=key,
                    updated_at=at,
                    created_at=prior["created_at"] if prior is not None else at,
                )
            )
            if item.entity_kind == "company":
                changes.flag(entity_id, _hash(values), "overview")
        for alias in item.aliases:
            if aliases.setdefault(alias, entity_id) != entity_id:
                raise ValueError(f"Wiki alias has multiple entities: {alias!r}")

    alias_keys = ("alias_kind", "alias_value")
    existing = {
        _key(row, alias_keys): row["entity_id"]
        for row in await _load(conn, db.entity_aliases, alias_keys, set(aliases))
    }
    changes.rows[db.entity_aliases] = [
        {"alias_kind": kind, "alias_value": value, "entity_id": entity_id}
        for (kind, value), entity_id in aliases.items()
        if existing.get((kind, value)) != entity_id
    ]
    return ids


async def _plan_sources(
    conn: AsyncConnection, batch: IngestBatch, changes: _Changes, at: datetime
) -> dict[SourceKey, Mapping[str, Any]]:
    inputs = {item.key: item for item in batch.source_revisions}
    keys = (
        set(inputs)
        | {o.source_key for o in batch.observations}
        | {s.source_key for event in batch.events for s in event.sources}
        | {m.source_key for m in batch.universe_memberships}
        | {s.supersedes for s in inputs.values() if s.supersedes is not None}
    )
    known: dict[SourceKey, Mapping[str, Any]] = {
        _key(row, _SOURCE_KEY): row
        for row in await _load(conn, db.source_revisions, _SOURCE_KEY, keys)
    }
    if missing := keys - known.keys() - inputs.keys():
        raise ValueError(f"Unknown wiki source revisions: {sorted(missing)!r}")

    changes.source_ids = {key: row["id"] for key, row in known.items()}
    changes.source_ids.update({key: uuid.uuid4() for key in inputs.keys() - known.keys()})
    source_identity = _SOURCE_KEY[:3]
    new_filings = {
        key[:3]
        for key, item in inputs.items()
        if key not in known and item.source_kind == "kap_disclosure"
    }
    latest = {}
    if new_filings:
        columns = _columns(db.source_revisions, source_identity)
        rows = await conn.execute(
            sa.select(*columns, db.source_revisions.c.id)
            .where(sa.tuple_(*columns).in_(new_filings))
            .distinct(*columns)
            .order_by(*columns, db.source_revisions.c.commit_seq.desc(), db.source_revisions.c.id)
        )
        latest = {_key(row, source_identity): row["id"] for row in rows.mappings()}

    for key, item in inputs.items():
        if key in known:
            continue
        if item.reuse_policy == "metadata_only" and item.retention_mode != "metadata_excerpt":
            raise ValueError("Metadata-only sources require metadata_excerpt retention")
        values = dict(
            zip(_SOURCE_KEY, key, strict=True),
            id=changes.source_ids[key],
            url=item.url,
            content_sha256=item.content_sha256,
            reuse_policy=item.reuse_policy,
            retention_mode=item.retention_mode,
            title=item.title,
            published_at=item.published_at,
            observed_at=item.observed_at or at,
            raw_payload=item.raw_payload if item.retention_mode == "full_structured" else None,
            excerpt=item.excerpt if item.retention_mode == "metadata_excerpt" else None,
            is_update=item.is_update,
            is_correction=item.is_correction,
            supersedes_revision_id=(
                changes.source_ids[item.supersedes] if item.supersedes else latest.get(key[:3])
            ),
        )
        if item.source_kind == "kap_disclosure":
            latest[key[:3]] = values["id"]
        changes.rows[db.source_revisions].append(values)
        known[key] = values
    return known


def _metric_observation(row: Mapping[str, Any], source: Mapping[str, Any]) -> bool:
    return row["reporting_basis"] in _METRIC_BASES or source["source_kind"] in _METRIC_SOURCES


async def _plan_observations(
    conn: AsyncConnection,
    batch: IngestBatch,
    changes: _Changes,
    ids: dict[str, UUID],
    sources: dict[SourceKey, Mapping[str, Any]],
    at: datetime,
) -> None:
    candidates = [
        (
            dict(
                entity_id=ids[item.entity_key],
                metric_key=item.metric_key,
                period_type=item.period_type,
                period_start=item.period_start,
                period_end=item.period_end,
                reporting_basis=item.reporting_basis,
                status=item.status,
                inapplicable_reason=item.inapplicable_reason,
                value_numeric=item.value_numeric,
                unit=item.unit,
                currency=item.currency,
                source_revision_id=sources[item.source_key]["id"],
                derived_from=item.derived_from,
                published_at=item.published_at or sources[item.source_key]["published_at"],
                observed_at=item.observed_at or at,
            ),
            sources[item.source_key],
        )
        for item in batch.observations
    ]
    keys = {_key(row, db.OBSERVATION_KEY) for row, _ in candidates}
    current_rows: dict[tuple[Any, ...], Mapping[str, Any]] = {}
    historical_signatures: dict[tuple[Any, ...], set[tuple[Any, ...]]] = defaultdict(set)
    for row in await _load(conn, db.observations, db.OBSERVATION_KEY, keys):
        key = _key(row, db.OBSERVATION_KEY)
        if row["superseded_by"] is None:
            current_rows[key] = row
        else:
            historical_signatures[key].add(_key(row, _OBSERVATION_VALUE))

    candidate_source_ids = {values["source_revision_id"] for values, _ in candidates}
    superseded_source_ids = {
        row["supersedes_revision_id"]
        for row in changes.rows[db.source_revisions]
        if row["supersedes_revision_id"] is not None
    }
    if candidate_source_ids:
        superseded_source_ids.update(
            (
                await conn.scalars(
                    sa.select(db.source_revisions.c.supersedes_revision_id).where(
                        db.source_revisions.c.supersedes_revision_id.in_(candidate_source_ids)
                    )
                )
            ).all()
        )

    for values, source in candidates:
        key = _key(values, db.OBSERVATION_KEY)
        signature = _key(values, _OBSERVATION_VALUE)
        current_row = current_rows.get(key)
        if current_row is not None:
            if _key(current_row, _OBSERVATION_VALUE) == signature:
                continue
            is_correction = bool(source.get("is_correction"))
            older_publication = (
                values["published_at"] is not None
                and current_row["published_at"] is not None
                and values["published_at"] < current_row["published_at"]
            )
            superseded_source = values["source_revision_id"] in superseded_source_ids
            replayed_signature = signature in historical_signatures[key]
            older_or_same_observation = values["observed_at"] <= current_row["observed_at"]
            if (
                (older_publication and not is_correction)
                or (superseded_source and not is_correction)
                or (
                    replayed_signature
                    and (
                        batch.actor_kind == "backfill"
                        or (not is_correction and older_or_same_observation)
                    )
                )
            ):
                continue
            historical_signatures[key].add(_key(current_row, _OBSERVATION_VALUE))
            old_id = current_row["id"]
        else:
            old_id = None

        new_id = uuid.uuid4()
        current_rows[key] = dict(values, id=new_id)
        changes.observations.append((dict(values, id=new_id), old_id))
        entity_id = values["entity_id"]
        family = batch.coverage.data_family
        if family == "daily_prices":
            changes.invalidations.add(("istfin", "daily_ratios", batch.coverage.subject_key))
        if _metric_observation(values, source) or family in _METRIC_FAMILIES:
            changes.metrics.add(entity_id)
        if values["period_type"] in ("quarter", "annual") and (
            family == "financial_statements"
            or source["source_kind"] == "statement"
            or values["reporting_basis"] in ("XI_29", "UFRS")
        ):
            changes.flag(entity_id, str(new_id), "latest_earnings")
            if old_id is not None or source["is_correction"]:
                changes.flag(entity_id, str(new_id), "risks_and_uncertainties")


async def _plan_memberships(
    conn: AsyncConnection,
    batch: IngestBatch,
    changes: _Changes,
    ids: dict[str, UUID],
    sources: dict[SourceKey, Mapping[str, Any]],
) -> None:
    key_fields = ("universe_entity_id", "member_entity_id", "effective_from")
    inputs = {
        (ids[m.universe_key], ids[m.member_key], m.effective_from): m
        for m in batch.universe_memberships
    }
    known = {
        _key(row, key_fields): row
        for row in await _load(conn, db.universe_memberships, key_fields, set(inputs))
    }
    # A roster refresh holds the universe lock. The same constituent set can recur.
    previous_sources = {
        row["id"]: row["commit_seq"]
        for row in await _load(
            conn,
            db.source_revisions,
            ("id",),
            {
                (row["source_revision_id"],)
                for key, row in known.items()
                if row["effective_to"] != inputs[key].effective_to
                and inputs[key].source_key[1] != "index_roster"
                and "commit_seq" in sources[inputs[key].source_key]
            },
        )
    }
    for key, item in inputs.items():
        prior = known.get(key)
        source = sources[item.source_key]
        if prior is not None and (
            prior["effective_to"] == item.effective_to
            or (
                "commit_seq" in source
                and item.source_key[1] != "index_roster"
                and source["commit_seq"] < previous_sources[prior["source_revision_id"]]
            )
        ):
            continue
        changes.rows[db.universe_memberships].append(
            dict(
                zip(key_fields, key, strict=True),
                effective_to=item.effective_to,
                source_revision_id=source["id"],
                id=prior["id"] if prior is not None else uuid.uuid4(),
            )
        )


def _event_id(item: EventInput) -> UUID:
    if item.primary_filing_key:
        identity = item.primary_filing_key
    elif item.event_id is not None:
        return item.event_id
    else:
        identity = _hash(
            [
                item.event_kind,
                item.event_at.astimezone(UTC).isoformat(),
                item.title,
                sorted({link.source_key[:3] for link in item.sources}),
                sorted({link.entity_key for link in item.entities}),
            ]
        )
    return uuid.uuid5(uuid.NAMESPACE_URL, f"qua/wiki/event/{identity}")


def _flag_disclosure(
    changes: _Changes,
    subjects: dict[str, UUID],
    basis: str,
    disclosure_types: set[str],
    correction: bool,
) -> None:
    for key, entity_id in subjects.items():
        if "FR" in disclosure_types or correction:
            changes.invalidations.update(
                (("borsapy", "financial_statements", key), ("istfin", "daily_ratios", key))
            )
            changes.flag(entity_id, basis, "latest_earnings", "risks_and_uncertainties")
        if "CA" in disclosure_types:
            changes.invalidations.add(("borsapy", "daily_prices", key))
        if disclosure_types.intersection(("ODA", "CA", "DG", "DUY")):
            changes.flag(entity_id, basis, "recent_developments")


async def _plan_events(
    conn: AsyncConnection,
    batch: IngestBatch,
    changes: _Changes,
    ids: dict[str, UUID],
    sources: dict[SourceKey, Mapping[str, Any]],
    at: datetime,
) -> None:
    filing_keys = {(e.primary_filing_key,) for e in batch.events if e.primary_filing_key}
    filings = {
        row["primary_filing_key"]: row["id"]
        for row in await _load(conn, db.events, ("primary_filing_key",), filing_keys)
    }
    candidates = [
        (filings.get(item.primary_filing_key) or _event_id(item), item) for item in batch.events
    ]
    redirects = {
        row["source_event_id"]: row["target_event_id"]
        for row in await _load(
            conn,
            db.event_redirects,
            ("source_event_id",),
            {(event_id,) for event_id, _ in candidates},
        )
    }
    candidates = [(redirects.get(event_id, event_id), item) for event_id, item in candidates]
    event_ids = {(event_id,) for event_id, _ in candidates}

    known_events = {
        row["id"]: dict(row) for row in await _load(conn, db.events, ("id",), event_ids)
    }
    entity_fields = ("event_id", "entity_id", "role")
    source_fields = ("event_id", "source_revision_id")
    known_entities = {
        _key(row, entity_fields): dict(row)
        for row in await _load(conn, db.event_entities, ("event_id",), event_ids)
    }
    entity_keys_by_id = {entity_id: key for key, entity_id in ids.items()}
    existing_entity_ids = {key[1] for key in known_entities} - entity_keys_by_id.keys()
    entity_keys_by_id.update(
        {
            row["id"]: row["canonical_key"]
            for row in await _load(
                conn, db.entities, ("id",), {(entity_id,) for entity_id in existing_entity_ids}
            )
        }
    )
    known_sources = {
        _key(row, source_fields): dict(row)
        for row in await _load(conn, db.event_sources, ("event_id",), event_ids)
    }
    event_rows: dict[UUID, Row] = {}
    entity_rows: dict[tuple[Any, ...], Row] = {}
    source_rows: dict[tuple[Any, ...], Row] = {}
    kap_types = {
        source.key: source.disclosure_type
        for source in batch.source_revisions
        if source.source_kind == "kap_disclosure" and source.disclosure_type
    }

    for event_id, item in candidates:
        redirected = _event_id(item) in redirects
        supporting_alias = redirected and known_events[event_id]["primary_filing_key"] is not None
        incoming_entities = [
            dict(
                event_id=event_id,
                entity_id=ids[link.entity_key],
                role=link.role,
                confidence=link.confidence,
            )
            for link in item.entities
        ]
        incoming_sources = [
            dict(
                event_id=event_id,
                source_revision_id=changes.source_ids[link.source_key],
                is_primary=link.is_primary and not supporting_alias,
                attribution=link.attribution,
            )
            for link in item.sources
        ]
        link_changed = False
        new_sources: set[UUID] = set()
        for incoming, fields, known, updated in (
            (incoming_entities, entity_fields, known_entities, entity_rows),
            (incoming_sources, source_fields, known_sources, source_rows),
        ):
            for values in incoming:
                key = _key(values, fields)
                prior = known.get(key)
                if _differs(prior, values):
                    known[key] = updated[key] = values
                    link_changed = True
                    if prior is None and fields == source_fields:
                        new_sources.add(values["source_revision_id"])

        prior = known_events.get(event_id)
        values = dict(
            event_kind=item.event_kind,
            primary_filing_key=item.primary_filing_key,
            title=item.title,
            summary=item.summary,
            event_at=item.event_at,
            confidence=item.confidence,
            grouping_tier=item.grouping_tier,
        )
        # Supporting news belongs to the event without replacing the filing's facts.
        supporting_news = item.primary_filing_key and item.event_kind == "news"
        owns_event = not redirected and (
            not supporting_news or (prior is not None and prior["event_kind"] == "news")
        )
        if prior is None or (
            owns_event and (not item.sources or new_sources) and _differs(prior, values)
        ):
            known_events[event_id] = event_rows[event_id] = dict(
                values,
                id=event_id,
                observed_at=item.observed_at or at,
                cluster_reviewed_seq=prior["cluster_reviewed_seq"] if prior is not None else None,
            )
        elif link_changed:
            event_rows[event_id] = {
                col.name: prior[col.name] for col in db.events.c if col.name != "commit_seq"
            }
        else:
            continue

        entity_ids = {entity_id for eid, entity_id, _ in known_entities if eid == event_id}
        subjects = {
            entity_keys_by_id[entity_id]: entity_id
            for entity_id in entity_ids
            if (event_id, entity_id, "subject") in known_entities
        }
        basis = _hash(
            {
                "event": str(event_id),
                "title": item.title,
                "summary": item.summary,
                "sources": sorted(str(link["source_revision_id"]) for link in incoming_sources),
            }
        )
        kap_keys = {
            link.source_key for link in item.sources if link.source_key[1] == "kap_disclosure"
        }
        if kap_keys or (item.primary_filing_key or "").startswith("kap:"):
            disclosure_types = {kap_types[key] for key in kap_keys & kap_types.keys()}
            if item.disclosure_type:
                disclosure_types.add(item.disclosure_type)
            correction = any(
                sources[key]["is_correction"] and changes.source_ids[key] in new_sources
                for key in kap_keys
            )
            _flag_disclosure(changes, subjects, basis, disclosure_types, correction)
        for entity_id in entity_ids:
            if item.event_kind == "news":
                changes.flag(entity_id, basis, "recent_developments")
            if item.major_corporate_event or item.event_kind == "corporate_action":
                changes.flag(entity_id, basis, "overview")
            if item.material_risk:
                changes.flag(entity_id, basis, "risks_and_uncertainties")

    changes.rows[db.events] = list(event_rows.values())
    changes.rows[db.event_entities] = list(entity_rows.values())
    changes.rows[db.event_sources] = list(source_rows.values())


async def _plan_batch(conn: AsyncConnection, batch: IngestBatch, at: datetime) -> _Changes:
    changes = _Changes()
    ids = await _plan_entities(conn, batch, changes, at)
    sources = await _plan_sources(conn, batch, changes, at)
    await _plan_observations(conn, batch, changes, ids, sources, at)
    await _plan_memberships(conn, batch, changes, ids, sources)
    await _plan_events(conn, batch, changes, ids, sources, at)
    new_ids = {row["id"] for row in changes.rows[db.source_revisions]}
    for source in batch.source_revisions:
        source_id = changes.source_ids[source.key]
        if source_id in new_ids and source.source_kind == "kap_disclosure":
            subjects = set(source.entity_keys)
            if not subjects and batch.coverage.subject_key in ids:
                subjects.add(batch.coverage.subject_key)
            _flag_disclosure(
                changes,
                {key: ids[key] for key in subjects},
                str(source_id),
                {source.disclosure_type} if source.disclosure_type else set(),
                source.is_correction,
            )
    return changes


async def _upsert(conn: AsyncConnection, table: sa.Table, rows: list[Row]) -> None:
    if rows:
        insert = pg.insert(table).values(rows)
        primary_key = list(table.primary_key.columns)
        await conn.execute(
            insert.on_conflict_do_update(
                index_elements=primary_key,
                set_={
                    key: insert.excluded[key]
                    for key in rows[0]
                    if key not in table.primary_key.columns
                },
            )
        )


async def _write_changes(conn: AsyncConnection, changes: _Changes, seq: int) -> None:
    for table in (
        db.entities,
        db.entity_aliases,
        db.source_revisions,
        db.universe_memberships,
        db.events,
        db.event_entities,
        db.event_sources,
    ):
        rows = changes.rows[table]
        if not rows:
            continue
        if "commit_seq" in table.c:
            rows = [dict(row, commit_seq=seq) for row in rows]
        if table is db.source_revisions:
            await conn.execute(sa.insert(table).values(rows))
        else:
            await _upsert(conn, table, rows)

    for row, old_id in changes.observations:
        # Insert the successor inactive so both the unique index and immediate FK hold.
        await conn.execute(
            sa.insert(db.observations).values(dict(row, commit_seq=seq, superseded_by=old_id))
        )
        if old_id is not None:
            obs = db.observations
            await conn.execute(
                sa.update(obs).where(obs.c.id == old_id).values(superseded_by=row["id"])
            )
            await conn.execute(
                sa.update(obs).where(obs.c.id == row["id"]).values(superseded_by=None)
            )


async def _update_coverage(
    conn: AsyncConnection,
    coverage: CoverageWindow,
    checked_at: datetime,
    *,
    status: str,
    error_code: str | None = None,
    error_message: str | None = None,
    seq: int | None = None,
    changed_at: datetime | None = None,
) -> None:
    table = db.source_coverage
    values = {
        key: getattr(coverage, key)
        for key in ("covered_from", "covered_through", "scope_params", "cursor_state")
        if getattr(coverage, key) is not None
    }
    insert = pg.insert(table).values(
        **values,
        provider=coverage.provider,
        data_family=coverage.data_family,
        subject_key=coverage.subject_key,
        last_checked_at=checked_at,
        last_commit_seq=seq,
        last_changed_at=changed_at,
        status=status,
        error_code=error_code,
        error_message=error_message,
    )
    latest = insert.excluded.last_checked_at >= table.c.last_checked_at
    updates = {
        key: sa.case((latest, insert.excluded[key]), else_=table.c[key])
        for key in (*values, "last_checked_at", "status", "error_code", "error_message")
    }
    if status == "ok":
        updates["invalidated_at"] = sa.case(
            (latest & (table.c.invalidated_at <= checked_at), None), else_=table.c.invalidated_at
        )
    if seq is not None:
        updates.update(last_commit_seq=seq, last_changed_at=changed_at)
    await conn.execute(
        insert.on_conflict_do_update(
            index_elements=list(table.primary_key.columns),
            set_=updates,
        )
    )


async def _invalidate_coverage(
    conn: AsyncConnection, targets: set[tuple[str, str, str]], at: datetime
) -> None:
    if not targets:
        return
    table = db.source_coverage
    insert = pg.insert(table).values(
        [
            dict(
                provider=provider,
                data_family=family,
                subject_key=key,
                last_checked_at=at,
                status="partial",
                invalidated_at=at,
            )
            for provider, family, key in sorted(targets)
        ]
    )
    await conn.execute(
        insert.on_conflict_do_update(
            index_elements=list(table.primary_key.columns),
            set_={"invalidated_at": sa.func.greatest(table.c.invalidated_at, at)},
        )
    )


async def _publish_key_metrics(
    conn: AsyncConnection, entity_id: UUID, seq: int, at: datetime
) -> None:
    obs, source, sections = db.observations, db.source_revisions, db.brief_sections
    metric_keys = (obs.c.metric_key, obs.c.period_type, obs.c.reporting_basis)
    rows = (
        await conn.execute(
            sa.select(
                obs,
                source.c.url,
                source.c.title,
                source.c.revision_key,
                source.c.published_at.label("source_published_at"),
            )
            .join(source, obs.c.source_revision_id == source.c.id)
            .where(
                obs.c.entity_id == entity_id,
                obs.c.superseded_by.is_(None),
            )
            .distinct(*metric_keys)
            .order_by(*metric_keys, obs.c.period_end.desc())
        )
    ).mappings()
    metrics = []
    citations: dict[str, Row] = {}
    obs_ids = []
    for row in rows:
        obs_ids.append(str(row["id"]))
        source_id = str(row["source_revision_id"])
        published_at = row["source_published_at"]
        citations.setdefault(
            source_id,
            {
                "source_revision_id": source_id,
                "url": row["url"],
                "title": row["title"],
                "revision_tag": row["revision_key"],
                "published_at": published_at.isoformat() if published_at is not None else None,
            },
        )
        value = row["value_numeric"]
        metrics.append(
            {
                "metric_key": row["metric_key"],
                "period_type": row["period_type"],
                "period_end": row["period_end"].isoformat(),
                "reporting_basis": row["reporting_basis"],
                "status": row["status"],
                "inapplicable_reason": row["inapplicable_reason"],
                "value_numeric": str(value) if value is not None else None,
                "unit": row["unit"],
                "currency": row["currency"],
                "source_revision_id": source_id,
            }
        )

    basis = _hash(obs_ids)
    prior = (
        await conn.execute(
            sa.select(sections.c.version, sections.c.basis_hash, sections.c.status)
            .where(sections.c.entity_id == entity_id, sections.c.section_key == "key_metrics")
            .order_by(sections.c.version.desc())
            .limit(1)
        )
    ).first()
    if prior and prior.status == "current" and prior.basis_hash == basis:
        return
    if prior:
        await conn.execute(
            sa.update(sections)
            .where(
                sections.c.entity_id == entity_id,
                sections.c.section_key == "key_metrics",
                sections.c.status == "current",
            )
            .values(status="superseded")
        )
    lines = [
        "| Metric | Period end | Basis | Value | Unit |",
        "| --- | --- | --- | --- | --- |",
    ]
    for row in metrics:
        fields = (
            row["metric_key"],
            row["period_end"],
            row["reporting_basis"],
            row["value_numeric"] if row["value_numeric"] is not None else row["status"],
            row["unit"],
        )
        cells = [" ".join(cell.split()).replace("|", r"\|") for cell in fields]
        lines.append("| " + " | ".join(cells) + " |")

    section_id = uuid.uuid4()
    await conn.execute(
        sa.insert(sections).values(
            id=section_id,
            entity_id=entity_id,
            section_key="key_metrics",
            version=prior.version + 1 if prior else 1,
            status="current",
            body_markdown="\n".join(lines),
            structured_data={"metrics": metrics},
            citations=list(citations.values()),
            input_versions={"observation_ids": obs_ids},
            basis_hash=basis,
            model="deterministic",
            generated_at=at,
            commit_seq=seq,
        )
    )
    await _upsert(
        conn,
        db.brief_section_state,
        [
            dict(
                entity_id=entity_id,
                section_key="key_metrics",
                current_section_id=section_id,
                pending_basis_hash=None,
                pending_since=None,
                last_error=None,
            )
        ],
    )


async def _mark_dirty(
    conn: AsyncConnection, dirty: dict[tuple[UUID, str], set[str]], at: datetime
) -> None:
    if not dirty:
        return
    state = db.brief_section_state
    sections = db.brief_sections
    rows = await conn.execute(
        sa.select(
            state.c.entity_id,
            state.c.section_key,
            state.c.pending_basis_hash,
            sections.c.basis_hash,
        )
        .outerjoin(sections, sections.c.id == state.c.current_section_id)
        .where(sa.tuple_(state.c.entity_id, state.c.section_key).in_(list(dirty)))
    )
    previous = {
        (row.entity_id, row.section_key): row.pending_basis_hash or row.basis_hash for row in rows
    }
    insert = pg.insert(state).values(
        [
            dict(
                entity_id=key[0],
                section_key=key[1],
                pending_since=at,
                pending_basis_hash=_hash([previous.get(key), sorted(inputs)]),
            )
            for key, inputs in dirty.items()
        ]
    )
    await conn.execute(
        insert.on_conflict_do_update(
            index_elements=list(state.primary_key.columns),
            set_={
                "pending_basis_hash": insert.excluded.pending_basis_hash,
                "pending_since": sa.func.coalesce(state.c.pending_since, at),
                "last_error": None,
                "last_error_code": None,
                "retry_at": None,
            },
        )
    )


class IngestionService:
    """Persist normalized inputs and their coverage in the caller's transaction."""

    async def ingest_batch(
        self, conn: AsyncConnection, batch: IngestBatch, *, update_coverage: bool = True
    ) -> IngestResult:
        checked_at = batch.checked_at or utc_now()
        changes = await _plan_batch(conn, batch, checked_at)
        seq = changed_at = None
        if changes.changed:
            # Recheck candidates under the ledger lock after concurrent ingestions commit.
            await _lock_commit_counter(conn)
            changes = await _plan_batch(conn, batch, checked_at)
            if changes.changed:
                changed_at = utc_now()
                seq = await allocate_commit_seq(
                    conn,
                    actor_kind=batch.actor_kind,
                    provider=batch.coverage.provider,
                    summary=batch.summary,
                    committed_at=changed_at,
                )
                await _write_changes(conn, changes, seq)
                await _invalidate_coverage(conn, changes.invalidations, checked_at)
                for entity_id in sorted(changes.metrics):
                    await _publish_key_metrics(conn, entity_id, seq, changed_at)
                await _mark_dirty(conn, changes.dirty, changed_at)

        if update_coverage:
            await _update_coverage(
                conn,
                batch.coverage,
                checked_at,
                status="partial" if batch.coverage.error_code else "ok",
                error_code=batch.coverage.error_code,
                error_message=batch.coverage.error_message,
                seq=seq,
                changed_at=changed_at,
            )
        return IngestResult(seq, changes.source_ids)

    async def record_coverage_failure(
        self,
        conn: AsyncConnection,
        *,
        provider: str,
        data_family: str,
        subject_key: str,
        error_code: str,
        error_message: str,
        partial: bool = False,
        cursor_state: dict[str, Any] | None = None,
        covered_from: datetime | None = None,
        covered_through: datetime | None = None,
        checked_at: datetime | None = None,
    ) -> None:
        """Record the failed check and any verified coverage, preserving change history."""
        await _update_coverage(
            conn,
            CoverageWindow(
                provider=provider,
                data_family=data_family,
                subject_key=subject_key,
                cursor_state=cursor_state,
                covered_from=covered_from,
                covered_through=covered_through,
            ),
            checked_at or utc_now(),
            status="partial" if partial else "error",
            error_code=error_code,
            error_message=error_message,
        )
