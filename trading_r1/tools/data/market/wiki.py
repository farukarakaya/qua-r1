# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Stock wiki tools for hosted research."""

from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field

from trading_r1.contract.spec import Output, Provenance, Result, ToolError, ToolSpec, hint
from trading_r1.runtime.sources import cite_source
from trading_r1.tools.data.common import Symbol
from trading_r1.tools.data.wiki_port import WikiPort, current_wiki_port

type Row = dict[str, Any]


class DossierRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbol: Symbol
    force_refresh: bool = False


class NewsRadarRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str | None = None
    symbol: Symbol | None = None
    days: int = Field(14, ge=1, le=60)
    limit: int = Field(12, ge=1, le=30)


class NewsRadarOutput(Output):
    active_themes: list[Row]
    fresh_catalysts: list[Row]
    curated_at: str | None = None
    articles: Annotated[list[Row], hint(rows=12)]
    source_revisions: list[Row] = Field(default_factory=list)


class DossierOutput(Output):
    entity: Row
    profile: Row | None
    key_metrics: list[Row]
    income_statement: list[Row]
    balance_sheet: list[Row]
    cash_flow: list[Row]
    corporate_actions: list[Row]
    corporate_action_notes: list[str] = Field(default_factory=list)
    holders: list[Row]
    events: Annotated[list[Row], hint(rows=12)]
    source_revisions: list[Row]
    freshness: dict[str, Row]
    refresh_errors: dict[str, str]


def _port() -> WikiPort:
    port = current_wiki_port()
    if port is None:
        raise ToolError("The stock wiki requires a hosted workspace.", code="wiki_unavailable")
    return port


async def _dossier(req: DossierRequest) -> Result:
    view = DossierOutput.model_validate(
        await _port().read_bist_dossier(req.symbol, force_refresh=req.force_refresh)
    )
    _cite_revisions(view.source_revisions)
    return Result(view, Provenance(source="BIST dossier", subject=view.entity["canonical_key"]))


async def _news_radar(req: NewsRadarRequest) -> Result:
    view = NewsRadarOutput.model_validate(
        await _port().search_news_radar(
            query=req.query, symbol=req.symbol, days=req.days, limit=req.limit
        )
    )
    _cite_revisions(view.articles)
    _cite_revisions(view.source_revisions)
    return Result(view, Provenance(source="News radar", subject=req.symbol or req.query or "macro"))


def _cite_revisions(revisions: list[Row]) -> None:
    for source in revisions:
        url = source.get("url")
        rev_id = source.get("id")
        if not url or rev_id is None:
            continue
        title = str(source.get("title") or url)
        source["citation"] = cite_source(
            str(url),
            title,
            title,
            revision_tag=source.get("revision_key"),
            wiki_source_revision_id=str(rev_id),
        )


WIKI_SPECS = (
    ToolSpec(
        name="data_market_bist_dossier",
        display_name="data.market.bist_dossier",
        tier="deferred",
        result_kind="data",
        description="Read a BIST company dossier with profile, financial statements, cash flow, "
        "corporate actions, holders, valuation ratios and recent KAP events. It resolves BIST "
        "tickers and refreshes missing or stale datasets within a bounded wait. Use it before "
        "separate data.market.bist or IstFin calls.",
        request_schema=DossierRequest,
        output=DossierOutput,
        handler=_dossier,
    ),
    ToolSpec(
        name="data_market_news_radar",
        display_name="data.market.news_radar",
        tier="deferred",
        result_kind="data",
        description="Search the curated macro, policy and sector catalyst radar and the stored "
        "Turkish and global wire coverage behind it. Returns active multi-week themes, fresh "
        "72-hour catalysts, their cited source revisions, and matching articles with citations. "
        "Use it before open web searches for pre-balance-sheet catalysts.",
        request_schema=NewsRadarRequest,
        output=NewsRadarOutput,
        handler=_news_radar,
    ),
)
