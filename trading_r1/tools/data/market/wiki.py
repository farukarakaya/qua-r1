# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Stock wiki tools for hosted research."""

from datetime import date
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from trading_r1.contract.spec import Output, Provenance, Result, ToolError, ToolSpec, hint
from trading_r1.runtime.sources import cite_source
from trading_r1.tools.data.common import Symbol
from trading_r1.tools.data.wiki_port import ScanDefinition, WikiPort, current_wiki_port

type Row = dict[str, Any]


class WikiRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class BriefRequest(WikiRequest):
    symbol: Symbol
    force_refresh: bool = False
    include_notes: bool = True


class BriefOutput(Output):
    entity: Row
    key_metrics: list[Row]
    sections: dict[str, Row]
    pending_refresh: dict[str, bool]
    coverage: list[Row]
    events: Annotated[list[Row], hint(rows=10)]
    source_revisions: list[Row]
    notes: list[Row] = Field(default_factory=list)
    freshness: dict[str, Row] = Field(default_factory=dict)
    refresh_errors: dict[str, str] = Field(default_factory=dict)


class ChangesRequest(WikiRequest):
    symbol: Symbol | None = None
    scan_id: str | None = None
    since_commit_seq: int | None = Field(None, ge=0)
    advance_checkpoint: bool = False
    limit: int = Field(50, ge=1, le=250, description="Target page size. Commits stay intact.")


class ChangesOutput(Output):
    canonical_key: str | None = None
    since_commit_seq: int
    latest_commit_seq: int
    next_since_commit_seq: int
    has_more: bool
    events: Annotated[list[Row], hint(rows=20)]
    observations: Annotated[list[Row], hint(rows=20)]


class ScanRequest(ScanDefinition):
    save_as: str | None = None
    scan_id: str | None = None


class ScanCoverage(Output):
    total_members: int
    comparable: int
    inapplicable: int
    awaiting_filings: int
    stale_refresh_queued: int
    provider_error: int


class ScanMatch(Output):
    canonical_key: str
    period_end: date
    reporting_basis: str
    value: Decimal
    unit: str
    prior_period_end: date | None
    prior_value: Decimal | None
    change: Decimal | None
    change_unit: str | None
    source_revision_ids: list[str]


class ScanExclusion(Output):
    canonical_key: str
    bucket: Literal["inapplicable", "awaiting_filings", "stale_refresh_queued", "provider_error"]
    reason: str
    last_known_value: Decimal | None
    last_known_period_end: date | None


class ScanOutput(Output):
    definition: ScanDefinition
    membership_as_of: date
    target_period_end: date | None = None
    wiki_commit_seq: int
    coverage_summary: ScanCoverage
    comparable_count: int
    matches: Annotated[list[ScanMatch], hint(rows=20)]
    exclusions: Annotated[list[ScanExclusion], hint(rows=20)]
    source_revisions: list[Row]
    roster_error: str | None = None
    scan_id: str | None = None
    run_id: str | None = None


class NoteRequest(WikiRequest):
    symbol: Symbol
    action: Literal["read", "write"] = "read"
    body_markdown: str | None = None
    section_key: str | None = None
    source_refs: list[str] = Field(default_factory=list)


class NoteOutput(Output):
    notes: list[Row]


def _port() -> WikiPort:
    port = current_wiki_port()
    if port is None:
        raise ToolError("The stock wiki requires a hosted workspace.", code="wiki_unavailable")
    return port


async def _brief(req: BriefRequest) -> Result:
    view = BriefOutput.model_validate(
        await _port().read_brief(
            req.symbol, force_refresh=req.force_refresh, include_notes=req.include_notes
        )
    )
    _cite_revisions(view.source_revisions)
    return Result(view, Provenance(source="Stock wiki", subject=view.entity["canonical_key"]))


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


async def _changes(req: ChangesRequest) -> Result:
    options = req.model_dump()
    if req.scan_id is None:
        options.pop("scan_id")
    view = ChangesOutput.model_validate(await _port().list_changes(**options))
    return Result(view, Provenance(source="Stock wiki", subject=view.canonical_key or req.scan_id))


async def _scan(req: ScanRequest) -> Result:
    definition = ScanDefinition.model_validate(
        req.model_dump(exclude_unset=True, exclude={"save_as", "scan_id"})
    )
    view = ScanOutput.model_validate(
        await _port().run_scan(definition, save_as=req.save_as, scan_id=req.scan_id)
    )
    _cite_revisions(view.source_revisions)
    return Result(view, Provenance(source="Stock wiki", subject=view.definition.universe_key))


async def _note(req: NoteRequest) -> Result:
    port = _port()
    if req.action == "write":
        if not req.body_markdown or not req.body_markdown.strip():
            raise ToolError("Provide body_markdown to write a wiki note.")
        notes = [
            await port.write_note(
                req.symbol,
                req.body_markdown,
                section_key=req.section_key,
                source_refs=tuple(req.source_refs),
            )
        ]
    else:
        notes = await port.read_notes(req.symbol)
    return Result(
        NoteOutput(notes=notes), Provenance(source="Workspace wiki notes", subject=req.symbol)
    )


WIKI_SPECS = (
    ToolSpec(
        name="data_market_wiki_brief",
        display_name="data.market.wiki_brief",
        tier="deferred",
        result_kind="data",
        description="Read a hosted BIST company brief with key metrics, filings, source freshness "
        "and workspace notes. Refreshes stale source families within a bounded wait. Pending "
        "sections retain the last published text.",
        request_schema=BriefRequest,
        output=BriefOutput,
        handler=_brief,
    ),
    ToolSpec(
        name="data_market_wiki_changes",
        display_name="data.market.wiki_changes",
        tier="deferred",
        result_kind="data",
        description="Read stock wiki events and observations by commit sequence. Use scan_id to "
        "scope changes to a saved scan and default to its latest run cutoff. Otherwise the "
        "default is your review checkpoint. Continue from next_since_commit_seq when has_more.",
        request_schema=ChangesRequest,
        output=ChangesOutput,
        handler=_changes,
    ),
    ToolSpec(
        name="data_market_wiki_scan",
        display_name="data.market.wiki_scan",
        tier="deferred",
        result_kind="data",
        description="Rank dated BIST index constituents by a wiki metric or its year-over-year "
        "change. Counts every member, cites comparable matches, and queues large refreshes. "
        "Use save_as to save the scan or scan_id to run a saved definition again.",
        request_schema=ScanRequest,
        output=ScanOutput,
        handler=_scan,
    ),
    ToolSpec(
        name="data_market_wiki_note",
        display_name="data.market.wiki_note",
        tier="deferred",
        result_kind="data",
        description="Read or append a company note shared within your hosted workspace. A note can "
        "reference sources and a brief section.",
        request_schema=NoteRequest,
        output=NoteOutput,
        handler=_note,
    ),
)
