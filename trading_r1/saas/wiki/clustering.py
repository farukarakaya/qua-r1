# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Stage 3 Tier 2 LLM event clustering and entity linking."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

import sqlalchemy as sa
from pydantic import BaseModel, ConfigDict, Field, FiniteFloat
from sqlalchemy.dialects import postgresql as pg
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from trading_r1.providers import get_profile, provider_for
from trading_r1.providers.usage import (
    TokenBudget,
    TokenBudgetExceeded,
    _estimate_input_tokens,
    bounded,
    captured,
    reserve_request,
)
from trading_r1.saas.db import utc_now
from trading_r1.saas.wiki import models as db
from trading_r1.saas.wiki.budget import reserve_platform_tokens, settle_platform_tokens
from trading_r1.saas.wiki.commits import _lock_commit_counter, allocate_commit_seq
from trading_r1.saas.wiki.ingestion import _mark_dirty
from trading_r1.saas.wiki.query import json_row
from trading_r1.state import credentials

type Row = dict[str, Any]
type ClusterDecision = tuple[dict[str, Any], int]
type Classifier = Callable[[Row], Awaitable[ClusterDecision]]

_LOG = logging.getLogger(__name__)
_MIN_CONFIDENCE = 0.80
_CANDIDATE_LIMIT = 25
_ANCHOR_LIMIT = 30
_ENTITY_PROMPT_LIMIT = 200
_SUMMARY_CHAR_LIMIT = 2000
_OUTPUT_STEPS = (1200, 4800)


def _fold_tr(text: str) -> str:
    return " ".join(text.replace("İ", "i").replace("I", "ı").lower().split())


class ClusterMatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_event_id: UUID
    merge_event_ids: list[UUID]
    confidence: FiniteFloat = Field(ge=0, le=1)


class EntityLink(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event_id: UUID
    entity_key: str
    role: Literal["subject", "sector", "macro", "mentioned"]
    confidence: FiniteFloat = Field(ge=0, le=1)


class ClusterResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    clusters: list[ClusterMatch]
    entity_links: list[EntityLink]


@dataclass(frozen=True)
class ClusterResult:
    status: Literal["clustered", "noop", "budget_exhausted", "failed"]
    commit_seq: int | None = None
    merged_count: int = 0
    linked_count: int = 0
    affected_entities: tuple[str, ...] = ()


def _messages(payload: Row) -> list[Row]:
    return [
        {
            "role": "system",
            "content": (
                "Group unclustered financial news events that describe the same underlying "
                "development and link companies, sectors, or macro entities. "
                "Return strict JSON without code fences containing two arrays: "
                "clusters ([{target_event_id, merge_event_ids, confidence}]) and "
                "entity_links ([{event_id, entity_key, role, confidence}]) using only supplied IDs "
                "and entity_keys. Roles: subject, sector, macro, mentioned. "
                "Only propose high-confidence matches (>= 0.80)."
            ),
        },
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False, sort_keys=True)},
    ]


class EventClusterer:
    """Cluster ungrouped news events and extract entity/sector/macro links on a platform budget."""

    def __init__(
        self,
        db_engine: AsyncEngine,
        *,
        wiki_model_profile: str = "gpt",
        platform_daily_token_budget: int,
        provider_credentials: Mapping[str, str] | None = None,
        classifier: Classifier | None = None,
    ) -> None:
        self.db = db_engine
        self.profile = wiki_model_profile
        self.budget = platform_daily_token_budget
        self.provider_credentials = provider_credentials
        self.classifier = classifier

    @asynccontextmanager
    async def _reserve(self, reservation: int) -> AsyncIterator[TokenBudget]:
        day = utc_now().date()
        if not await reserve_platform_tokens(self.db, day, reservation, self.budget):
            raise TokenBudgetExceeded("The platform wiki token budget is exhausted.")
        with bounded(reservation) as meter:
            try:
                yield meter
            finally:
                await asyncio.shield(
                    settle_platform_tokens(self.db, day, reservation, meter.charged)
                )

    async def _classify(self, payload: Row) -> ClusterDecision:
        credential_scope = (
            credentials.scoped(self.provider_credentials)
            if self.provider_credentials is not None
            else nullcontext()
        )
        messages = _messages(payload)
        # A byte bound protects the daily budget before the provider reports usage.
        input_tokens = len(json.dumps(messages, ensure_ascii=False).encode()) + 128
        with credential_scope:
            profile = get_profile(self.profile, env=self.provider_credentials)
            if profile.provider == "openai-responses" and profile.reasoning_effort is None:
                profile = profile.model_copy(update={"reasoning_effort": "low"})
            for output_tokens in _OUTPUT_STEPS:
                output_cap = profile.capped(output_tokens)
                async with self._reserve(input_tokens + output_cap):
                    with (
                        captured() as usage,
                        reserve_request(messages, None, output_cap) as allowed,
                    ):
                        turn = await provider_for(profile).generate(messages, max_tokens=allowed)
                if turn.finish_reason != "length":
                    break
                # The retry sends the same prompt. Reserve for its observed input size.
                if usage and (reported_input := usage[-1]["prompt_tokens"]):
                    input_tokens = max(_estimate_input_tokens(messages, None), reported_input)
        if turn.finish_reason != "stop":
            raise ValueError("The clustering model did not complete its response.")
        content = turn.content.strip()
        if content.startswith("```") and content.endswith("```"):
            content = content.partition("\n")[2][:-3]
        return ClusterResponse.model_validate_json(content).model_dump(mode="json"), 0

    async def _load_batch(self) -> tuple[dict[str, Any], list[Row], list[Row], list[Row]]:
        cov = db.source_coverage
        events = db.events
        async with self.db.connect() as conn:
            watermark_row = (
                (
                    await conn.execute(
                        sa.select(cov).where(
                            cov.c.provider == "platform",
                            cov.c.data_family == "news_clustering",
                            cov.c.subject_key == "global:news",
                        )
                    )
                )
                .mappings()
                .one_or_none()
            )
            cursor = dict(watermark_row.get("cursor_state") or {}) if watermark_row else {}
            last_seq = int(cursor.get("last_clustered_commit_seq") or 0)
            last_id = UUID(cursor.get("last_clustered_event_id") or str(UUID(int=0)))

            candidates = [
                json_row(row)
                for row in (
                    await conn.execute(
                        sa.select(events)
                        .where(
                            events.c.event_kind == "news",
                            events.c.primary_filing_key.is_(None),
                            events.c.grouping_tier == "deterministic",
                            events.c.commit_seq
                            > sa.func.coalesce(events.c.cluster_reviewed_seq, 0),
                            sa.tuple_(events.c.commit_seq, events.c.id) > (last_seq, last_id),
                        )
                        .order_by(events.c.commit_seq.asc(), events.c.id.asc())
                        .limit(_CANDIDATE_LIMIT)
                    )
                ).mappings()
            ]
            if not candidates:
                return cursor, [], [], []

            candidate_ids = {UUID(row["id"]) for row in candidates}
            min_event_at = await conn.scalar(
                sa.select(sa.func.min(events.c.event_at)).where(events.c.id.in_(candidate_ids))
            )
            window_start = min_event_at - timedelta(hours=24)
            anchors = [
                json_row(row)
                for row in (
                    await conn.execute(
                        sa.select(events)
                        .where(events.c.event_at >= window_start, ~events.c.id.in_(candidate_ids))
                        .order_by(events.c.event_at.desc(), events.c.id.asc())
                        .limit(_ANCHOR_LIMIT)
                    )
                ).mappings()
            ]
            anchor_ids = {UUID(row["id"]) for row in anchors}
            linked_entity_ids = set(
                (
                    await conn.execute(
                        sa.select(db.event_entities.c.entity_id).where(
                            db.event_entities.c.event_id.in_(candidate_ids | anchor_ids)
                        )
                    )
                ).scalars()
            )
            corpus = _fold_tr(
                " ".join(
                    f"{row.get('title') or ''} {row.get('summary') or ''}"
                    for row in (*candidates, *anchors)
                )
            )
            all_entities = [
                dict(row)
                for row in (
                    await conn.execute(
                        sa.select(
                            db.entities.c.id,
                            db.entities.c.canonical_key,
                            db.entities.c.entity_kind,
                            db.entities.c.name,
                            db.entities.c.ticker,
                            db.entities.c.sector,
                        ).order_by(db.entities.c.canonical_key)
                    )
                ).mappings()
            ]
            linked_rows: list[Row] = []
            mentioned_rows: list[Row] = []
            for row in all_entities:
                if row["id"] in linked_entity_ids:
                    linked_rows.append(row)
                else:
                    ticker = _fold_tr(str(row.get("ticker") or ""))
                    name = _fold_tr(str(row.get("name") or ""))
                    if (ticker and ticker in corpus) or (len(name) >= 5 and name in corpus):
                        mentioned_rows.append(row)
            entity_rows = (linked_rows + mentioned_rows)[:_ENTITY_PROMPT_LIMIT]

        return cursor, candidates, anchors, entity_rows

    @staticmethod
    def _payload(candidates: list[Row], anchors: list[Row], entity_rows: list[Row]) -> Row:
        payload = {
            "candidates": [
                {
                    "event_id": row["id"],
                    "title": row["title"],
                    "summary": row["summary"][:_SUMMARY_CHAR_LIMIT],
                    "event_at": row["event_at"],
                }
                for row in candidates
            ],
            "anchors": [
                {
                    "event_id": row["id"],
                    "event_kind": row["event_kind"],
                    "primary_filing_key": row["primary_filing_key"],
                    "title": row["title"],
                    "summary": row["summary"][:_SUMMARY_CHAR_LIMIT],
                    "event_at": row["event_at"],
                }
                for row in anchors
            ],
            "entities": [
                {
                    "entity_key": row["canonical_key"],
                    "entity_kind": row["entity_kind"],
                    "name": row["name"],
                    "ticker": row["ticker"],
                    "sector": row["sector"],
                }
                for row in entity_rows
            ],
        }

        return payload

    async def cluster_recent(self) -> ClusterResult:
        """Analyze one batch, then atomically publish its links and processing cursor."""
        cursor, candidates, anchors, entity_rows = await self._load_batch()
        if not candidates:
            return ClusterResult("noop")
        payload = self._payload(candidates, anchors, entity_rows)
        now = utc_now()
        try:
            if self.classifier is None:
                raw_decision, _ = await self._classify(payload)
            else:
                input_tokens = _estimate_input_tokens(_messages(payload), None)
                reservation = input_tokens * len(_OUTPUT_STEPS) + sum(_OUTPUT_STEPS)
                async with self._reserve(reservation) as meter:
                    raw_decision, used = await self.classifier(payload)
                    meter.charged = max(used, meter.charged)
            decision = ClusterResponse.model_validate(raw_decision)
        except TokenBudgetExceeded:
            return ClusterResult("budget_exhausted")
        except Exception as exc:
            _LOG.warning("Wiki news clustering failed (%s)", type(exc).__name__)
            async with self.db.begin() as conn:
                await _upsert_cluster_coverage(
                    conn,
                    checked_at=now,
                    cursor_state=cursor,
                    status="error",
                    error_code="wiki_cluster_failed",
                    error_message="The wiki clustering model could not group events.",
                )
            return ClusterResult("failed")

        return await self._publish(decision, candidates, anchors, entity_rows, cursor, now)

    @staticmethod
    def _select_decision(
        decision: ClusterResponse,
        candidates: list[Row],
        all_loaded: dict[UUID, Row],
        entities_by_key: dict[str, Row],
    ) -> tuple[dict[UUID, UUID], dict[UUID, Decimal], dict[tuple[UUID, UUID, str], Decimal]]:
        candidate_ids = {UUID(row["id"]) for row in candidates}
        merged_to: dict[UUID, UUID] = {}
        accepted_targets: dict[UUID, Decimal] = {}
        for item in decision.clusters:
            target_id = item.target_event_id
            if (
                item.confidence < _MIN_CONFIDENCE
                or target_id not in all_loaded
                or target_id in merged_to
            ):
                continue
            confidence = Decimal(str(item.confidence)).quantize(Decimal("0.01"))
            for source_id in item.merge_event_ids:
                if (
                    source_id == target_id
                    or source_id not in candidate_ids
                    or source_id in merged_to
                    or source_id in accepted_targets
                ):
                    continue
                merged_to[source_id] = target_id
                accepted_targets[target_id] = max(
                    accepted_targets.get(target_id, Decimal(0)), confidence
                )
        accepted_links: dict[tuple[UUID, UUID, str], Decimal] = {}
        for item in decision.entity_links:
            if (
                item.confidence < _MIN_CONFIDENCE
                or item.event_id not in all_loaded
                or item.entity_key not in entities_by_key
            ):
                continue
            key = (
                merged_to.get(item.event_id, item.event_id),
                entities_by_key[item.entity_key]["id"],
                item.role,
            )
            confidence = Decimal(str(item.confidence)).quantize(Decimal("0.01"))
            accepted_links[key] = max(accepted_links.get(key, Decimal(0)), confidence)
        return merged_to, accepted_targets, accepted_links

    async def _publish(
        self,
        decision: ClusterResponse,
        candidates: list[Row],
        anchors: list[Row],
        entity_rows: list[Row],
        cursor: Row,
        now: datetime,
    ) -> ClusterResult:
        events = db.events
        all_loaded = {UUID(row["id"]): row for row in (*anchors, *candidates)}
        entities_by_key = {row["canonical_key"]: row for row in entity_rows}
        merged_to, accepted_targets, accepted_links = self._select_decision(
            decision, candidates, all_loaded, entities_by_key
        )
        seq: int | None = None
        dirty: dict[tuple[UUID, str], set[str]] = {}
        affected_keys: set[str] = set()
        company_by_id = {
            row["id"]: row["canonical_key"]
            for row in entity_rows
            if row["entity_kind"] == "company"
        }

        async with self.db.begin() as conn:
            await _lock_commit_counter(conn)
            coverage = db.source_coverage
            current_cursor = await conn.scalar(
                sa.select(coverage.c.cursor_state).where(
                    coverage.c.provider == "platform",
                    coverage.c.data_family == "news_clustering",
                    coverage.c.subject_key == "global:news",
                )
            )
            if (current_cursor or {}) != cursor:
                return ClusterResult("failed")
            touched = (
                {UUID(row["id"]) for row in candidates}
                | set(accepted_targets)
                | {key[0] for key in accepted_links}
            )
            if touched:
                versions = dict(
                    (
                        await conn.execute(
                            sa.select(events.c.id, events.c.commit_seq).where(
                                events.c.id.in_(touched)
                            )
                        )
                    ).all()
                )
                if any(versions.get(eid) != all_loaded[eid]["commit_seq"] for eid in touched):
                    return ClusterResult("failed")
            existing_links = (
                await conn.execute(
                    sa.select(db.event_entities).where(
                        db.event_entities.c.event_id.in_({key[0] for key in accepted_links})
                    )
                )
            ).mappings()
            for link in existing_links:
                key = (link["event_id"], link["entity_id"], link["role"])
                if key in accepted_links and link["confidence"] >= accepted_links[key]:
                    del accepted_links[key]
            if merged_to or accepted_links:
                seq = await allocate_commit_seq(
                    conn,
                    actor_kind="crawler",
                    provider="platform",
                    summary="Cluster news events",
                    committed_at=now,
                )
                for source_id, target_id in merged_to.items():
                    source_rows = (
                        await conn.execute(
                            sa.select(db.event_sources).where(
                                db.event_sources.c.event_id == source_id
                            )
                        )
                    ).mappings()
                    target_is_news = (
                        all_loaded[target_id]["event_kind"] == "news"
                        and all_loaded[target_id]["primary_filing_key"] is None
                    )
                    for row in source_rows:
                        await conn.execute(
                            pg.insert(db.event_sources)
                            .values(
                                event_id=target_id,
                                source_revision_id=row["source_revision_id"],
                                is_primary=bool(row["is_primary"]) if target_is_news else False,
                                attribution=row["attribution"],
                            )
                            .on_conflict_do_nothing(
                                index_elements=[
                                    db.event_sources.c.event_id,
                                    db.event_sources.c.source_revision_id,
                                ]
                            )
                        )
                    entity_link_rows = (
                        await conn.execute(
                            sa.select(db.event_entities).where(
                                db.event_entities.c.event_id == source_id
                            )
                        )
                    ).mappings()
                    for row in entity_link_rows:
                        await conn.execute(
                            pg.insert(db.event_entities)
                            .values(
                                event_id=target_id,
                                entity_id=row["entity_id"],
                                role=row["role"],
                                confidence=row["confidence"],
                            )
                            .on_conflict_do_nothing(
                                index_elements=[
                                    db.event_entities.c.event_id,
                                    db.event_entities.c.entity_id,
                                    db.event_entities.c.role,
                                ]
                            )
                        )
                    redirects = db.event_redirects
                    await conn.execute(
                        sa.update(redirects)
                        .where(redirects.c.target_event_id == source_id)
                        .values(target_event_id=target_id)
                    )
                    await conn.execute(
                        sa.insert(redirects).values(
                            source_event_id=source_id, target_event_id=target_id
                        )
                    )
                    await conn.execute(sa.delete(events).where(events.c.id == source_id))

                for target_id, conf_dec in accepted_targets.items():
                    target = all_loaded[target_id]
                    if target["event_kind"] == "news" and target["primary_filing_key"] is None:
                        await conn.execute(
                            sa.update(events)
                            .where(events.c.id == target_id)
                            .values(
                                grouping_tier="llm_clustered",
                                confidence=conf_dec,
                                commit_seq=seq,
                            )
                        )

                if accepted_links:
                    insert_links = pg.insert(db.event_entities).values(
                        [
                            {
                                "event_id": eid,
                                "entity_id": ent_id,
                                "role": role,
                                "confidence": conf_dec,
                            }
                            for (eid, ent_id, role), conf_dec in accepted_links.items()
                        ]
                    )
                    await conn.execute(
                        insert_links.on_conflict_do_update(
                            index_elements=[
                                db.event_entities.c.event_id,
                                db.event_entities.c.entity_id,
                                db.event_entities.c.role,
                            ],
                            set_={
                                "confidence": sa.func.greatest(
                                    db.event_entities.c.confidence,
                                    insert_links.excluded.confidence,
                                )
                            },
                        )
                    )

                touched_events = set(accepted_targets) | {k[0] for k in accepted_links}
                if touched_events:
                    await conn.execute(
                        sa.update(events)
                        .where(events.c.id.in_(touched_events))
                        .values(
                            commit_seq=seq,
                            cluster_reviewed_seq=sa.case(
                                (events.c.cluster_reviewed_seq.is_not(None), seq),
                                else_=events.c.cluster_reviewed_seq,
                            ),
                        )
                    )
                    touched_entities = await conn.execute(
                        sa.select(db.event_entities.c.entity_id).where(
                            db.event_entities.c.event_id.in_(touched_events)
                        )
                    )
                    for row in touched_entities:
                        if row.entity_id in company_by_id:
                            affected_keys.add(company_by_id[row.entity_id])
                            dirty.setdefault((row.entity_id, "recent_developments"), set()).add(
                                f"cluster:{seq}"
                            )
                    if dirty:
                        await _mark_dirty(conn, dirty, now)

            reviewed = {UUID(row["id"]) for row in candidates} - merged_to.keys()
            await conn.execute(
                sa.update(events)
                .where(events.c.id.in_(reviewed))
                .values(cluster_reviewed_seq=events.c.commit_seq)
            )
            await _upsert_cluster_coverage(
                conn,
                checked_at=now,
                cursor_state={
                    "last_clustered_commit_seq": candidates[-1]["commit_seq"],
                    "last_clustered_event_id": candidates[-1]["id"],
                },
                status="ok",
                seq=seq,
                changed_at=now if seq is not None else None,
                caught_up=len(candidates) < _CANDIDATE_LIMIT,
            )

        return ClusterResult(
            "clustered" if (merged_to or accepted_links) else "noop",
            commit_seq=seq,
            merged_count=len(merged_to),
            linked_count=len(accepted_links),
            affected_entities=tuple(sorted(affected_keys)),
        )


async def _upsert_cluster_coverage(
    conn: AsyncConnection,
    *,
    checked_at: Any,
    cursor_state: dict[str, Any],
    status: str,
    error_code: str | None = None,
    error_message: str | None = None,
    seq: int | None = None,
    changed_at: Any = None,
    caught_up: bool = False,
) -> None:
    table = db.source_coverage
    covered_through = checked_at if status == "ok" and caught_up else None
    insert = pg.insert(table).values(
        provider="platform",
        data_family="news_clustering",
        subject_key="global:news",
        covered_through=covered_through,
        last_checked_at=checked_at,
        last_changed_at=changed_at,
        last_commit_seq=seq,
        status=status,
        error_code=error_code,
        error_message=error_message,
        cursor_state=cursor_state,
    )
    updates: dict[str, Any] = {
        "last_checked_at": insert.excluded.last_checked_at,
        "status": insert.excluded.status,
        "error_code": insert.excluded.error_code,
        "error_message": insert.excluded.error_message,
        "cursor_state": insert.excluded.cursor_state,
    }
    if covered_through is not None:
        updates["covered_through"] = insert.excluded.covered_through
    if seq is not None:
        updates["last_commit_seq"] = seq
        updates["last_changed_at"] = changed_at
    await conn.execute(
        insert.on_conflict_do_update(
            index_elements=list(table.primary_key.columns),
            set_=updates,
        )
    )
