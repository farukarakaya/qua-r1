# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Replay validated snapshot files into an isolated copy of the wiki schema."""

from dataclasses import replace
from datetime import datetime, time, timedelta
from typing import Self

import sqlalchemy as sa
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.dialects import postgresql as pg
from sqlalchemy.ext.asyncio import AsyncEngine

from trading_r1.contract.spec import ToolError
from trading_r1.saas.wiki import adapters
from trading_r1.saas.wiki import models as db
from trading_r1.saas.wiki.ingestion import IngestBatch, IngestionService, _hash
from trading_r1.tools.compute.valuation.historical import (
    CapitalChange,
    Close,
    Filing,
    ShareCount,
    multiples,
)
from trading_r1.tools.data.bist import istanbul
from trading_r1.tools.data.market import snapshots as api
from trading_r1.tools.data.market.bist_schemas import RatiosRequest

_SCHEMA = "wiki_validation"


class ValuationSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")
    symbol: str
    filings: list[Filing]
    capital: list[ShareCount | CapitalChange]
    closes: list[Close] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_inputs(self) -> Self:
        for keys in (
            [(f.period, f.published_at) for f in self.filings],
            [(s.effective, s.published_at) for s in self.capital],
            [c.at.astimezone(istanbul()).date() for c in self.closes],
        ):
            if len(set(keys)) != len(keys):
                raise ValueError("Ambiguous duplicate valuation inputs.")
        return self

    def calculate(self) -> list[dict]:
        return [
            multiples(c, self.filings, self.capital)
            for c in sorted(self.closes, key=lambda c: c.at)
        ]


def _latest():
    sources = db.source_revisions.c
    return (
        sa.select(
            sources.raw_payload.label("item"),
            sources.published_at,
            sources.url,
            sources.revision_key,
        )
        .where(sources.provider == "kap", sources.source_kind == "kap_disclosure")
        .ext(pg.distinct_on(sources.external_id))
        .order_by(sources.external_id, sources.commit_seq.desc())
        .subquery()
    )


class SnapshotWiki:
    def __init__(self, engine: AsyncEngine):
        self.engine = engine.execution_options(schema_translate_map={"wiki": _SCHEMA})

    async def initialize(self):
        async with self.engine.begin() as conn:
            await conn.execute(sa.schema.CreateSchema(_SCHEMA, if_not_exists=True))
            await conn.run_sync(db.wiki_metadata.create_all)

    async def _resume(self, provider: str, family: str, key: str, digest: str) -> int:
        c = db.source_coverage.c
        async with self.engine.connect() as conn:
            state = await conn.scalar(
                sa.select(c.cursor_state).where(
                    c.provider == provider, c.data_family == family, c.subject_key == key
                )
            )
        return state["offset"] if state and state.get("digest") == digest else 0

    async def _write(self, batch: IngestBatch, digest: str, offset: int):
        coverage = replace(
            batch.coverage,
            cursor_state={"digest": digest, "offset": offset},
            error_code="partial_snapshot",
            error_message="Imported snapshot only.",
        )
        async with self.engine.begin() as conn:
            await IngestionService().ingest_batch(conn, replace(batch, coverage=coverage))

    async def import_kap(self, rows: list[dict]):
        unique = {}
        for row in rows:
            key = row["id"]
            if key in unique and unique[key] != row:
                raise ValueError(f"Conflicting KAP snapshot rows for {key}.")
            unique[key] = row
        items = [unique[k] for k in sorted(unique)]
        digest = _hash({"format": 2, "items": items})
        start = await self._resume("kap", "kap_disclosures", "global:kap", digest)
        for offset in range(start, len(items), 100):
            page = items[offset : offset + 100]
            # Company and detail HTML carry only the broad class. Keep a known
            # member-search type when enriching the same disclosure.
            ids = [str(r["id"]) for r in page if "disclosure_class" not in r]
            if ids:
                item = _latest().c.item
                query = sa.select(item).where(
                    item["id"].astext.in_(ids), item.has_key("disclosure_class")
                )
                async with self.engine.connect() as conn:
                    known = {int(r["id"]): r for r in await conn.scalars(query)}
                for i, row in enumerate(page):
                    previous = known.get(row["id"])
                    if previous and previous["disclosure_class"] == row["type"]:
                        page[i] = {**row, "disclosure_class": row["type"], "type": previous["type"]}
            batch = adapters.normalize_kap_disclosures(None, page, provider="kap")
            await self._write(batch, digest, offset + len(page))

    async def import_ratios(self, snapshot: ValuationSnapshot):
        key = adapters.bist_key(snapshot.symbol)
        rows = snapshot.calculate()
        digest = _hash(rows)
        start = await self._resume("qua", "daily_ratios", key, digest)
        for offset in range(start, len(rows), 100):
            page = rows[offset : offset + 100]
            batch = adapters.normalize_daily_ratios(
                key, page, provider="qua", covered_from=adapters._stamp(rows[0]["day"])
            )
            await self._write(batch, digest, offset + len(page))

    async def search(self, req: api.Search) -> api.News:
        source = _latest()
        item = source.c.item
        key = item["id"].as_integer()
        query = sa.select(item, source.c.url, source.c.revision_key)
        if req.symbols:
            symbols = [adapters.bist_key(s) for s in req.symbols]
            query = query.where(item["symbols"].has_any(pg.array(symbols)))
        if req.types:
            query = query.where(
                sa.or_(item["type"].astext.in_(req.types), item["event_type"].astext.in_(req.types))
            )
        if req.start:
            query = query.where(
                source.c.published_at >= datetime.combine(req.start, time.min, istanbul())
            )
        if req.end:
            query = query.where(
                source.c.published_at
                < datetime.combine(req.end + timedelta(days=1), time.min, istanbul())
            )
        if req.query:
            document = sa.func.concat_ws(
                " ", item["title"].astext, item["summary"].astext, item["content"].astext
            )
            query = query.where(
                sa.func.to_tsvector("turkish", document).op("@@")(
                    sa.func.plainto_tsquery("turkish", req.query)
                )
            )
        if req.cursor:
            query = query.where(key < req.cursor)
        async with self.engine.connect() as conn:
            rows = (await conn.execute(query.order_by(key.desc()).limit(req.limit + 1))).all()
        items = [
            api.Filing(**row, url=url, revision_tag=revision)
            for row, url, revision in rows[: req.limit]
        ]
        return api.News(items=items, next_cursor=items[-1].id if len(rows) > req.limit else None)

    async def disclosure(self, key: int) -> api.Detail:
        source = _latest()
        async with self.engine.connect() as conn:
            result = (
                await conn.execute(
                    sa.select(source.c.item, source.c.url, source.c.revision_key).where(
                        source.c.item["id"].as_integer() == key
                    )
                )
            ).first()
        if not result or not result.item.get("content"):
            raise ToolError("KAP disclosure body is absent from this snapshot.")
        return api.Detail(**result.item, url=result.url, revision_tag=result.revision_key)

    async def ratios(self, req: RatiosRequest) -> api.Ratios:
        key = adapters.bist_key(req.symbol)
        observations = db.observations
        c = observations.c
        native = {adapters._RATIO_KEYS[m]: m for m in req.metrics}
        query = (
            sa.select(
                c.period_end, c.metric_key, c.value_numeric, db.source_revisions.c.raw_payload
            )
            .select_from(observations.join(db.entities).join(db.source_revisions))
            .where(
                db.entities.c.canonical_key == key,
                c.reporting_basis == "qua_ratio",
                c.metric_key.in_(native),
            )
        )
        if req.start:
            query = query.where(c.period_end >= req.start)
        if req.end:
            query = query.where(c.period_end <= req.end)
        days = {}
        async with self.engine.connect() as conn:
            for day, metric, value, raw in await conn.execute(
                query.order_by(c.period_end.desc()).limit(len(native) * req.limit)
            ):
                row = days.setdefault(
                    day,
                    api.Daily(
                        day=day.isoformat(),
                        as_of_quarter=raw["as_of_quarter"],
                        as_of_source=raw["as_of_source"],
                        sources=[r["source"] for r in raw["inputs"]],
                        values={},
                    ),
                )
                row.values[native[metric]] = float(value) if value is not None else None
        return api.Ratios(symbol=key, rows=list(reversed(days.values())))
