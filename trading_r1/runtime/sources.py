# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""The run's numbered sources, reachable from any tool.

A run binds its bibliography (the research tools' cache) with :func:`source_scope`; a tool adds
a source with :func:`cite_source` (visit for a page it read, a data tool for an article it
returned), which numbers it, and shows it in the rail through the tool's event channel. The
dispatcher collects the sources a call cites (:func:`source_batch`) and, once it has recorded the
call as evidence, links each to that record: a source is the evidence record that first
produced it, so `[N]` in an answer resolves to a record id.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from contextvars import ContextVar
from typing import Protocol

from trading_r1.contract import events
from trading_r1.runtime.tool_events import emit_tool_event


class Bibliography(Protocol):
    def add_citation(
        self,
        url: str,
        title: str | None = None,
        *,
        revision_tag: str | None = None,
        wiki_source_revision_id: str | None = None,
    ) -> int:
        """Add a source, optionally pinned to a wiki source revision."""
        ...

    def link(self, index: int, record: str) -> None:
        """Link source `index` to the evidence record that produced it (the first one wins)."""
        ...


_active: ContextVar[Bibliography | None] = ContextVar("tr1_sources", default=None)
_batch: ContextVar[list[tuple[Bibliography, int]] | None] = ContextVar("tr1_batch", default=None)
_emitting_revision: ContextVar[tuple[str | None, str | None]] = ContextVar(
    "tr1_source_revision", default=(None, None)
)


def source_event_revision() -> tuple[str | None, str | None]:
    """Return the revision pin while the source event callback is running."""
    return _emitting_revision.get()


@contextlib.contextmanager
def source_scope(bibliography: Bibliography) -> Iterator[None]:
    """Bind the run's bibliography for the duration of the run."""
    token = _active.set(bibliography)
    try:
        yield
    finally:
        _active.reset(token)


@contextlib.contextmanager
def source_batch() -> Iterator[list[tuple[Bibliography, int]]]:
    """Collect the sources cited while a tool call runs, as (bibliography, index) pairs."""
    cited: list[tuple[Bibliography, int]] = []
    token = _batch.set(cited)
    try:
        yield cited
    finally:
        _batch.reset(token)


def in_run() -> bool:
    """Whether a run's bibliography is bound: sources are numbered [N] only inside one."""
    return _active.get() is not None


def active_source_lines(limit: int = 80) -> list[str]:
    """Return formatted `[N] Title (URL)` lines for the active bibliography, if any."""
    bib = _active.get()
    citations = getattr(bib, "citations", None) if bib is not None else None
    if not citations:
        return []
    items = [
        c
        for c in list(citations)
        if getattr(c, "index", None) is not None and getattr(c, "url", None)
    ]
    if not items:
        return []
    lines: list[str] = []
    if len(items) > limit:
        lines.append(f"- ... ({len(items) - limit} earlier sources omitted)")
        items = items[-limit:]
    lines.extend(f"- [{c.index}] {c.title} ({c.url})" for c in items)
    return lines


def register_source_title(url: str, title: str | None) -> None:
    """Record a human-readable title for ``url`` in the active bibliography cache, if present."""
    bib = _active.get()
    setter = getattr(bib, "set_title", None) if bib is not None else None
    if setter is not None and url and title:
        setter(url, title)


def cite_source(
    url: str,
    title: str | None,
    headline: str,
    bibliography: Bibliography | None = None,
    *,
    revision_tag: str | None = None,
    wiki_source_revision_id: str | None = None,
) -> int | None:
    """Cite a source in the run's bibliography and show its number in the rail."""
    bib = bibliography or _active.get()
    if bib is None or not url:
        return None
    pin: dict[str, str] = {}
    if revision_tag is not None:
        pin["revision_tag"] = revision_tag
    if wiki_source_revision_id is not None:
        pin["wiki_source_revision_id"] = wiki_source_revision_id
    if pin:
        try:
            index = bib.add_citation(url, title, **pin)
        except TypeError:
            pin.clear()
            index = bib.add_citation(url, title)
    else:
        index = bib.add_citation(url, title)
    if (cited := _batch.get()) is not None:
        cited.append((bib, index))
    token = _emitting_revision.set((pin.get("revision_tag"), pin.get("wiki_source_revision_id")))
    try:
        emit_tool_event(events.Source(index=index, url=url, title=title or url, headline=headline))
    finally:
        _emitting_revision.reset(token)
    return index
