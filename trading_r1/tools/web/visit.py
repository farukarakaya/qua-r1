# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""The `visit` core tool: retrieve pages and extract their content.

For each URL: fetch (HTML via trafilatura, PDF via pdfplumber), then run a
reader-model extraction over the page text returning ``{accessible, summary,
evidence}``. Only accessible, non-empty pages are stored and added to the
citation index; paywalls, bot-walls and empty pages are reported but never cited.

Fetch and the reader client are injectable so the tool is unit-testable offline.
The reader runs through the same provider seam using the paired reader profile
selected for the active backbone.
"""

from __future__ import annotations

import asyncio
import json
import re
import unicodedata
from urllib.parse import unquote, urldefrag, urlsplit

from openai import AsyncOpenAI
from pydantic import BaseModel, Field, field_validator

from trading_r1.contract.spec import Output, Result, ToolSpec, rendered
from trading_r1.contract.units import Code, Count, Text
from trading_r1.providers import ModelProfile
from trading_r1.runtime.sources import cite_source
from trading_r1.runtime.tool_events import emit_tool_progress
from trading_r1.state.runtime_config import RuntimeConfig, load_runtime_config
from trading_r1.tools.web.cache import FetchCache
from trading_r1.tools.web.visit_fetch import Fetcher, http_fetch
from trading_r1.tools.web.visit_reader import read_page

__all__ = ["VisitRequest", "_coerce_urls", "build_visit_spec"]

_MAX_URLS = 8  # most pages one call reads
_HEADLINE_CHARS = 140  # the rail wraps, but cap so one source can't dominate
_MAX_MATCHED_PAGES = 12
_MAX_SNIPPET_PAGES = 8
_SNIPPET_RADIUS = 110
_OUTLINE_MAX_PAGES = 60
_OUTLINE_LINE_CHARS = 110

_DESCRIPTION = (
    "Fetch one or more web pages or PDFs and return grounded content with citation markers. "
    "Accessible pages are added to the bibliography; cite them inline as [N]. "
    "For multi-page PDFs (financial statements, activity reports, regulator reports), pass "
    "`query` to find matching page numbers and snippets, then pass `pages` (e.g. '17-18') "
    "to read exact tables and footnotes verbatim without summary compression."
)


def _split_one(s: str) -> list[str]:
    """Split one string into URLs: a JSON array, or a comma/whitespace-joined run."""
    s = s.strip()
    if s.startswith("["):
        try:
            parsed = json.loads(s)
            if isinstance(parsed, list):
                return [str(x).strip() for x in parsed if str(x).strip()]
        except (ValueError, TypeError):
            pass
    if "," in s or "\n" in s:
        urls = [p.strip() for p in re.split(r"[,\s]+", s) if p.strip().startswith("http")]
        if urls:
            return urls
    return [s]


def _coerce_urls(v: object) -> object:
    """Repair the URL-list shapes models emit: a lone string, a
    JSON-stringified array, or a comma / whitespace-joined string (also inside a
    list element)."""
    if isinstance(v, str):
        return _split_one(v)
    if isinstance(v, list):
        out: list[str] = []
        for item in v:
            out.extend(_split_one(item) if isinstance(item, str) else [item])
        return out
    return v


class VisitRequest(BaseModel):
    """Input for fetching and reading one or more URLs."""

    urls: list[str] = Field(
        ..., max_length=_MAX_URLS, description="One or more page URLs to fetch and read."
    )
    goal: str | None = Field(None, description="Optional focus for the extraction.")
    query: str | None = Field(
        None,
        max_length=240,
        description="Keywords to search inside a fetched PDF to locate matching page numbers "
        "and snippets without summarizing away tables.",
    )
    pages: str | None = Field(
        None,
        max_length=40,
        description="1-based PDF page or range to read verbatim, e.g. '17', '17-19', or '17,22'. "
        "Use after locating relevant pages in a PDF.",
    )

    @field_validator("urls", mode="before")
    @classmethod
    def _normalize(cls, v: object) -> object:
        return _coerce_urls(v)


def _normalize_search(text: str) -> str:
    """Fold Turkish and Latin text to ASCII lowercase for PDF keyword matching."""
    folded = text.replace("İ", "i").replace("I", "ı").casefold()
    decomposed = unicodedata.normalize("NFKD", folded).replace("ı", "i")
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def _query_terms(query: str) -> list[str]:
    raw = re.findall(r"[a-z0-9]+", _normalize_search(query))
    terms = list(dict.fromkeys(tok for tok in raw if len(tok) >= 2))
    return terms or list(dict.fromkeys(raw))


def _parse_page_spec(spec: str, page_count: int, max_pages: int) -> list[int]:
    """Parse a 1-based page list like '17', '17-19', or '17, 22' within 1..page_count."""
    parts = [part.strip() for part in spec.split(",") if part.strip()]
    if not parts:
        raise ValueError(f"specify pages within 1 to {page_count}, e.g. '17' or '17-19'")
    selected: list[int] = []
    seen: set[int] = set()
    for part in parts:
        match = re.fullmatch(r"(\d+)(?:\s*-\s*(\d+))?", part)
        if not match:
            raise ValueError(f"invalid page range {part!r}; use e.g. '17' or '17-19'")
        start = int(match.group(1))
        end = int(match.group(2)) if match.group(2) else start
        if start < 1 or end < start or end > page_count:
            raise ValueError(f"select pages within 1 to {page_count}")
        if len(selected) + (end - start + 1) > max_pages:
            raise ValueError(f"request at most {max_pages} PDF pages per read")
        for num in range(start, end + 1):
            if num not in seen:
                seen.add(num)
                selected.append(num)
    return selected


def _fallback_pdf_title(url: str, pages: tuple[str, ...]) -> str:
    """Human-readable fallback title when a PDF URL was fetched directly without search metadata."""
    parts = urlsplit(url)
    host = parts.netloc.removeprefix("www.")
    leaf = unquote(parts.path.rsplit("/", 1)[-1]).strip()
    if leaf.lower().endswith(".pdf") and len(leaf) > 4:
        clean = re.sub(r"[_-]+", " ", leaf[:-4]).strip()
        if clean:
            return f"{clean} ({host})" if host else clean
    for page in pages[:2]:
        for raw_line in page.splitlines():
            line = " ".join(raw_line.split())
            if len(line) >= 6 and any(ch.isalpha() for ch in line):
                title = line[:90].rstrip()
                return f"{title} ({host})" if host else title
    return url


def _pdf_outline(pages: tuple[str, ...]) -> str:
    """Compact page-by-page heading preview so a zero-hit query still reveals document structure."""
    lines: list[str] = []
    for idx, text in enumerate(pages[:_OUTLINE_MAX_PAGES], 1):
        heading = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
        if not heading:
            continue
        if len(heading) > _OUTLINE_LINE_CHARS:
            heading = heading[: _OUTLINE_LINE_CHARS - 3].rstrip() + "..."
        lines.append(f"p. {idx}: {heading}")
    if len(pages) > _OUTLINE_MAX_PAGES:
        lines.append(f"... ({len(pages) - _OUTLINE_MAX_PAGES} more pages)")
    return "\n".join(lines)


def _format_page_label(pages: list[int]) -> str:
    if len(pages) == 1:
        return str(pages[0])
    if pages == list(range(pages[0], pages[-1] + 1)):
        return f"{pages[0]}-{pages[-1]}"
    return ", ".join(str(p) for p in pages)


def _page_snippet(raw_text: str, terms: list[str]) -> str:
    compact = " ".join(raw_text.split())
    if not compact:
        return ""
    folded = _normalize_search(compact)
    pos = -1
    for term in terms:
        idx = folded.find(term)
        if idx != -1 and (pos == -1 or idx < pos):
            pos = idx
    if pos == -1:
        return compact[: _SNIPPET_RADIUS * 2]
    start = max(0, pos - _SNIPPET_RADIUS)
    end = min(len(compact), pos + _SNIPPET_RADIUS)
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(compact) else ""
    return f"{prefix}{compact[start:end].strip()}{suffix}"


def _search_pdf_pages(pages: tuple[str, ...], query: str) -> tuple[list[int], str]:
    terms = _query_terms(query)
    if not terms:
        return [], ""
    scored: list[tuple[int, int, int]] = []
    for idx, text in enumerate(pages, 1):
        if not text:
            continue
        folded = _normalize_search(text)
        distinct = 0
        hits = 0
        for term in terms:
            count = folded.count(term)
            if count:
                distinct += 1
                hits += count
        if distinct:
            scored.append((distinct, hits, idx))
    scored.sort(key=lambda item: (-item[0], -item[1], item[2]))
    matched = [idx for _, _, idx in scored[:_MAX_MATCHED_PAGES]]
    snippets = [
        f"p. {idx}: {_page_snippet(pages[idx - 1], terms)}" for idx in matched[:_MAX_SNIPPET_PAGES]
    ]
    return matched, "\n".join(snippets)


def _headline(summary: str) -> str:
    """A one-line takeaway from the reader summary for the live sources rail:
    the first sentence if it's a sensible length, else a truncation."""
    s = " ".join(summary.split())  # collapse newlines/runs
    m = re.match(r"(.+?[.!?])(\s|$)", s)
    head = m.group(1) if m and len(m.group(1)) <= _HEADLINE_CHARS else s
    return head if len(head) <= _HEADLINE_CHARS else head[: _HEADLINE_CHARS - 1].rstrip() + "…"


class Page(BaseModel):
    """One URL as read: a page that was read carries its bibliography number, the reader's
    summary and a verbatim excerpt; one that was not says why (``error``, or
    ``reader_error`` when the reader itself failed on a fetched page)."""

    url: Code
    accessible: bool
    citation_index: Count = None
    page_count: Count = None
    matched_pages: list[int] | None = None
    summary: Text = None
    evidence: Text = None
    error: Text = None
    reader_error: Text = None


class VisitOutput(Output):
    model_config = rendered(
        then="Cite a page that was read inline as [citation_index]. A page not accessible is "
        "unread, not evidence: rely on another source or note the gap. A reader_error is a "
        "tool or configuration failure, not a paywall. For multi-page PDFs (page_count shown), "
        "re-call `visit` with `query` to find relevant pages or `pages` (e.g. '17-18') to read "
        "tables and footnotes verbatim."
    )

    cited: Count
    pages: list[Page]


def build_visit_spec(
    cache: FetchCache,
    profile: ModelProfile,
    *,
    fetcher: Fetcher | None = None,
    client: AsyncOpenAI | None = None,
    config: RuntimeConfig | None = None,
) -> ToolSpec:
    """Build the per-run `visit` tool bound to the cache + reader backbone."""
    fetcher = fetcher or http_fetch
    cfg = config or load_runtime_config()

    async def handler(req: VisitRequest) -> Result:
        total = len(req.urls)
        # Fetch and read the pages concurrently (bounded). Citation indices and `source` events
        # are assigned in a sequential pass afterwards, in the request's URL order, so the
        # bibliography [N] is deterministic no matter which read finishes first.
        sem = asyncio.Semaphore(max(1, cfg.reader.max_concurrency))

        async def load_and_read(i: int, url: str) -> dict:
            base = urldefrag(url).url
            tag = f"({i + 1}/{total}) " if total > 1 else ""
            short = base.split("://")[-1][:42]
            # Each task is self-contained: a page's failure becomes a failed-page entry, never
            # a raised exception. So `gather` can't propagate (which would leave the sibling
            # tasks orphaned, still fetching, mutating the cache, and emitting into a
            # now-closed event scope). fetch/read already normalize their own errors; this
            # guard also covers an injected fetcher or emitter that raises.
            try:
                async with sem:
                    if cache.has_content(base):
                        text = cache.get_content(base) or ""
                        pdf_pages = cache.get_pages(base)
                    else:
                        emit_tool_progress(f"{tag}fetching {short}")
                        page = await fetcher(base)
                        if not page.ok:
                            return {"url": base, "fetch_ok": False, "error": page.error}
                        text = page.text
                        pdf_pages = page.pages
                        cache.set_content(base, text)
                        if pdf_pages:
                            cache.set_pages(base, pdf_pages)
                            if not cache.get_title(base):
                                cache.set_title(base, _fallback_pdf_title(base, pdf_pages))

                    if req.pages is not None:
                        if not pdf_pages:
                            return {
                                "url": base,
                                "fetch_ok": False,
                                "error": "pages only applies to multi-page PDF documents",
                            }
                        try:
                            selected = _parse_page_spec(
                                req.pages, len(pdf_pages), cfg.reader.pdf_max_pages_per_read
                            )
                        except ValueError as err:
                            return {"url": base, "fetch_ok": False, "error": str(err)}
                        blocks = [
                            f"--- Page {num} ---\n{pdf_pages[num - 1] or '[empty page]'}"
                            for num in selected
                        ]
                        verbatim = "\n\n".join(blocks)
                        if len(verbatim) > cfg.reader.pdf_max_verbatim_chars:
                            return {
                                "url": base,
                                "fetch_ok": False,
                                "error": "selected PDF pages are too long for one read; "
                                "choose fewer pages",
                            }
                        return {
                            "url": base,
                            "fetch_ok": True,
                            "kind": "pdf_pages",
                            "page_count": len(pdf_pages),
                            "selected": selected,
                            "verbatim": verbatim,
                        }

                    if req.query is not None and pdf_pages:
                        matched, snippets = _search_pdf_pages(pdf_pages, req.query)
                        return {
                            "url": base,
                            "fetch_ok": True,
                            "kind": "pdf_search",
                            "page_count": len(pdf_pages),
                            "matched_pages": matched,
                            "snippets": snippets or _pdf_outline(pdf_pages),
                        }

                    emit_tool_progress(f"{tag}reading {short}")
                    reader = await read_page(
                        profile, text, goal=req.goal or req.query, client=client, config=cfg
                    )
                return {
                    "url": base,
                    "fetch_ok": True,
                    "kind": "reader",
                    "page_count": len(pdf_pages) if pdf_pages else None,
                    "reader": reader,
                }
            except Exception as exc:  # noqa: BLE001  # a page's failure is reported, not raised
                return {"url": base, "fetch_ok": False, "error": f"{type(exc).__name__}: {exc}"}

        loaded = await asyncio.gather(*(load_and_read(i, url) for i, url in enumerate(req.urls)))

        pages: list[Page] = []
        for entry in loaded:  # URL order gives deterministic citation indices
            url = entry["url"]
            if not entry["fetch_ok"]:
                pages.append(Page(url=url, accessible=False, error=entry["error"]))
                continue
            kind = entry["kind"]
            if kind == "pdf_pages":
                selected = entry["selected"]
                label = _format_page_label(selected)
                cite_url = f"{url}#page={selected[0]}"
                base_title = cache.get_title(url) or url
                prefix = "p." if len(selected) == 1 else "pp."
                page_title = f"{base_title}, {prefix} {label}"
                summary = f"Verbatim PDF pages {label} of {entry['page_count']}."
                idx = cite_source(cite_url, page_title, summary, cache)
                pages.append(
                    Page(
                        url=cite_url,
                        accessible=True,
                        citation_index=idx,
                        page_count=entry["page_count"],
                        matched_pages=selected,
                        summary=summary,
                        evidence=entry["verbatim"],
                    )
                )
                continue
            if kind == "pdf_search":
                matched = entry["matched_pages"]
                count = entry["page_count"]
                if matched:
                    summary = (
                        f"Matched {len(matched)} page(s) in {count}-page PDF for {req.query!r}: "
                        f"{', '.join(str(p) for p in matched)}. "
                        "Call visit with `pages` to read exact tables verbatim."
                    )
                else:
                    summary = (
                        f"No pages matched {req.query!r} in {count}-page PDF. "
                        "Inspect the page headings below (the filing may be in Turkish) and "
                        "re-query in the document's language or pass `pages` directly."
                    )
                idx = cite_source(url, cache.get_title(url), _headline(summary), cache)
                pages.append(
                    Page(
                        url=url,
                        accessible=True,
                        citation_index=idx,
                        page_count=count,
                        matched_pages=matched,
                        summary=summary,
                        evidence=entry["snippets"] or None,
                    )
                )
                continue
            reader = entry["reader"]
            if reader["accessible"] and reader["summary"]:
                idx = cite_source(url, cache.get_title(url), _headline(reader["summary"]), cache)
                pages.append(
                    Page(
                        url=url,
                        accessible=True,
                        citation_index=idx,
                        page_count=entry.get("page_count"),
                        summary=reader["summary"],
                        evidence=reader.get("evidence") or None,
                    )
                )
            else:
                error = reader.get("error")
                if not reader.get("reader_error") and not error:
                    error = "not accessible (paywall / bot-wall / empty)"
                pages.append(
                    Page(
                        url=url,
                        accessible=False,
                        page_count=entry.get("page_count"),
                        summary=reader.get("summary") or None,
                        error=error,
                        reader_error=reader.get("reader_error"),
                    )
                )
        return Result(VisitOutput(cited=sum(p.accessible for p in pages), pages=pages))

    return ToolSpec(
        name="visit",
        display_name="web.visit",
        result_kind="web",
        tier="core",
        description=_DESCRIPTION,
        request_schema=VisitRequest,
        handler=handler,
        output=VisitOutput,
        tags=("web", "research"),
    )
