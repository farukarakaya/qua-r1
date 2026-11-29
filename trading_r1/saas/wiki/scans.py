# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Dated membership and comparable observations from a shared wiki snapshot."""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg
from sqlalchemy.ext.asyncio import AsyncConnection

from trading_r1.saas.wiki import models as db
from trading_r1.saas.wiki.freshness import is_coverage_usable
from trading_r1.saas.wiki.query import Row, json_row, revision_columns
from trading_r1.tools.data.wiki_port import ScanDefinition

INLINE_SCAN_REFRESH_LIMIT = 5
METRIC_DATA_FAMILY = {
    "revenue": "financial_statements",
    "operating_profit": "financial_statements",
    "net_income": "financial_statements",
    "operating_margin": "financial_statements",
    "ebitda": "financial_statements",
    "net_debt": "financial_statements",
    "pe": "daily_ratios",
    "pb": "daily_ratios",
    "ev_sales": "daily_ratios",
    "ev_ebitda": "daily_ratios",
    "peg": "daily_ratios",
    "close_price_adj": "daily_prices",
}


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


async def fetch_scan_coverage(
    conn: AsyncConnection, members: Collection[str], family: str, provider: str
) -> dict[str, Row]:
    table = db.source_coverage
    rows = await conn.execute(
        sa.select(table).where(
            table.c.subject_key.in_(members),
            table.c.data_family == family,
            table.c.provider == provider,
        )
    )
    return {row["subject_key"]: dict(row) for row in rows.mappings()}


def _prior_year(day: date) -> date:
    if day.month == 2 and day.day == 29:
        return day.replace(year=day.year - 1, day=28)
    return day.replace(year=day.year - 1)


def _matches_filters(definition: ScanDefinition, value: Decimal, change: Decimal | None) -> bool:
    return (
        (definition.min_value is None or value >= definition.min_value)
        and (definition.max_value is None or value <= definition.max_value)
        and (
            definition.min_change is None
            or (change is not None and change >= definition.min_change)
        )
        and (
            definition.max_change is None
            or (change is not None and change <= definition.max_change)
        )
    )


@dataclass(frozen=True)
class ScanMemberClassification:
    bucket: str | None
    reason: str | None
    change: Decimal | None = None
    change_unit: str | None = None


def _compare(
    definition: ScanDefinition,
    current: Row | None,
    prior: Row | None,
    *,
    target_period_end: date | None = None,
) -> ScanMemberClassification:
    if current is not None and current["status"] == "inapplicable":
        return ScanMemberClassification(
            "inapplicable",
            current["inapplicable_reason"] or "Metric is inapplicable.",
        )
    if target_period_end is not None and (
        current is None or current["period_end"] != target_period_end
    ):
        return ScanMemberClassification(
            "awaiting_filings",
            f"Awaiting filing for target period {target_period_end.isoformat()}.",
        )
    if current is None or current["status"] != "available":
        return ScanMemberClassification("awaiting_filings", "Current observation is missing.")
    if definition.comparison == "latest":
        return ScanMemberClassification(None, None)
    if prior is not None and prior["status"] == "inapplicable":
        return ScanMemberClassification(
            "inapplicable",
            prior["inapplicable_reason"] or "Prior year is inapplicable.",
        )
    if prior is None or prior["status"] != "available":
        return ScanMemberClassification(
            "awaiting_filings", "Prior-year observation is missing on this basis."
        )
    if (current["unit"], current["currency"]) != (prior["unit"], prior["currency"]):
        return ScanMemberClassification(
            "inapplicable", "Current and prior observations use different units."
        )
    difference = current["value_numeric"] - prior["value_numeric"]
    if definition.comparison == "yoy_pct":
        if not prior["value_numeric"]:
            return ScanMemberClassification(
                "inapplicable", "Percentage change is undefined for a zero base."
            )
        return ScanMemberClassification(
            None, None, difference / abs(prior["value_numeric"]) * 100, "percent"
        )
    if definition.metric_key == "operating_margin" and current["unit"] == "ratio":
        return ScanMemberClassification(None, None, difference * 100, "pct_points")
    return ScanMemberClassification(None, None, difference, current["unit"])


def classify_scan_member(
    definition: ScanDefinition,
    *,
    current: Row | None,
    prior: Row | None,
    coverage_row: Mapping[str, Any],
    family: str,
    now: datetime,
    is_queued: bool,
    refresh_error: str | None = None,
    target_period_end: date | None = None,
) -> ScanMemberClassification:
    """Classify one universe member into comparable or one of the four exclusion buckets."""
    usable = is_coverage_usable(family, coverage_row, now=now)
    if not usable.fresh:
        checked_at = coverage_row.get("last_checked_at")
        if is_queued and (checked_at is None or checked_at <= now):
            return ScanMemberClassification("stale_refresh_queued", usable.reason)
        reason = (
            refresh_error
            or coverage_row.get("error_message")
            or coverage_row.get("error_code")
            or usable.reason
        )
        return ScanMemberClassification("provider_error", reason)
    return _compare(definition, current, prior, target_period_end=target_period_end)


def _observations(definition: ScanDefinition, keys: Collection[str]) -> sa.Select:
    obs, entity = db.observations.c, db.entities.c
    stmt = (
        sa.select(db.observations, entity.canonical_key)
        .join(db.entities, entity.id == obs.entity_id)
        .where(
            entity.canonical_key.in_(keys),
            obs.metric_key == definition.metric_key,
            obs.period_type == definition.period_type,
            obs.superseded_by.is_(None),
        )
    )
    if definition.reporting_basis is not None:
        stmt = stmt.where(obs.reporting_basis == definition.reporting_basis)
    return stmt


async def _latest_by_member(conn: AsyncConnection, stmt: sa.Select) -> dict[str, Row]:
    obs, entity = db.observations.c, db.entities.c
    rows = await conn.execute(
        stmt.ext(pg.distinct_on(entity.canonical_key)).order_by(
            entity.canonical_key,
            obs.period_end.desc(),
            (obs.reporting_basis == entity.financial_group).desc().nulls_last(),
            obs.commit_seq.desc(),
            obs.reporting_basis,
        )
    )
    return {row["canonical_key"]: dict(row) for row in rows.mappings()}


async def read_scan(
    conn: AsyncConnection,
    definition: ScanDefinition,
    *,
    members: Mapping[str, date],
    membership_as_of: date,
    provider: str,
    now: datetime,
    queued: Collection[str],
    refresh_errors: Mapping[str, str],
    roster_error: str | None,
) -> Row:
    """Read membership inputs and observations under the caller's repeatable-read snapshot."""
    family = METRIC_DATA_FAMILY[definition.metric_key]
    cutoff = await conn.scalar(sa.select(sa.func.coalesce(sa.func.max(db.commits.c.commit_seq), 0)))
    coverage = await fetch_scan_coverage(conn, members.keys(), family, provider)
    obs = db.observations.c
    stmt = _observations(definition, members.keys())
    target_period_end = definition.period_end
    current = await _latest_by_member(
        conn,
        stmt if target_period_end is None else stmt.where(obs.period_end == target_period_end),
    )
    if target_period_end is None and not definition.allow_mixed_periods:
        period_counts = Counter(
            row["period_end"]
            for key, row in current.items()
            if row["status"] == "available"
            and is_coverage_usable(family, coverage.get(key, {}), now=now).fresh
        )
        if period_counts:
            target_period_end = max(period_counts.items(), key=lambda item: (item[1], item[0]))[0]
            early_reporters = [
                key for key, row in current.items() if row["period_end"] > target_period_end
            ]
            if early_reporters:
                realigned = await _latest_by_member(
                    conn,
                    _observations(definition, early_reporters).where(
                        obs.period_end == target_period_end
                    ),
                )
                for key in early_reporters:
                    if key in realigned:
                        current[key] = realigned[key]
                    elif current[key]["status"] != "inapplicable":
                        current.pop(key, None)
    prior = {}
    if definition.comparison != "latest" and current:
        keys = {
            (row["entity_id"], _prior_year(row["period_end"]), row["reporting_basis"])
            for row in current.values()
            if row["period_end"].year > 1
            and (target_period_end is None or row["period_end"] == target_period_end)
        }
        if keys:
            rows = await conn.execute(
                stmt.where(sa.tuple_(obs.entity_id, obs.period_end, obs.reporting_basis).in_(keys))
            )
            prior = {row["canonical_key"]: dict(row) for row in rows.mappings()}

    summary = {
        "total_members": len(members),
        "comparable": 0,
        "inapplicable": 0,
        "awaiting_filings": 0,
        "stale_refresh_queued": 0,
        "provider_error": 0,
    }
    matches, exclusions = [], []
    for key in members:
        row = current.get(key)
        coverage_row = coverage.get(key, {})
        outcome = classify_scan_member(
            definition,
            current=row,
            prior=prior.get(key),
            coverage_row=coverage_row,
            family=family,
            now=now,
            is_queued=key in queued,
            refresh_error=refresh_errors.get(key),
            target_period_end=target_period_end,
        )
        if outcome.bucket is not None:
            summary[outcome.bucket] += 1
            exclusions.append(
                {"canonical_key": key, "bucket": outcome.bucket, "reason": outcome.reason}
            )
            continue

        summary["comparable"] += 1
        assert row is not None
        value = row["value_numeric"]
        if _matches_filters(definition, value, outcome.change):
            older = prior.get(key)
            revisions = [row["source_revision_id"]]
            if older is not None and older["source_revision_id"] != revisions[0]:
                revisions.append(older["source_revision_id"])
            matches.append(
                (
                    outcome.change if outcome.change is not None else value,
                    {
                        "canonical_key": key,
                        "period_end": row["period_end"].isoformat(),
                        "reporting_basis": row["reporting_basis"],
                        "value": str(value),
                        "unit": row["unit"],
                        "prior_period_end": older["period_end"].isoformat() if older else None,
                        "prior_value": str(older["value_numeric"]) if older else None,
                        "change": str(outcome.change) if outcome.change is not None else None,
                        "change_unit": outcome.change_unit,
                        "source_revision_ids": [str(revision) for revision in revisions],
                    },
                    revisions,
                )
            )

    if exclusions:
        known = await _latest_by_member(
            conn,
            _observations(definition, [row["canonical_key"] for row in exclusions]).where(
                obs.status == "available"
            ),
        )
        for exclusion in exclusions:
            last = known.get(exclusion["canonical_key"])
            exclusion["last_known_value"] = str(last["value_numeric"]) if last else None
            exclusion["last_known_period_end"] = last["period_end"].isoformat() if last else None
    matches.sort(key=lambda match: (-match[0], match[1]["canonical_key"]))
    top = matches[: definition.limit]
    revisions = {revision for _, _, ids in top for revision in ids}
    sources = (
        (
            await conn.execute(
                sa.select(*revision_columns())
                .where(db.source_revisions.c.id.in_(revisions))
                .order_by(db.source_revisions.c.commit_seq.desc(), db.source_revisions.c.id)
            )
        ).mappings()
        if revisions
        else ()
    )
    return {
        "definition": definition.model_dump(mode="json"),
        "membership_as_of": membership_as_of.isoformat(),
        "target_period_end": target_period_end.isoformat() if target_period_end else None,
        "wiki_commit_seq": cutoff,
        "coverage_summary": summary,
        "comparable_count": summary["comparable"],
        "matches": [match for _, match, _ in top],
        "exclusions": exclusions,
        "source_revisions": [json_row(row) for row in sources],
        "roster_error": roster_error,
    }
