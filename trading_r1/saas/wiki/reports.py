# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Opt-in ingestion of Foreks broker research bulletins for the stock wiki."""

from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from urllib.parse import urlparse

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine

from trading_r1.saas.db import utc_now
from trading_r1.saas.wiki import models as db
from trading_r1.saas.wiki.crawler import (
    _EXCERPT_LIMIT,
    _article_digest,
    _build_entity_matcher,
    _match_entities,
    canonicalize_url,
)
from trading_r1.saas.wiki.ingestion import (
    CoverageWindow,
    EventEntityInput,
    EventInput,
    EventSourceInput,
    IngestBatch,
    IngestionService,
    SourceRevisionInput,
)
from trading_r1.saas.wiki.service import EnqueueBrief, SourceRefresher
from trading_r1.tools.data import bist
from trading_r1.tools.web.visit_fetch import (
    FetchedPage,
    fetch_text,
    pin_public_fetches,
    quick_fetch,
)

REPORTS_PROVIDER = "foreks"
REPORTS_FAMILY = "broker_reports"
REPORT_INDEX_URL = "https://www.foreks.com/llms-analysis.txt"
_CONTENT_URL = "https://news-content.foreks.com/{report_id}"
_DETAIL_ID_RE = re.compile(r"/haber/detay/([0-9a-f]{16,})/", re.IGNORECASE)
_FIELD_RE = re.compile(r"^- \*\*(Tarih|Özet|Detay):\*\* (.*)$")
_DETAIL_LINK_RE = re.compile(r"\]\((https://www\.foreks\.com/haber/detay/[^)\s]+)\)")
_HREF_RE = re.compile(r'<a[^>]+href="([^"]+)"', re.IGNORECASE)
_SIGNATURE_RE = re.compile(r'<p class="Signature">.*?</p>', re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")
_BROKER_RE = re.compile(r"\(([^()]+)\)\s*$")
_PLACEHOLDER_SUMMARY = "Raporun tamamına buradan ulaşabilirsiniz."
_TITLE_PREFIX = "ANALİZ-"
_PDF_PAGE_LIMIT = 10
_REPORT_CONCURRENCY = 2
_REPORT_ATTEMPTS = 3
_PENDING_REPORTS_LIMIT = 20
_USER_AGENT = "QuaResearchWiki/1.0"
_LOG = logging.getLogger(__name__)

type ReportFetcher = Callable[[str], Awaitable[FetchedPage]]


@dataclass(frozen=True, kw_only=True)
class BrokerReport:
    title: str
    broker: str | None
    published_at: datetime
    url: str
    external_id: str
    summary: str


@dataclass(frozen=True, kw_only=True)
class BrokerReportSummary:
    reports_seen: int
    reports_ingested: int
    reports_skipped: int = 0
    reports_failed: int = 0
    changed_commits: tuple[int, ...] = ()
    dirty_entities: tuple[str, ...] = ()
    index_error: str | None = None


@dataclass(frozen=True, kw_only=True)
class _ReportContent:
    text: str | None
    failed: bool = False


def _parse_index_date(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        parsed = datetime.strptime(raw, "%Y-%m-%d %H:%M")
    except ValueError:
        return None
    return parsed.replace(tzinfo=bist.istanbul()).astimezone(UTC)


def parse_analysis_index(text: str) -> list[BrokerReport]:
    """Parse the Foreks analysis index into deduplicated report references."""
    reports: list[BrokerReport] = []
    seen_urls: set[str] = set()
    for block in re.split(r"^### ", text, flags=re.MULTILINE)[1:]:
        lines = block.splitlines()
        if not lines:
            continue
        raw_title = lines[0].strip()
        fields: dict[str, str] = {}
        for line in lines[1:]:
            if match := _FIELD_RE.match(line.strip()):
                fields[match.group(1)] = match.group(2).strip()
        detail = _DETAIL_LINK_RE.search(fields.get("Detay", ""))
        published_at = _parse_index_date(fields.get("Tarih"))
        if not raw_title or detail is None or published_at is None:
            continue
        title = (
            raw_title[len(_TITLE_PREFIX) :].strip()
            if raw_title.startswith(_TITLE_PREFIX)
            else raw_title
        )
        broker = match.group(1).strip() if (match := _BROKER_RE.search(title)) else None
        url = canonicalize_url(detail.group(1))
        if url in seen_urls:
            continue
        seen_urls.add(url)
        reports.append(
            BrokerReport(
                title=title,
                broker=broker,
                published_at=published_at,
                url=url,
                external_id=hashlib.sha256(url.encode()).hexdigest()[:32],
                summary=fields.get("Özet", ""),
            )
        )
    return reports


def extract_report_links(page_html: str) -> list[str]:
    """Return HTTPS PDF links, in page order. The fetcher validates the address."""
    links: list[str] = []
    for match in _HREF_RE.finditer(page_html):
        href = html.unescape(match.group(1)).strip()
        parsed = urlparse(href)
        if parsed.scheme != "https" or not parsed.netloc:
            continue
        if not parsed.path.lower().endswith(".pdf"):
            continue
        if href not in links:
            links.append(href)
    return links


def extract_report_text(page_html: str) -> str:
    """Return the article body without the ForInvest signature block."""
    start = page_html.find('<div class="Detay">')
    if start < 0:
        return ""
    fragment = page_html[start + len('<div class="Detay">') :]
    fragment = _SIGNATURE_RE.sub(" ", fragment)
    text = " ".join(_TAG_RE.sub(" ", html.unescape(fragment)).split())
    return "" if text == _PLACEHOLDER_SUMMARY else text


def _excerpt(report: BrokerReport, text: str) -> str:
    summary = " ".join(report.summary.split())
    if summary.startswith(_TITLE_PREFIX):
        summary = summary[len(_TITLE_PREFIX) :].strip()
    lead = "" if summary in {"", report.title, _PLACEHOLDER_SUMMARY} else summary
    return " ".join(f"{lead} {text}".split())[:_EXCERPT_LIMIT]


async def _default_fetch(url: str) -> FetchedPage:
    with pin_public_fetches():
        if urlparse(url).path.lower().endswith(".pdf"):
            return await quick_fetch(url, max_pages=_PDF_PAGE_LIMIT, user_agent=_USER_AGENT)
        return await fetch_text(url, user_agent=_USER_AGENT)


async def _read_report(report: BrokerReport, fetch: ReportFetcher) -> _ReportContent:
    match = _DETAIL_ID_RE.search(urlparse(report.url).path)
    if match is None:
        return _ReportContent(text=None)
    page = await fetch(_CONTENT_URL.format(report_id=match.group(1)))
    if not (page.ok and page.text):
        return _ReportContent(text=None, failed=True)
    failed = False
    for link in extract_report_links(page.text):
        pdf = await fetch(link)
        if pdf.ok and pdf.text.strip():
            return _ReportContent(text=pdf.text)
        if pdf.error != "no extractable content":
            failed = True
    text = extract_report_text(page.text)
    return _ReportContent(text=text or None, failed=failed and not text)


async def crawl_broker_reports(
    worker_db: AsyncEngine,
    *,
    fetch: ReportFetcher | None = None,
    enqueue_brief: EnqueueBrief | None = None,
    now: datetime | None = None,
) -> BrokerReportSummary:
    """Ingest new Foreks broker bulletins as metadata and a short excerpt."""
    current = now or utc_now()
    read = fetch or _default_fetch
    ingestion = IngestionService()

    async with worker_db.connect() as conn, conn.begin():
        entity_rows = [dict(r) for r in (await conn.execute(sa.select(db.entities))).mappings()]
        alias_rows = [
            dict(r) for r in (await conn.execute(sa.select(db.entity_aliases))).mappings()
        ]
        known_ids = set(
            (
                await conn.execute(
                    sa.select(db.source_revisions.c.external_id).where(
                        db.source_revisions.c.provider == REPORTS_PROVIDER,
                        db.source_revisions.c.source_kind == "broker_report",
                    )
                )
            ).scalars()
        )
        coverage = (
            (
                await conn.execute(
                    sa.select(db.source_coverage).where(
                        db.source_coverage.c.provider == REPORTS_PROVIDER,
                        db.source_coverage.c.data_family == REPORTS_FAMILY,
                        db.source_coverage.c.subject_key == REPORT_INDEX_URL,
                    )
                )
            )
            .mappings()
            .first()
        )

    prior_cursor = (dict(coverage)["cursor_state"] or {}) if coverage else {}
    prior_raw = prior_cursor.get("last_published_at")
    prior = datetime.fromisoformat(str(prior_raw)) if prior_raw else None
    prior_pending = prior_cursor.get("pending_reports") or {}

    try:
        index = await read(REPORT_INDEX_URL)
    except Exception as exc:  # noqa: BLE001  # a broken fetch must not fail the news crawl
        index = FetchedPage(url=REPORT_INDEX_URL, text="", ok=False, error=type(exc).__name__)
    if not index.ok:
        message = index.error or "index fetch failed"
        async with worker_db.begin() as conn:
            await ingestion.record_coverage_failure(
                conn,
                provider=REPORTS_PROVIDER,
                data_family=REPORTS_FAMILY,
                subject_key=REPORT_INDEX_URL,
                error_code="wiki_reports_fetch_failed",
                error_message=message,
                cursor_state=prior_cursor or None,
                covered_through=coverage["covered_through"] if coverage else None,
                checked_at=current,
            )
        _LOG.warning("wiki broker report index fetch failed: %s", message)
        return BrokerReportSummary(reports_seen=0, reports_ingested=0, index_error=message)

    reports = parse_analysis_index(index.text)
    candidates = [
        report
        for report in reports
        if report.external_id not in known_ids
        and (prior is None or report.published_at >= prior or report.url in prior_pending)
    ]
    semaphore = asyncio.Semaphore(_REPORT_CONCURRENCY)

    async def read_one(report: BrokerReport) -> _ReportContent:
        async with semaphore:
            try:
                return await _read_report(report, read)
            except Exception:  # noqa: BLE001  # one bad report does not stop the pass
                return _ReportContent(text=None, failed=True)

    contents = await asyncio.gather(*(read_one(report) for report in candidates))

    ticker_map, name_patterns = _build_entity_matcher(entity_rows, alias_rows)
    revisions: list[SourceRevisionInput] = []
    events: list[EventInput] = []
    dirty_entities: set[str] = set()
    ingested = skipped = failed = 0
    pending_reports: dict[str, tuple[datetime, int]] = {}
    for report, content in zip(candidates, contents, strict=True):
        if content.failed:
            failed += 1
            attempts = int(prior_pending.get(report.url, 0)) + 1
            if attempts < _REPORT_ATTEMPTS:
                pending_reports[report.url] = (report.published_at, attempts)
            continue
        if content.text is None:
            skipped += 1
            continue
        excerpt = _excerpt(report, content.text)
        if not excerpt:
            skipped += 1
            continue
        match_text = f"{report.title} {content.text}"
        entity_keys = _match_entities(match_text, ticker_map, name_patterns)
        dirty_entities.update(entity_keys)
        digest = _article_digest(report.title, excerpt, report.url)
        revision = SourceRevisionInput(
            provider=REPORTS_PROVIDER,
            source_kind="broker_report",
            external_id=report.external_id,
            revision_key=digest[:16],
            content_sha256=digest,
            reuse_policy="metadata_only",
            retention_mode="metadata_excerpt",
            title=report.title,
            url=report.url,
            published_at=report.published_at,
            observed_at=current,
            raw_payload=None,
            excerpt=excerpt,
            entity_keys=entity_keys,
        )
        revisions.append(revision)
        events.append(
            EventInput(
                event_kind="news",
                title=report.title,
                summary=excerpt,
                event_at=report.published_at,
                event_id=uuid.uuid5(uuid.NAMESPACE_URL, f"qua/wiki/news-url/{report.external_id}"),
                entities=tuple(
                    EventEntityInput(entity_key=key, role="subject", confidence=Decimal("1.00"))
                    for key in entity_keys
                ),
                sources=(
                    EventSourceInput(
                        source_key=revision.key,
                        is_primary=True,
                        attribution=report.broker or "ForInvest",
                    ),
                ),
                observed_at=current,
                grouping_tier="deterministic",
            )
        )
        ingested += 1

    next_cursor = prior
    for report in candidates:
        if next_cursor is None or report.published_at > next_cursor:
            next_cursor = report.published_at
    pending_out = {
        url: attempts
        for url, (_, attempts) in sorted(
            pending_reports.items(), key=lambda item: item[1][0], reverse=True
        )[:_PENDING_REPORTS_LIMIT]
    }
    cursor_state = {"last_published_at": next_cursor.isoformat()} if next_cursor else {}
    if pending_out:
        cursor_state["pending_reports"] = pending_out
    batch = IngestBatch(
        actor_kind="crawler",
        summary=f"Crawl broker reports {REPORT_INDEX_URL}",
        coverage=CoverageWindow(
            provider=REPORTS_PROVIDER,
            data_family=REPORTS_FAMILY,
            subject_key=REPORT_INDEX_URL,
            covered_through=next_cursor or current,
            cursor_state=cursor_state,
            error_code="wiki_reports_partial" if failed else None,
            error_message=f"{failed} report fetch(es) failed." if failed else None,
        ),
        source_revisions=tuple(revisions),
        events=tuple(events),
        checked_at=current,
    )
    async with worker_db.begin() as conn:
        result = await ingestion.ingest_batch(conn, batch)
    if dirty_entities and enqueue_brief is not None:
        await SourceRefresher(worker_db, enqueue_brief=enqueue_brief).enqueue_dirty(dirty_entities)

    if ingested or skipped or failed:
        _LOG.info(
            "wiki broker reports: %d seen, %d ingested, %d skipped, %d failed",
            len(reports),
            ingested,
            skipped,
            failed,
        )
    return BrokerReportSummary(
        reports_seen=len(reports),
        reports_ingested=ingested,
        reports_skipped=skipped,
        reports_failed=failed,
        changed_commits=(result.commit_seq,) if result.commit_seq is not None else (),
        dirty_entities=tuple(sorted(dirty_entities)),
    )
