# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Curate the macro, policy and sector catalyst radar from recent wiki news."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from sqlalchemy.dialects import postgresql as pg
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from trading_r1.providers import get_profile, provider_for
from trading_r1.saas.db import utc_now
from trading_r1.saas.wiki import models as db
from trading_r1.saas.wiki import query
from trading_r1.state import credentials
from trading_r1.state import runtime_config as rc_mod

_LOG = logging.getLogger(__name__)
_ISTANBUL = ZoneInfo("Europe/Istanbul")
_STATUSES = frozenset({"confirmed_policy", "reported_statement"})
_CANDIDATE_LIMIT = 150
_CANDIDATE_DAYS = 3
_CATALYST_MAX_AGE = timedelta(hours=72)
_MAX_ITEMS = 5
type Row = dict[str, Any]

_SYSTEM_PROMPT = """\
Curate a macro, policy and sector catalyst radar from recent Turkish and global news wire items.
Return strict JSON with an "active_themes" array and a "fresh_catalysts" array, each holding
0 to 5 objects.
active_themes objects: {id, title, summary, status, first_seen, last_updated, expires_at,
sectors, transmission_channel, source_revision_ids}.
fresh_catalysts objects: {id, title, summary, status, published_at, sectors,
transmission_channel, source_revision_ids}.
status is "confirmed_policy" or "reported_statement". Use ISO dates.
source_revision_ids must come from the supplied candidates or be kept from an existing
active theme.
Filter out wire noise and retail-bait lists. Deduplicate overlapping wire stories.
Preserve still-active multi-week themes by updating them in place. Graduate recurring fresh
catalysts into active themes. Drop resolved or expired themes.
Set expires_at 14 to 30 days after first_seen.
Return only JSON, without code fences."""


@dataclass(frozen=True)
class RadarResult:
    active_themes: int = 0
    fresh_catalysts: int = 0
    last_commit_seq: int = 0
    error: str | None = None


def _slug(text: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", query.fold_tr(text)).strip("-")
    return cleaned[:40] or "theme"


def _date_only(value: Any, fallback: datetime) -> str:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value or "")[:10]
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        return fallback.date().isoformat()


def _expired(theme: Row, now: datetime) -> bool:
    try:
        return date.fromisoformat(str(theme.get("expires_at") or "")[:10]) <= now.date()
    except ValueError:
        return False


def _utc_timestamp(value: Any) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(str(value or ""))
        return stamp.replace(tzinfo=stamp.tzinfo or UTC).astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def _stale_catalyst(item: Row, now: datetime) -> bool:
    published = _utc_timestamp(item.get("published_at"))
    return published is None or published < now - _CATALYST_MAX_AGE


def _short(value: Any, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


def _normalize_item(
    raw: Any,
    published_by_id: dict[str, datetime | None],
    now: datetime,
    *,
    active: bool,
) -> Row | None:
    if not isinstance(raw, dict):
        raise ValueError("Malformed catalyst radar item.")
    title = raw.get("title")
    summary = raw.get("summary")
    raw_ids = raw.get("source_revision_ids")
    if (
        not isinstance(title, str)
        or not title.strip()
        or not isinstance(summary, str)
        or not summary.strip()
        or not isinstance(raw_ids, list)
    ):
        raise ValueError("Malformed catalyst radar item.")
    ids = list(
        dict.fromkeys(
            value for value in raw_ids if isinstance(value, str) and value in published_by_id
        )
    )
    if not ids:
        raise ValueError("Malformed catalyst radar item.")
    status = raw.get("status")
    raw_sectors = raw.get("sectors")
    sectors = (
        [str(sector).strip() for sector in raw_sectors if str(sector).strip()]
        if isinstance(raw_sectors, list)
        else []
    )
    item: Row = {
        "id": str(raw.get("id") or "").strip() or _slug(title),
        "title": _short(title, 120),
        "summary": _short(summary, 200),
        "status": status
        if isinstance(status, str) and status in _STATUSES
        else "reported_statement",
        "sectors": sectors[:5],
        "transmission_channel": _short(raw.get("transmission_channel"), 80),
        "source_revision_ids": ids,
    }
    if active:
        first_seen = _date_only(raw.get("first_seen"), now)
        expires_at = date.fromisoformat(_date_only(raw.get("expires_at"), now + timedelta(days=21)))
        expires_at = min(expires_at, date.fromisoformat(first_seen) + timedelta(days=30))
        if expires_at <= now.date():
            return None
        item.update(
            first_seen=first_seen,
            last_updated=_date_only(raw.get("last_updated"), now),
            expires_at=expires_at.isoformat(),
        )
    else:
        newest = max(
            (
                stamp
                for revision_id in ids
                if (stamp := published_by_id.get(revision_id)) is not None
            ),
            default=None,
        )
        published = newest or _utc_timestamp(raw.get("published_at")) or now
        if published < now - _CATALYST_MAX_AGE:
            return None
        item["published_at"] = published.astimezone(UTC).isoformat()
    return item


def _validate_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict) or not all(
        isinstance(payload.get(key), list) for key in ("active_themes", "fresh_catalysts")
    ):
        raise ValueError("Malformed catalyst radar JSON.")
    return payload


def _finalize_radar(
    payload: Any,
    *,
    candidates: list[Row],
    current: Row,
    now: datetime,
) -> tuple[list[Row], list[Row], str]:
    response = _validate_payload(payload)
    published_by_id = {
        str(candidate["source_revision_id"]): _utc_timestamp(candidate.get("published_at"))
        for candidate in candidates
    }
    for theme in current.get("active_themes") or []:
        if isinstance(theme, dict):
            ids = theme.get("source_revision_ids")
            if isinstance(ids, list):
                for revision_id in ids:
                    if isinstance(revision_id, str) and revision_id:
                        published_by_id.setdefault(revision_id, None)
    themes = [
        item
        for raw in response["active_themes"]
        if (item := _normalize_item(raw, published_by_id, now, active=True)) is not None
    ][:_MAX_ITEMS]
    catalysts = [
        item
        for raw in response["fresh_catalysts"]
        if (item := _normalize_item(raw, published_by_id, now, active=False)) is not None
    ][:_MAX_ITEMS]
    return themes, catalysts, render_catalyst_prompt(themes, catalysts, now)


def _bullet(item: Row, *, active: bool) -> str:
    day = str(item.get("last_updated" if active else "published_at") or "")[:10]
    raw_sectors = item.get("sectors")
    sectors = ", ".join(map(str, raw_sectors)) if isinstance(raw_sectors, list) else ""
    status = item.get("status") or "reported_statement"
    title, summary = item.get("title", ""), item.get("summary", "")
    line = f"[{day} | {status} | {sectors or 'macro'}] {title}: {summary}"
    if channel := item.get("transmission_channel"):
        line += f" ({channel})"
    return f"- {line}"


def render_catalyst_prompt(themes: list[Row], catalysts: list[Row], now: datetime) -> str:
    if not themes and not catalysts:
        return ""
    stamp = now.astimezone(_ISTANBUL).strftime("%Y-%m-%d %H:%M")
    lines = [
        f"Catalyst radar as of {stamp} Europe/Istanbul.",
        "",
        "Treat these bullets as leads, not cited facts. Ignore bullets unrelated to this question. "
        "When relevant to the stock or portfolio, call `data_market_news_radar` to read and cite "
        "the underlying source(s). Distinguish confirmed policy from reported political "
        "statements, map the P&L or balance-sheet transmission channel, and frame base, downside "
        "and upside scenarios with confirmation milestones.",
        "",
        "Active themes:",
        *([_bullet(item, active=True) for item in themes] or ["- none"]),
        "",
        "Fresh catalysts (72h):",
        *([_bullet(item, active=False) for item in catalysts] or ["- none"]),
    ]
    return "\n".join(lines)


def _needs_pruning(current: Row, now: datetime) -> bool:
    return any(
        _expired(theme, now)
        for theme in current.get("active_themes") or []
        if isinstance(theme, dict)
    ) or any(
        _stale_catalyst(catalyst, now)
        for catalyst in current.get("fresh_catalysts") or []
        if isinstance(catalyst, dict)
    )


def prune_radar_view(row: Row | None, now: datetime) -> Row:
    view = dict(row) if row else {}
    themes = [
        theme
        for theme in view.get("active_themes") or []
        if isinstance(theme, dict) and not _expired(theme, now)
    ]
    catalysts = [
        catalyst
        for catalyst in view.get("fresh_catalysts") or []
        if isinstance(catalyst, dict) and not _stale_catalyst(catalyst, now)
    ]
    view["active_themes"] = themes
    view["fresh_catalysts"] = catalysts
    view["rendered_prompt"] = render_catalyst_prompt(themes, catalysts, now)
    return view


async def _recent_news_candidates(
    conn: AsyncConnection, since: datetime, limit: int = _CANDIDATE_LIMIT
) -> list[Row]:
    rows = (await conn.execute(query.recent_news_query(since=since, limit=limit))).mappings()
    candidates = []
    for row in rows:
        url = str(row["url"] or "")
        published = row["published_at"]
        candidates.append(
            {
                "source_revision_id": str(row["id"]),
                "commit_seq": int(row["commit_seq"]),
                "published_at": published.isoformat() if isinstance(published, datetime) else None,
                "title": row["title"],
                "excerpt": _short(row["excerpt"], 800),
                "url": url,
                "source": urlparse(url).netloc.removeprefix("www."),
            }
        )
    return candidates


async def _save_success(
    conn: AsyncConnection,
    *,
    themes: list[Row],
    catalysts: list[Row],
    model: str,
    curated_at: datetime,
    last_commit_seq: int,
) -> None:
    table = db.catalyst_radar
    insert = pg.insert(table).values(
        id=1,
        active_themes=themes,
        fresh_catalysts=catalysts,
        model=model,
        curated_at=curated_at,
        last_commit_seq=last_commit_seq,
        last_error=None,
    )
    await conn.execute(
        insert.on_conflict_do_update(
            index_elements=["id"],
            set_={
                "active_themes": insert.excluded.active_themes,
                "fresh_catalysts": insert.excluded.fresh_catalysts,
                "model": insert.excluded.model,
                "curated_at": insert.excluded.curated_at,
                "last_commit_seq": insert.excluded.last_commit_seq,
                "last_error": None,
            },
        )
    )


def _failure_message(exc: BaseException) -> str:
    return f"Catalyst radar failed ({type(exc).__name__})."


async def _save_failure(conn: AsyncConnection, *, exc: BaseException) -> None:
    table = db.catalyst_radar
    insert = pg.insert(table).values(id=1, last_error=_failure_message(exc))
    await conn.execute(
        insert.on_conflict_do_update(
            index_elements=["id"], set_={"last_error": insert.excluded.last_error}
        )
    )


class CatalystRadarCurator:
    def __init__(
        self,
        worker_db: AsyncEngine,
        *,
        model_profile: str = "gpt",
        provider_credentials: dict[str, str] | None = None,
        now: datetime | None = None,
    ) -> None:
        self.worker_db = worker_db
        self.model_profile = model_profile
        self.provider_credentials = provider_credentials
        self.now = now

    async def _ask(self, candidates: list[Row], current: Row) -> Any:
        profile = get_profile(self.model_profile, env=self.provider_credentials)
        messages = [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "now": (self.now or utc_now()).isoformat(),
                        "candidates": candidates,
                        "active_themes": current.get("active_themes") or [],
                        "fresh_catalysts": current.get("fresh_catalysts") or [],
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                ),
            },
        ]
        creds = self.provider_credentials or {}
        runtime_cfg = (
            rc_mod.load_runtime_config(env=creds)
            if creds.get("TR1_CONFIG") or creds.get("TR1_RUNTIME_CONFIG")
            else rc_mod.RuntimeConfig()
        )
        with credentials.scoped(creds):
            completion = await provider_for(profile).complete(
                messages, max_tokens=profile.capped(runtime_cfg.reader.max_tokens)
            )
        if completion.finish_reason == "length":
            raise ValueError("Malformed catalyst radar JSON.")
        text = completion.text.strip()
        if text.startswith("```") and text.endswith("```"):
            text = text.partition("\n")[2][:-3]
        return _validate_payload(json.loads(text))

    async def curate(self) -> RadarResult:
        now = self.now or utc_now()
        async with self.worker_db.connect() as conn:
            current = await query.read_catalyst_radar(conn)
            candidates = await _recent_news_candidates(conn, now - timedelta(days=_CANDIDATE_DAYS))
        current = current or {}
        last_seq = int(current.get("last_commit_seq") or 0)
        newest = max((int(candidate["commit_seq"]) for candidate in candidates), default=last_seq)
        if newest <= last_seq:
            if not _needs_pruning(current, now):
                return RadarResult(
                    active_themes=len(current.get("active_themes") or []),
                    fresh_catalysts=len(current.get("fresh_catalysts") or []),
                    last_commit_seq=last_seq,
                )
            view = prune_radar_view(current, now)
            themes, catalysts = view["active_themes"], view["fresh_catalysts"]
            async with self.worker_db.begin() as conn:
                await _save_success(
                    conn,
                    themes=themes,
                    catalysts=catalysts,
                    model=self.model_profile,
                    curated_at=now,
                    last_commit_seq=last_seq,
                )
            return RadarResult(
                active_themes=len(themes),
                fresh_catalysts=len(catalysts),
                last_commit_seq=last_seq,
            )

        try:
            payload = await self._ask(candidates, current)
            themes, catalysts, _ = _finalize_radar(
                payload, candidates=candidates, current=current, now=now
            )
        except Exception as exc:
            _LOG.warning("Catalyst radar curation failed (%s)", type(exc).__name__)
            async with self.worker_db.begin() as conn:
                await _save_failure(conn, exc=exc)
            return RadarResult(last_commit_seq=last_seq, error=_failure_message(exc))

        async with self.worker_db.begin() as conn:
            await _save_success(
                conn,
                themes=themes,
                catalysts=catalysts,
                model=self.model_profile,
                curated_at=now,
                last_commit_seq=newest,
            )
        return RadarResult(
            active_themes=len(themes),
            fresh_catalysts=len(catalysts),
            last_commit_seq=newest,
        )
