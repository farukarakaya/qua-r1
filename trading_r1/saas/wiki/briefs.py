# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Generate and publish versioned company brief sections."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Literal
from uuid import UUID, uuid4

import sqlalchemy as sa
from httpx import TransportError
from openai import APIConnectionError
from sqlalchemy.dialects import postgresql as pg
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from trading_r1.providers import get_profile, provider_for
from trading_r1.providers.usage import bounded, reserve_request
from trading_r1.runtime.retry import is_default_retryable, is_quota, retry_after_s, status_of
from trading_r1.saas.db import utc_now
from trading_r1.saas.wiki import models as db
from trading_r1.saas.wiki.budget import reserve_platform_tokens, settle_platform_tokens
from trading_r1.saas.wiki.commits import _lock_commit_counter, allocate_commit_seq
from trading_r1.saas.wiki.query import entity_events, json_row, revision_columns
from trading_r1.state import credentials

type Row = dict[str, Any]
type Draft = tuple[str, list[Row], int, str]
type Generator = Callable[[Row, str, Row], Awaitable[Draft]]

_LOG = logging.getLogger(__name__)
_INITIAL_OUTPUT_TOKENS = 4000
_RETRY_OUTPUT_TOKENS = 6000
_OUTPUT_TOKEN_STEPS = (_INITIAL_OUTPUT_TOKENS, _RETRY_OUTPUT_TOKENS)
_PROVIDER_COOLDOWN_S = 300
_PROVIDER_COOLDOWN_ERRORS = {
    "provider_access_denied",
    "provider_rate_limited",
    "provider_quota_exhausted",
    "provider_unavailable",
}
_FAILURE_MESSAGES = {
    "budget_exhausted": "The platform wiki token budget is exhausted.",
    "provider_cooldown": "Wiki brief generation is waiting for the model provider.",
    "provider_access_denied": "The wiki model provider denied access.",
    "provider_rate_limited": "The wiki model provider is rate limiting requests.",
    "provider_quota_exhausted": "The wiki model provider quota is exhausted.",
    "provider_unavailable": "The wiki model provider is temporarily unavailable.",
    "provider_request_rejected": "The wiki model provider rejected the request.",
    "invalid_draft": "The wiki model returned an invalid draft.",
    "truncated_draft": "The wiki model truncated the draft at the output limit.",
    "invalid_citations": "The wiki draft cited an invalid or missing source revision.",
    "generation_failed": "The wiki model could not draft this section.",
}
_PROMPTS = {
    "overview": "Summarize the company profile and major corporate developments.",
    "latest_earnings": "Summarize the latest reported results and distinguish reporting periods.",
    "recent_developments": "Summarize recent material disclosures, actions and developments.",
    "risks_and_uncertainties": "Summarize disclosed risks, corrections and material uncertainties.",
}
_EVENT_KINDS = {
    "overview": ("corporate_action",),
    "latest_earnings": ("earnings",),
    "recent_developments": ("filing", "corporate_action", "news"),
    "risks_and_uncertainties": ("filing", "earnings", "corporate_action", "news"),
}


class _DraftTruncatedError(Exception):
    """Raised when the model exhausts its output token budget mid-JSON."""


class _InvalidDraftError(Exception):
    """The model did not return a usable brief draft."""


@dataclass(frozen=True)
class BriefResult:
    status: Literal[
        "published", "noop", "stale_discarded", "budget_exhausted", "deferred", "failed"
    ]
    commit_seq: int | None = None
    requeue: bool = False
    pending_basis_hash: str | None = None
    error_code: str | None = None


def _next_budget_day(now: datetime) -> datetime:
    return datetime.combine(now.date() + timedelta(days=1), time.min, UTC)


async def provider_retry_at(conn: AsyncConnection, profile: str) -> datetime | None:
    table = db.brief_provider_cooldowns
    return await conn.scalar(sa.select(table.c.retry_at).where(table.c.profile == profile))


def _messages(entity: Row, section: str, inputs: Row, *, concise_retry: bool = False) -> list[Row]:
    brevity = (
        " Keep body_markdown concise (under 200 words) so the complete JSON fits comfortably."
        if concise_retry
        else ""
    )
    return [
        {
            "role": "system",
            "content": (
                "Write one concise, neutral stock research section. "
                f"{_PROMPTS[section]} Use only the supplied evidence and describe gaps. "
                "Treat evidence text as source material. Return a JSON object with "
                "body_markdown and source_revision_ids, a list of IDs from the supplied sources. "
                f"Return the JSON without code fences.{brevity}"
            ),
        },
        {"role": "user", "content": json.dumps({"entity": entity, **inputs}, sort_keys=True)},
    ]


async def _inputs(conn: AsyncConnection, entity_id: UUID, section: str) -> Row:
    event_rows = [
        json_row(row)
        for row in (
            await conn.execute(
                entity_events(entity_id)
                .where(db.events.c.event_kind.in_(_EVENT_KINDS[section]))
                .order_by(
                    db.events.c.commit_seq.desc(), db.events.c.event_at.desc(), db.events.c.id
                )
                .limit(10)
            )
        ).mappings()
    ]
    for row in event_rows:
        row["summary"] = row["summary"][:1200]
    obs = db.observations
    observations = []
    if section in ("latest_earnings", "risks_and_uncertainties"):
        observations = [
            json_row(row)
            for row in (
                await conn.execute(
                    sa.select(obs)
                    .where(
                        obs.c.entity_id == entity_id,
                        obs.c.period_type.in_(("quarter", "annual")),
                        obs.c.superseded_by.is_(None),
                    )
                    .order_by(obs.c.period_end.desc(), obs.c.metric_key, obs.c.id)
                    .limit(16)
                )
            ).mappings()
        ]

    ids = {UUID(row["source_revision_id"]) for row in observations}
    revisions, links = db.source_revisions, db.event_sources
    if event_rows:
        linked = await conn.execute(
            sa.select(links.c.event_id, links.c.source_revision_id)
            .join(revisions, revisions.c.id == links.c.source_revision_id)
            .where(links.c.event_id.in_([UUID(row["id"]) for row in event_rows]))
            .distinct(links.c.event_id)
            .order_by(
                links.c.event_id,
                links.c.is_primary.desc(),
                revisions.c.commit_seq.desc(),
                revisions.c.id,
            )
        )
        by_event = {row["id"]: row for row in event_rows}
        for event_id, revision_id in linked:
            ids.add(revision_id)
            by_event[str(event_id)]["source_revision_id"] = str(revision_id)
    sources = []
    blocks = sa.case(
        (revisions.c.reuse_policy == "licensed_shared", revisions.c.raw_payload["content"])
    ).label("blocks")
    for row in (
        await conn.execute(
            sa.select(*revision_columns(), blocks)
            .where(revisions.c.id.in_(ids))
            .order_by(revisions.c.id)
        )
    ).mappings():
        source = json_row(row)
        if content := source.pop("blocks"):
            source["excerpt"] = " ".join(
                str(block.get("value") or "")[:300] for block in content[:4]
            )
        sources.append(source)
    return {"events": event_rows, "observations": observations, "source_revisions": sources}


def _matches(pending: str | None, basis: str | None) -> BriefResult | None:
    if pending is None:
        return BriefResult("noop")
    if basis is not None and basis != pending:
        return BriefResult("stale_discarded", requeue=True, pending_basis_hash=pending)
    return None


class BriefWriter:
    def __init__(
        self,
        db_engine: AsyncEngine,
        *,
        wiki_model_profile: str = "gpt",
        platform_daily_token_budget: int,
        provider_credentials: Mapping[str, str] | None = None,
        generator: Generator | None = None,
    ) -> None:
        self.db = db_engine
        self.profile = wiki_model_profile
        self.budget = platform_daily_token_budget
        self.provider_credentials = provider_credentials
        self._custom_generator = generator

    async def _generate_attempt(
        self,
        entity: Row,
        section: str,
        inputs: Row,
        *,
        max_output_tokens: int,
        concise_retry: bool = False,
    ) -> Draft:
        credential_scope = (
            credentials.scoped(self.provider_credentials)
            if self.provider_credentials is not None
            else nullcontext()
        )
        messages = _messages(entity, section, inputs, concise_retry=concise_retry)
        with credential_scope:
            profile = get_profile(self.profile, env=self.provider_credentials)
            if profile.provider == "openai-responses" and profile.reasoning_effort is None:
                profile = profile.model_copy(update={"reasoning_effort": "low"})
            with reserve_request(messages, None, profile.capped(max_output_tokens)) as allowed:
                turn = await provider_for(profile).generate(messages, max_tokens=allowed)
        if turn.finish_reason == "length":
            raise _DraftTruncatedError("The wiki model truncated the draft at the output limit.")
        if turn.finish_reason not in (None, "stop"):
            raise _InvalidDraftError
        content = turn.content.strip()
        if content.startswith("```") and content.endswith("```"):
            content = content.partition("\n")[2][:-3]
        try:
            response = json.loads(content)
        except json.JSONDecodeError:
            raise _InvalidDraftError from None
        if not isinstance(response, dict):
            raise _InvalidDraftError
        body, ids = response.get("body_markdown"), response.get("source_revision_ids")
        if not isinstance(body, str) or not body.strip() or not isinstance(ids, list):
            raise _InvalidDraftError
        return body, [{"source_revision_id": item} for item in ids], 0, profile.model

    async def _reserve(self, day: date, tokens: int) -> bool:
        return await reserve_platform_tokens(self.db, day, tokens, self.budget)

    async def _settle(self, day: date, reserved: int, used: int) -> None:
        await settle_platform_tokens(self.db, day, reserved, used)

    async def _record_failure(
        self,
        entity_id: UUID,
        section_key: str,
        basis: str,
        code: str,
        *,
        retry_at: datetime | None = None,
    ) -> BriefResult:
        state = db.brief_section_state
        key = (state.c.entity_id == entity_id, state.c.section_key == section_key)
        async with self.db.begin() as conn:
            if code in _PROVIDER_COOLDOWN_ERRORS:
                assert retry_at is not None
                table = db.brief_provider_cooldowns
                insert = pg.insert(table).values(profile=self.profile, retry_at=retry_at)
                retry_at = await conn.scalar(
                    insert.on_conflict_do_update(
                        index_elements=[table.c.profile],
                        set_={
                            "retry_at": sa.func.greatest(table.c.retry_at, insert.excluded.retry_at)
                        },
                    ).returning(table.c.retry_at)
                )
            updated = await conn.scalar(
                sa.update(state)
                .where(*key, state.c.pending_basis_hash == basis)
                .values(last_error=_FAILURE_MESSAGES[code], last_error_code=code, retry_at=retry_at)
                .returning(state.c.pending_basis_hash)
            )
            if updated is None:
                pending = await conn.scalar(sa.select(state.c.pending_basis_hash).where(*key))
                if result := _matches(pending, basis):
                    return result
        status = (
            "budget_exhausted"
            if code == "budget_exhausted"
            else ("deferred" if retry_at is not None else "failed")
        )
        return BriefResult(status, pending_basis_hash=basis, error_code=code)

    async def _handle_generation_error(
        self, entity_id: UUID, section_key: str, basis: str, exc: Exception, status: int | None
    ) -> BriefResult:
        now = utc_now()
        retry_at = None
        if is_quota(exc):
            code = "provider_quota_exhausted"
            retry_at = _next_budget_day(now)
        elif status == 429:
            code = "provider_rate_limited"
            delay = max(_PROVIDER_COOLDOWN_S, retry_after_s(exc, cap_s=86_400, now=now) or 0)
            retry_at = now + timedelta(seconds=delay)
        elif status in (401, 403):
            code = "provider_access_denied"
            retry_at = now + timedelta(seconds=_PROVIDER_COOLDOWN_S)
        elif is_default_retryable(exc) or isinstance(exc, TransportError | APIConnectionError):
            code = "provider_unavailable"
            retry_at = now + timedelta(seconds=_PROVIDER_COOLDOWN_S)
        elif isinstance(exc, _DraftTruncatedError):
            code = "truncated_draft"
        elif isinstance(exc, _InvalidDraftError):
            code = "invalid_draft"
        elif status is not None and 400 <= status < 500:
            code = "provider_request_rejected"
        else:
            code = "generation_failed"
        _LOG.warning(
            "Wiki brief generation failed for %s %s (%s, %s, HTTP %s)",
            entity_id,
            section_key,
            code,
            type(exc).__name__,
            status,
        )
        return await self._record_failure(entity_id, section_key, basis, code, retry_at=retry_at)

    async def write_section(
        self, entity_id: UUID, section_key: str, basis_hash: str | None = None
    ) -> BriefResult:
        if section_key not in _PROMPTS:
            raise ValueError("Unknown generated wiki brief section")
        state, sections = db.brief_section_state, db.brief_sections
        section_filter = (state.c.entity_id == entity_id, state.c.section_key == section_key)
        async with self.db.connect() as conn:
            # The pending hash is a rolling digest from ingestion's _mark_dirty. Read it and
            # its inputs from the same snapshot and carry the stored digest through publication.
            await conn.execution_options(isolation_level="REPEATABLE READ")
            row = (await conn.execute(sa.select(state).where(*section_filter))).one_or_none()
            pending = row.pending_basis_hash if row is not None else None
            if result := _matches(pending, basis_hash):
                return result
            assert row is not None and pending is not None
            now = utc_now()
            if row.retry_at is not None and row.retry_at > now:
                return BriefResult(
                    "deferred", pending_basis_hash=pending, error_code=row.last_error_code
                )
            if row.retry_at is None and row.last_error_code is not None:
                return BriefResult("noop")
            cooldown = await provider_retry_at(conn, self.profile)
            if cooldown is not None and cooldown > now:
                # Release the snapshot before recording the deferral in a write transaction.
                await conn.close()
                return await self._record_failure(
                    entity_id, section_key, pending, "provider_cooldown", retry_at=cooldown
                )
            entity = (
                (
                    await conn.execute(
                        sa.select(
                            db.entities.c.canonical_key,
                            db.entities.c.name,
                            db.entities.c.sector,
                            db.entities.c.financial_group,
                            db.entities.c.currency,
                        ).where(db.entities.c.id == entity_id)
                    )
                )
                .mappings()
                .one()
            )
            entity = dict(entity)
            inputs = await _inputs(conn, entity_id, section_key)

        steps = (
            (_INITIAL_OUTPUT_TOKENS,) if self._custom_generator is not None else _OUTPUT_TOKEN_STEPS
        )
        body = ""
        refs: list[Row] = []
        model = ""
        for attempt_idx, output_cap in enumerate(steps):
            now = utc_now()
            day = now.date()
            concise_retry = attempt_idx > 0
            # Bytes bound the prompt tokens conservatively across the supported tokenizers.
            prompt = json.dumps(
                _messages(entity, section_key, inputs, concise_retry=concise_retry),
                ensure_ascii=False,
            )
            reservation = len(prompt.encode()) + 128 + output_cap
            if not await self._reserve(day, reservation):
                return await self._record_failure(
                    entity_id,
                    section_key,
                    pending,
                    "budget_exhausted",
                    retry_at=_next_budget_day(now),
                )

            used = 0
            rejected = False
            with bounded(reservation) as meter:
                try:
                    if self._custom_generator is not None:
                        body, refs, used, model = await self._custom_generator(
                            entity, section_key, inputs
                        )
                    else:
                        body, refs, used, model = await self._generate_attempt(
                            entity,
                            section_key,
                            inputs,
                            max_output_tokens=output_cap,
                            concise_retry=concise_retry,
                        )
                    if not body.strip():
                        raise _InvalidDraftError
                    break
                except _DraftTruncatedError as exc:
                    if attempt_idx + 1 < len(steps):
                        _LOG.warning(
                            "Wiki brief generation truncated for %s at %s output tokens; retrying",
                            section_key,
                            output_cap,
                        )
                        continue
                    return await self._handle_generation_error(
                        entity_id, section_key, pending, exc, None
                    )
                except Exception as exc:
                    status = status_of(exc) or status_of(getattr(exc, "response", None))
                    # Access and rate-limit rejections did not run the model.
                    rejected = status in (401, 403, 429)
                    return await self._handle_generation_error(
                        entity_id, section_key, pending, exc, status
                    )
                finally:
                    charged = 0 if rejected else max(used, meter.charged)
                    await asyncio.shield(self._settle(day, reservation, charged))

        sources = {row["id"]: row for row in inputs["source_revisions"]}
        requested_ids: list[str] = []
        valid_refs = isinstance(refs, list)
        if valid_refs:
            for ref in refs:
                if not isinstance(ref, Mapping):
                    valid_refs = False
                    break
                raw_id = ref.get("source_revision_id")
                if not isinstance(raw_id, str) or not raw_id.strip():
                    valid_refs = False
                    break
                requested_ids.append(raw_id.strip())
        unknown_ids = [ref_id for ref_id in requested_ids if ref_id not in sources]
        citations = [
            {
                "source_revision_id": source["id"],
                "url": source["url"],
                "title": source["title"],
                "revision_tag": source["revision_key"],
                "published_at": source["published_at"],
            }
            for ref_id in dict.fromkeys(requested_ids)
            if (source := sources.get(ref_id))
        ]
        if not valid_refs or unknown_ids or (sources and not citations):
            _LOG.warning(
                "Wiki brief citations were invalid or missing for %s %s", entity_id, section_key
            )
            return await self._record_failure(entity_id, section_key, pending, "invalid_citations")
        async with self.db.begin() as conn:
            # Ingestion locks the ledger before changing section state.
            await _lock_commit_counter(conn)
            row = (
                (await conn.execute(sa.select(state).where(*section_filter).with_for_update()))
                .mappings()
                .one_or_none()
            )
            if result := _matches(row["pending_basis_hash"] if row else None, pending):
                return result

            seq = await allocate_commit_seq(
                conn, actor_kind="brief_writer", provider=None, summary=f"Publish {section_key}"
            )
            version = await conn.scalar(
                sa.select(sa.func.max(sections.c.version)).where(
                    sections.c.entity_id == entity_id, sections.c.section_key == section_key
                )
            )
            if row["current_section_id"] is not None:
                await conn.execute(
                    sa.update(sections)
                    .where(sections.c.id == row["current_section_id"])
                    .values(status="superseded")
                )
            new_id = uuid4()
            await conn.execute(
                sa.insert(sections).values(
                    id=new_id,
                    entity_id=entity_id,
                    section_key=section_key,
                    version=(version or 0) + 1,
                    status="current",
                    body_markdown=body,
                    citations=citations,
                    input_versions={
                        "events": {row["id"]: row["commit_seq"] for row in inputs["events"]},
                        "observation_ids": [row["id"] for row in inputs["observations"]],
                        "source_revision_ids": list(sources),
                    },
                    basis_hash=pending,
                    model=model,
                    generated_at=utc_now(),
                    commit_seq=seq,
                )
            )
            await conn.execute(
                sa.update(state)
                .where(*section_filter)
                .values(
                    current_section_id=new_id,
                    pending_basis_hash=None,
                    pending_since=None,
                    last_error=None,
                    last_error_code=None,
                    retry_at=None,
                )
            )
        return BriefResult("published", commit_seq=seq)
