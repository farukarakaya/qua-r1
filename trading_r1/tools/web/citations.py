# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""The `compose_citations` core tool: hand the model its numbered bibliography.

Returns the visit-order, URL-deduped citation list so the model can place inline
`[N]` markers in its report. The harness appends the matching `## References`
block at finalize regardless, so this tool is the model's cue for *where* to
cite, not the bibliography's source of truth.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from trading_r1.contract.spec import Output, Result, ToolSpec
from trading_r1.contract.units import Count, Text
from trading_r1.tools.web.cache import FetchCache
from trading_r1.tools.web.references import format_references_block

_DEFAULT_LIMIT = 80
_MAX_LIMIT = 150

_DESCRIPTION = (
    "Return numbered sources registered so far, including pages read with `visit`, news "
    "articles, and BIST dossier/deep-dive sources. Returns up to 80 sources per call (latest "
    "first when truncated); pass `query` (e.g. a ticker or keyword), `indices`, or `offset` to "
    "inspect specific or earlier sources. A source keeps its number for the whole conversation. "
    "The report's References list uses the inline [N] markers you write."
)

_WRITE_INSTRUCTION = (
    "Place the matching [N] marker next to each claim this source list supports, including "
    "figures from BIST dossiers. Only cite verified [N] numbers from this list; never convert "
    "internal [eN] evidence IDs into [N]. The harness builds References from the markers you use."
)

_EMPTY_INSTRUCTION = (
    "No sources yet. An answer from prior knowledge is plain prose; the harness adds no "
    "bibliography then."
)

_NO_MATCH_INSTRUCTION = (
    "No sources matched the filter. Try a broader `query`, check specific `indices`, or omit "
    "filters to view the latest sources."
)


class ComposeCitationsRequest(BaseModel):
    """Input for composing or filtering the current run's citation list."""

    model_config = ConfigDict(extra="forbid")

    query: str | None = Field(
        None,
        description="Optional case-insensitive keyword filter on source title and URL.",
    )
    indices: list[int] | None = Field(
        None,
        description="Optional specific citation numbers [N] to look up.",
    )
    offset: int | None = Field(
        None,
        ge=0,
        description="Optional 0-based start offset when paging through matched sources.",
    )
    limit: int = Field(
        _DEFAULT_LIMIT,
        ge=1,
        le=_MAX_LIMIT,
        description="Maximum number of sources to return per call (default 80, max 150).",
    )


class CitationsOutput(Output):
    """The numbered sources (``references``, as the report's References will read) and what
    to do next."""

    count: Count
    matched: Count = 0
    shown: Count = 0
    truncated: bool = False
    references: Text = None
    next: Text


def build_citations_spec(cache: FetchCache) -> ToolSpec:
    """Build the per-run `compose_citations` tool bound to the cache."""

    async def handler(req: ComposeCitationsRequest) -> Result:
        citations = cache.citations
        if not citations:
            return Result(CitationsOutput(count=0, next=_EMPTY_INSTRUCTION))

        filtered = citations
        if req.indices is not None:
            wanted = set(req.indices)
            filtered = [c for c in filtered if c.index in wanted]
        if req.query and (tokens := req.query.casefold().split()):
            filtered = [
                c for c in filtered if all(tok in f"{c.title} {c.url}".casefold() for tok in tokens)
            ]

        total = len(citations)
        matched = len(filtered)
        if matched == 0:
            return Result(
                CitationsOutput(count=total, matched=0, shown=0, next=_NO_MATCH_INSTRUCTION)
            )

        if req.offset is not None:
            page = filtered[req.offset : req.offset + req.limit]
        elif matched > req.limit:
            page = filtered[-req.limit :]
        else:
            page = filtered

        truncated = len(page) < matched
        next_note = _WRITE_INSTRUCTION
        if truncated and page:
            next_note = (
                f"Showing {len(page)} of {matched} matched sources "
                f"([{page[0].index}]..[{page[-1].index}]). Filter with `query` or `indices`, "
                f"or pass `offset=0` to inspect earlier sources. {_WRITE_INSTRUCTION}"
            )
        return Result(
            CitationsOutput(
                count=total,
                matched=matched,
                shown=len(page),
                truncated=truncated,
                references=format_references_block(page),
                next=next_note,
            )
        )

    return ToolSpec(
        name="compose_citations",
        display_name="web.compose_citations",
        result_kind="web",
        tier="core",
        description=_DESCRIPTION,
        request_schema=ComposeCitationsRequest,
        handler=handler,
        output=CitationsOutput,
        tags=("research", "citations"),
        evidence=False,
    )
