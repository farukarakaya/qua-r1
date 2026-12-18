# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Citation post-processing: pure end-of-run validation + bibliography.

Applied at the single exit (`Agent._build_result` via the `finalize` hook):
strip any model-written References list (the harness owns it), drop orphan `[N]` markers (numbers
outside the conversation's sources), and append the `## References` list of the cited sources,
under the numbers they have for the whole conversation (read but uncited ones stay in the rail
and the trajectory). When the cache is empty, no block is
appended.

Pure functions over the citation list; no I/O.
"""

from __future__ import annotations

import re
from typing import Any

# A model-written reference section (an h1-h6 heading, bold, or bare line) that is only the word
# "References": a heading that goes on ("References methodology") is report text, kept.
_REF_SECTION_RE = re.compile(
    r"\n+(?:#{1,6}\s*references:?[ \t]*(?=\n|$)|\*\*\s*references:?\s*\*\*[ \t]*(?=\n|$)"
    r"|references:?[ \t]*\n)",
    flags=re.IGNORECASE,
)
# What marks a paragraph as a list of references: an item label, a link or an address.
_REF_LINE_RE = re.compile(
    r"^[ \t]*(?:\*\*)?(?:\[\d+\]|\d+[.)]|[-*][ \t])|https?://|\]\(", flags=re.MULTILINE
)
_HEADING_RE = re.compile(r"^(#{1,6})\s", flags=re.MULTILINE)
_PARAGRAPH_RE = re.compile(r"\S(?:.|\n(?![ \t]*\n))*")
# Match 1-to-5 digit citations; standalone 4+ digit numbers not in by_index (e.g. [2026]) are kept.
_CITATION_RANGE_SEP = r"[-\u2013]"
_YEAR_RANGE_RE = re.compile(rf"(?:19|20)\d{{2}}\s*{_CITATION_RANGE_SEP}\s*(?:19|20)\d{{2}}")
_CITATION_PART = rf"\d{{1,5}}(?:\s*{_CITATION_RANGE_SEP}\s*\d{{1,5}})?"
_BRACKET_RE = re.compile(
    r"(?P<code>(?<!`)(?P<ticks>`+)(?!`).*?(?<!`)(?P=ticks)(?!`))"
    # Citations may include a data note, as in [13, data: fundamentals].
    rf"|(?P<lead>\s*)\[(?:(?P<digits>{_CITATION_PART}(?:\s*,\s*{_CITATION_PART})*)"
    r"(?:\s*[,;]\s*)?)?"
    r"(?P<data>data:[^\]\n]*)?\](?!\()"
)
_EVIDENCE_TAG_RE = re.compile(
    r"(?P<code>(?<!`)(?P<ticks>`+)(?!`).*?(?<!`)(?P=ticks)(?!`))"
    r"|(?P<lead>[ \t]*)\[(?P<eids>e\d+(?:\s*,\s*e\d+)*)\](?!\()"
)


def format_references_block(citations: list[Any]) -> str:
    """Render the bibliography: ``[N] title`` + ``    url`` per source."""
    lines: list[str] = []
    for c in citations:
        title = getattr(c, "title", None) or getattr(c, "url", "") or "(untitled)"
        url = getattr(c, "url", "")
        lines.append(f"[{c.index}] {title}")
        if url:
            lines.append(f"    {url}")
    return "\n".join(lines)


def _link_text(title: str) -> str:
    return title.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")


def format_bibliography(entries: list[Any]) -> str:
    """The References list: one item per cited source, ``- [N] [title](url)``, under its number
    (a numbered markdown list would renumber one with gaps)."""
    lines = []
    for c in entries:
        title = getattr(c, "title", None) or getattr(c, "url", "") or "(untitled)"
        url = getattr(c, "url", "")
        title = _link_text(title)
        if url and not url.startswith("urn:"):
            title = f"[{title}]({url})"
        lines.append(f"- [{c.index}] {title}")
    return "\n".join(lines)


def _end_of_list(section: str) -> int | None:
    """Where a section's list of references ends: an intro or subheadings may lead or divide it,
    and the first prose after it stops it. None when it has no list."""
    end = None
    for paragraph in _PARAGRAPH_RE.finditer(section):
        if _REF_LINE_RE.search(paragraph.group()):
            end = paragraph.end()
        elif end is not None and not _HEADING_RE.match(paragraph.group()):
            break
    return end


def _without_reference_lists(text: str) -> str:
    """``text`` without a model-written References heading and the list under it. A section is
    its heading's lines up to the next heading of its level or above; prose after the list is the
    writer's, and so is a section that is only prose."""
    kept: list[str] = []
    at = 0
    for m in _REF_SECTION_RE.finditer(text):
        if m.start() < at:
            continue
        level = len(h.group(1)) if (h := _HEADING_RE.search(m.group().lstrip("\n"))) else 7
        end = next(
            (h.start() for h in _HEADING_RE.finditer(text, m.end()) if len(h.group(1)) <= level),
            len(text),
        )
        section = text[m.end() : end]
        listed = _end_of_list(section)
        if section.strip() and listed is None:
            continue
        kept.append(text[at : m.start()].strip())
        at = m.end() + (listed if listed is not None else len(section))
    kept.append(text[at:].lstrip())
    return "\n\n".join(part for part in kept if part)


def validate_and_append_references(text: str, citations: list[Any]) -> tuple[str, dict[str, Any]]:
    """Validate the inline markers and append the matching ``## References`` list, in the order
    of the sources' numbers. Markers outside the sources and model-written reference sections
    are dropped. Returns ``(text, stats)``."""
    body = _without_reference_lists(text).rstrip()
    by_index = {c.index: c for c in citations}
    by_record: dict[str, list[int]] = {}
    for c in citations:
        rec = getattr(c, "record", None)
        if rec:
            by_record.setdefault(str(rec), []).append(c.index)
    cited: set[int] = set()
    orphans: set[int] = set()

    def _resolve_evidence_tag(match: re.Match[str]) -> str:
        if match.group("code"):
            return match.group("code")
        resolved: list[int] = []
        for eid in (part.strip() for part in match.group("eids").split(",")):
            indices = by_record.get(eid)
            if indices and len(indices) == 1:
                resolved.append(indices[0])
        if not resolved:
            return ""
        return f"{match.group('lead')}[{', '.join(map(str, sorted(set(resolved))))}]"

    body = _EVIDENCE_TAG_RE.sub(_resolve_evidence_tag, body)

    def _check(match: re.Match[str]) -> str:
        if match.group("code"):
            return match.group("code")
        digits = match.group("digits")
        has_data = bool(match.group("data"))
        if digits is None and match.group(0).strip() == "[]":  # empty brackets are the writer's
            return match.group(0)
        if digits and not has_data and _YEAR_RANGE_RE.fullmatch(digits):
            return match.group(0)
        parts = [part.strip() for part in digits.split(",")] if digits else []
        tokens = [
            tok.strip()
            for part in parts
            for tok in re.split(_CITATION_RANGE_SEP, part)
            if tok.strip()
        ]
        nums: set[int] = set()
        for part in parts:
            start, *end = map(int, re.split(_CITATION_RANGE_SEP, part))
            stop = end[0] if end else start
            if 0 <= stop - start <= 50:
                nums.update(range(start, stop + 1))
        kept = nums.intersection(by_index)
        if not kept and not has_data and tokens and all(len(tok) >= 4 for tok in tokens):
            return match.group(0)
        cited.update(kept)
        orphans.update(nums.difference(by_index))
        if not kept:
            return ""
        return f"{match.group('lead')}[{', '.join(map(str, sorted(kept)))}]"

    body = _BRACKET_RE.sub(_check, body)
    stats = {
        "n_refs": len(citations),
        "n_inline_citations": len(cited),
        "cited_indices": sorted(cited),
        "n_orphans_stripped": len(orphans),
        "unused_indices": sorted(set(by_index) - cited),
    }
    if not cited:  # no sources, or sources read but none cited: no bibliography
        return body + "\n", stats
    entries = [by_index[i] for i in sorted(cited)]
    return body + "\n\n## References\n\n" + format_bibliography(entries) + "\n", stats
