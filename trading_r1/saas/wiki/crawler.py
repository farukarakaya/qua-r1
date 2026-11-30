# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Stage 3 RSS news crawler, Tier 1 deterministic linker, and periodic BIST fetcher."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import html
import json
import re
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import httpx
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine

from trading_r1.contract.spec import ToolError
from trading_r1.saas.db import utc_now
from trading_r1.saas.wiki import models as db
from trading_r1.saas.wiki import scans
from trading_r1.saas.wiki.browser import ArticleBrowser
from trading_r1.saas.wiki.freshness import is_refresh_due
from trading_r1.saas.wiki.ingestion import (
    CoverageWindow,
    EventEntityInput,
    EventInput,
    EventSourceInput,
    IngestBatch,
    IngestionService,
    SourceRevisionInput,
)
from trading_r1.saas.wiki.service import (
    BACKGROUND_REFRESH_TIMEOUT_S,
    SOURCE_PROVIDERS,
    EnqueueBrief,
    EnqueueRefresh,
    SourceRefresher,
)
from trading_r1.tools.data import bist
from trading_r1.tools.web.visit_fetch import BlockedAddressError, _PublicTransport

_TRACKING_PARAMS = frozenset({"fbclid", "gclid", "mc_cid", "mc_eid", "ref", "src"})
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_KAP_URL_RE = re.compile(r"kap\.org\.tr/(?:tr|en)/Bildirim/(\d+)", re.IGNORECASE)
_KAP_REF_RE = re.compile(r"\bKAP(?:\s+Bildirim(?:i)?|\s+ID)?\s*[:#]?\s*(\d{5,})\b", re.IGNORECASE)
_TICKER_RE = re.compile(r"(?<![A-Z0-9])([A-Z]{4,5})(?![A-Z0-9])")
_EXCERPT_LIMIT = 500
_CURSOR_SEEN_LIMIT = 200
_MAX_ARTICLE_ATTEMPTS = 3
_MAX_FEED_BYTES = 5 * 1024 * 1024
# The provider key for RSS news feeds. It predates other feeds and stays for coverage rows.
_RSS_PROVIDER = "investing_rss"


def _fold_tr(text: str) -> str:
    return " ".join(text.replace("İ", "i").replace("I", "ı").lower().split())


_PENDING_ARTICLES_LIMIT = 50
_USER_AGENT = "QuaResearchWiki/1.0"
_PERIODIC_FAMILIES = ("daily_prices", "financial_statements", "kap_disclosures", "daily_ratios")
type ArticleSummary = Callable[[str, str], Awaitable[str]]


@dataclass(frozen=True, kw_only=True)
class NewsArticle:
    feed_url: str
    title: str
    url: str
    canonical_url: str
    external_id: str
    revision_key: str
    content_sha256: str
    published_at: datetime
    excerpt: str | None = None
    body: str | None = None
    summary: str | None = None
    rss_sha256: str | None = None


@dataclass(frozen=True, kw_only=True)
class FeedFetchResult:
    feed_url: str
    articles: tuple[NewsArticle, ...] = ()
    not_modified: bool = False
    etag: str | None = None
    last_modified: str | None = None


@dataclass(frozen=True, kw_only=True)
class NewsCrawlSummary:
    feeds_checked: int
    feeds_failed: int
    articles_seen: int
    changed_commits: tuple[int, ...] = ()
    dirty_entities: tuple[str, ...] = ()
    articles_failed: int = 0


@dataclass(frozen=True, kw_only=True)
class PeriodicFetchSummary:
    active_members: int
    queued_by_family: dict[str, int]
    roster_error: str | None = None


def canonicalize_url(url: str) -> str:
    """Normalize an article URL and strip transient tracking query parameters."""
    parsed = urlparse(url.strip())
    scheme = (parsed.scheme or "https").lower()
    netloc = parsed.netloc.lower()
    path = parsed.path.rstrip("/") or "/"
    query = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if not k.lower().startswith("utm_") and k.lower() not in _TRACKING_PARAMS
    ]
    return urlunparse((scheme, netloc, path, "", urlencode(query), ""))


def _clean_text(raw: str | None) -> str:
    if not raw:
        return ""
    stripped = _HTML_TAG_RE.sub(" ", html.unescape(raw))
    return " ".join(stripped.split())


def _parse_datetime(raw: str | None, fallback: datetime) -> datetime:
    if not raw or not raw.strip():
        return fallback
    text = raw.strip()
    for parser in (
        parsedate_to_datetime,
        lambda value: datetime.fromisoformat(value.replace("Z", "+00:00")),
    ):
        try:
            parsed = parser(text)
        except (TypeError, ValueError):
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    return fallback


def _child_text(node: ET.Element, *names: str) -> str | None:
    wanted = set(names)
    for child in node:
        local = child.tag.rsplit("}", 1)[-1]
        if local in wanted and child.text and child.text.strip():
            return child.text.strip()
    return None


def _atom_link(entry: ET.Element) -> str | None:
    for child in entry:
        if child.tag.rsplit("}", 1)[-1] != "link":
            continue
        rel = (child.attrib.get("rel") or "alternate").lower()
        href = (child.attrib.get("href") or "").strip()
        if href and rel == "alternate":
            return href
    return _child_text(entry, "link")


def parse_rss_feed(xml_text: str, *, feed_url: str, fetched_at: datetime) -> list[NewsArticle]:
    """Parse RSS 2.0 or Atom XML into deduplicated ``NewsArticle`` items."""
    try:
        root = ET.fromstring(xml_text.strip())
    except ET.ParseError as exc:
        raise ToolError(
            f"Malformed RSS feed XML from {feed_url}.",
            code="wiki_feed_fetch_failed",
        ) from exc

    entries: list[tuple[str | None, str | None, str | None, str | None]] = []
    channel = root.find("channel")
    if channel is not None:
        for item in channel.findall("item"):
            entries.append(
                (
                    _child_text(item, "title"),
                    _child_text(item, "link"),
                    _child_text(item, "pubDate", "published", "updated", "date"),
                    _child_text(item, "description", "summary", "encoded"),
                )
            )
    else:
        for entry in root:
            if entry.tag.rsplit("}", 1)[-1] != "entry":
                continue
            entries.append(
                (
                    _child_text(entry, "title"),
                    _atom_link(entry),
                    _child_text(entry, "published", "updated"),
                    _child_text(entry, "summary", "content"),
                )
            )

    articles: list[NewsArticle] = []
    seen_urls: set[str] = set()
    for raw_title, raw_link, raw_pub, raw_desc in entries:
        title = _clean_text(raw_title)
        link = (raw_link or "").strip()
        if not title or not link:
            continue
        canon = canonicalize_url(link)
        if canon in seen_urls:
            continue
        seen_urls.add(canon)
        description = _clean_text(raw_desc)
        excerpt = description[:_EXCERPT_LIMIT] or None
        digest = hashlib.sha256(
            json.dumps(
                [title, description, canon, raw_pub or ""],
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        articles.append(
            NewsArticle(
                feed_url=feed_url,
                title=title,
                url=canon,
                canonical_url=canon,
                external_id=hashlib.sha256(canon.encode()).hexdigest()[:32],
                revision_key=digest[:16],
                content_sha256=digest,
                published_at=_parse_datetime(raw_pub, fetched_at),
                excerpt=excerpt,
            )
        )
    return articles


async def _read_bounded_feed(resp: httpx.Response, feed_url: str) -> str:
    chunks: list[bytes] = []
    total = 0
    async for chunk in resp.aiter_bytes():
        total += len(chunk)
        if total > _MAX_FEED_BYTES:
            raise ToolError(
                f"Feed response exceeded size limit for {feed_url}.",
                code="wiki_feed_fetch_failed",
            )
        chunks.append(chunk)
    encoding = resp.encoding or "utf-8"
    return b"".join(chunks).decode(encoding, errors="replace")


async def fetch_rss_feed(
    feed_url: str,
    *,
    client: httpx.AsyncClient | None = None,
    cursor: Mapping[str, Any] | None = None,
    timeout_s: float = 15.0,
) -> FeedFetchResult:
    """Fetch one RSS/Atom feed using conditional HTTP headers when available."""
    headers = {"User-Agent": _USER_AGENT}
    if cursor:
        if etag := cursor.get("etag"):
            headers["If-None-Match"] = str(etag)
        if last_mod := cursor.get("last_modified"):
            headers["If-Modified-Since"] = str(last_mod)

    async def _fetch(active: httpx.AsyncClient) -> tuple[int, httpx.Headers, str]:
        async with active.stream("GET", feed_url, headers=headers) as resp:
            if resp.status_code == 304:
                return 304, resp.headers, ""
            if resp.status_code >= 400:
                raise ToolError(
                    f"Feed request returned HTTP {resp.status_code} for {feed_url}.",
                    code="wiki_feed_fetch_failed",
                )
            return resp.status_code, resp.headers, await _read_bounded_feed(resp, feed_url)

    try:
        if client is None:
            async with httpx.AsyncClient(
                transport=_PublicTransport(),
                timeout=timeout_s,
                follow_redirects=True,
                trust_env=False,
            ) as owned:
                status_code, resp_headers, body_text = await _fetch(owned)
        else:
            status_code, resp_headers, body_text = await _fetch(client)
    except (BlockedAddressError, httpx.HTTPError) as exc:
        raise ToolError(
            f"Feed request failed for {feed_url}.", code="wiki_feed_fetch_failed"
        ) from exc

    etag_out = resp_headers.get("etag") or (cursor or {}).get("etag")
    last_mod_out = resp_headers.get("last-modified") or (cursor or {}).get("last_modified")
    if status_code == 304:
        return FeedFetchResult(
            feed_url=feed_url,
            articles=(),
            not_modified=True,
            etag=etag_out,
            last_modified=last_mod_out,
        )
    articles = parse_rss_feed(body_text, feed_url=feed_url, fetched_at=utc_now())
    return FeedFetchResult(
        feed_url=feed_url,
        articles=tuple(articles),
        not_modified=False,
        etag=etag_out,
        last_modified=last_mod_out,
    )


async def _analyze_article(
    worker_db: AsyncEngine,
    article: NewsArticle,
    fetch: Callable[[str], Awaitable[str]],
    summarize: ArticleSummary,
) -> NewsArticle:
    body = await fetch(article.canonical_url)
    if not body.strip():
        raise ToolError("The article is empty.", code="wiki_article_fetch_failed")
    digest = hashlib.sha256(
        json.dumps([article.title, article.canonical_url, body], ensure_ascii=False).encode()
    ).hexdigest()
    sources = db.source_revisions
    async with worker_db.connect() as conn:
        summary = await conn.scalar(
            sa.select(sources.c.excerpt).where(
                sources.c.provider == _RSS_PROVIDER,
                sources.c.source_kind == "news_article",
                sources.c.external_id == article.external_id,
                sources.c.revision_key == digest[:16],
            )
        )
    if summary is None:
        summary = await summarize(article.title, body)
    return replace(
        article,
        body=body,
        summary=summary,
        revision_key=digest[:16],
        content_sha256=digest,
        rss_sha256=article.rss_sha256 or article.content_sha256,
    )


async def _read_articles(
    worker_db: AsyncEngine,
    result: FeedFetchResult,
    prior_cursor: Mapping[str, Any],
    fetch: Callable[[str], Awaitable[str]],
    summarize: ArticleSummary,
) -> tuple[FeedFetchResult, list[dict[str, Any]], list[NewsArticle], ToolError | None]:
    articles: dict[str, NewsArticle] = {}
    attempts_by_url: dict[str, int] = {}
    for stored in prior_cursor.get("pending_articles", []):
        data = dict(stored)
        prior_attempts = int(data.pop("attempts", 0) or 0)
        article = NewsArticle(
            **{**data, "published_at": datetime.fromisoformat(data["published_at"])}
        )
        articles[article.canonical_url] = article
        attempts_by_url[article.canonical_url] = prior_attempts
    processed = prior_cursor.get("processed_rss") or {}
    for article in result.articles:
        prior = articles.get(article.canonical_url)
        if prior is not None:
            prior_fp = prior.rss_sha256 or prior.content_sha256
            if prior_fp != article.content_sha256:
                attempts_by_url[article.canonical_url] = 0
                articles[article.canonical_url] = article
        elif processed.get(article.external_id) != article.content_sha256:
            articles[article.canonical_url] = article
            attempts_by_url[article.canonical_url] = 0
    semaphore = asyncio.Semaphore(4)

    async def read(article: NewsArticle) -> NewsArticle:
        async with semaphore:
            return await _analyze_article(worker_db, article, fetch, summarize)

    results = await asyncio.gather(
        *(read(article) for article in articles.values()), return_exceptions=True
    )
    ready: list[NewsArticle] = []
    pending_items: list[tuple[NewsArticle, dict[str, Any]]] = []
    exhausted: list[NewsArticle] = []
    error = None
    for article, outcome in zip(articles.values(), results, strict=True):
        if isinstance(outcome, BaseException):
            if not isinstance(outcome, Exception):
                raise outcome
            prior_attempts = attempts_by_url.get(article.canonical_url, 0)
            budget_exhausted = (
                isinstance(outcome, ToolError) and outcome.code == "wiki_article_budget_exhausted"
            )
            attempts = prior_attempts if budget_exhausted else prior_attempts + 1
            if not budget_exhausted and attempts >= _MAX_ARTICLE_ATTEMPTS:
                exhausted.append(article)
                error = error or (
                    outcome
                    if isinstance(outcome, ToolError)
                    else ToolError("Article processing failed.", code="wiki_article_fetch_failed")
                )
                continue
            error = (
                outcome
                if isinstance(outcome, ToolError)
                else ToolError("Article processing failed.", code="wiki_article_fetch_failed")
            )
            pending_items.append(
                (
                    article,
                    {
                        **asdict(article),
                        "body": None,
                        "published_at": article.published_at.isoformat(),
                        "attempts": attempts,
                    },
                )
            )
        else:
            ready.append(outcome)
    if len(pending_items) > _PENDING_ARTICLES_LIMIT:
        pending_items.sort(key=lambda pair: pair[0].published_at)
        for evicted, _ in pending_items[:-_PENDING_ARTICLES_LIMIT]:
            exhausted.append(evicted)
        pending_items = pending_items[-_PENDING_ARTICLES_LIMIT:]
    pending = [entry for _, entry in pending_items]
    return replace(result, articles=tuple(ready)), pending, exhausted, error


def _extract_kap_id(text: str) -> str | None:
    if match := _KAP_URL_RE.search(text):
        return match.group(1)
    if match := _KAP_REF_RE.search(text):
        return match.group(1)
    return None


def _build_entity_matcher(
    entity_rows: list[Mapping[str, Any]],
    alias_rows: list[Mapping[str, Any]],
) -> tuple[dict[str, str], list[tuple[re.Pattern[str], str]]]:
    by_id = {row["id"]: row["canonical_key"] for row in entity_rows}
    ticker_map: dict[str, str] = {}
    name_patterns: list[tuple[re.Pattern[str], str]] = []
    seen_names: set[tuple[str, str]] = set()

    def add_name(raw_name: str | None, canonical_key: str) -> None:
        norm = _fold_tr(raw_name or "")
        if len(norm) < 5 or (norm, canonical_key) in seen_names:
            return
        seen_names.add((norm, canonical_key))
        pattern = re.compile(rf"\b{re.escape(norm)}\b")
        name_patterns.append((pattern, canonical_key))

    for row in entity_rows:
        canonical_key = row["canonical_key"]
        if ticker := row.get("ticker"):
            ticker_map[str(ticker).upper()] = canonical_key
        add_name(row.get("name"), canonical_key)

    for row in alias_rows:
        canonical_key = by_id.get(row["entity_id"])
        if canonical_key is None:
            continue
        if row["alias_kind"] == "ticker":
            ticker_map[str(row["alias_value"]).upper()] = canonical_key
        elif row["alias_kind"] == "name_norm":
            add_name(row["alias_value"], canonical_key)
    return ticker_map, name_patterns


def _match_entities(
    text: str,
    ticker_map: Mapping[str, str],
    name_patterns: list[tuple[re.Pattern[str], str]],
) -> tuple[str, ...]:
    matched: set[str] = set()
    for token in _TICKER_RE.findall(text):
        if key := ticker_map.get(token):
            matched.add(key)
    folded = _fold_tr(text)
    for pattern, key in name_patterns:
        if pattern.search(folded):
            matched.add(key)
    return tuple(sorted(matched))


def build_news_batch(
    result: FeedFetchResult,
    *,
    entity_rows: list[Mapping[str, Any]],
    alias_rows: list[Mapping[str, Any]],
    prior_cursor: Mapping[str, Any] | None,
    checked_at: datetime,
) -> tuple[IngestBatch, set[str]]:
    """Convert one fetched feed into a Tier 1 deterministic ``IngestBatch``."""
    ticker_map, name_patterns = _build_entity_matcher(entity_rows, alias_rows)
    revisions: list[SourceRevisionInput] = []
    events_by_key: dict[str, EventInput] = {}
    dirty_entities: set[str] = set()
    latest_pub: datetime | None = None

    for article in result.articles:
        if latest_pub is None or article.published_at > latest_pub:
            latest_pub = article.published_at
        text = f"{article.title} {article.body or ''} {article.excerpt or ''}"
        entity_keys = _match_entities(text, ticker_map, name_patterns)
        dirty_entities.update(entity_keys)
        kap_id = _extract_kap_id(f"{text} {article.canonical_url}")
        primary_key = f"kap:{kap_id}" if kap_id else None

        revision = SourceRevisionInput(
            provider=_RSS_PROVIDER,
            source_kind="news_article",
            external_id=article.external_id,
            revision_key=article.revision_key,
            content_sha256=article.content_sha256,
            reuse_policy="metadata_only",
            retention_mode="metadata_excerpt",
            title=article.title,
            url=article.canonical_url,
            published_at=article.published_at,
            observed_at=checked_at,
            raw_payload=None,
            excerpt=article.summary or article.excerpt,
            entity_keys=entity_keys,
        )
        revisions.append(revision)

        event_key = primary_key or f"url:{article.external_id}"
        entities = tuple(
            EventEntityInput(entity_key=key, role="subject", confidence=Decimal("1.00"))
            for key in entity_keys
        )
        source_link = EventSourceInput(
            source_key=revision.key,
            is_primary=primary_key is None,
            attribution=result.feed_url,
        )
        if existing := events_by_key.get(event_key):
            merged_entities = tuple(
                {link.entity_key: link for link in (*existing.entities, *entities)}.values()
            )
            merged_sources = tuple(
                {link.source_key: link for link in (*existing.sources, source_link)}.values()
            )
            events_by_key[event_key] = EventInput(
                event_kind="news",
                title=existing.title,
                summary=existing.summary,
                event_at=min(existing.event_at, article.published_at),
                primary_filing_key=existing.primary_filing_key,
                event_id=existing.event_id,
                entities=merged_entities,
                sources=merged_sources,
                observed_at=checked_at,
                grouping_tier="deterministic",
            )
        else:
            event_id = (
                None
                if primary_key is not None
                else uuid.uuid5(uuid.NAMESPACE_URL, f"qua/wiki/news-url/{article.external_id}")
            )
            events_by_key[event_key] = EventInput(
                event_kind="news",
                title=article.title,
                summary=article.summary or article.excerpt or article.title,
                event_at=article.published_at,
                primary_filing_key=primary_key,
                event_id=event_id,
                entities=entities,
                sources=(source_link,),
                observed_at=checked_at,
                grouping_tier="deterministic",
            )

    seen_ids = list((prior_cursor or {}).get("seen_ids") or [])
    for rev in revisions:
        token = f"{rev.external_id}:{rev.revision_key}"
        if token in seen_ids:
            seen_ids.remove(token)
        seen_ids.append(token)
    cursor_state: dict[str, Any] = {
        "seen_ids": seen_ids[-_CURSOR_SEEN_LIMIT:],
    }
    if result.etag:
        cursor_state["etag"] = result.etag
    if result.last_modified:
        cursor_state["last_modified"] = result.last_modified
    prior_pub = (prior_cursor or {}).get("last_published_at")
    if prior_pub:
        previous_pub = datetime.fromisoformat(str(prior_pub))
        latest_pub = max(latest_pub, previous_pub) if latest_pub is not None else previous_pub
    covered_through = latest_pub or checked_at
    if latest_pub is not None:
        cursor_state["last_published_at"] = latest_pub.isoformat()

    batch = IngestBatch(
        actor_kind="crawler",
        summary=f"Crawl RSS feed {result.feed_url}",
        coverage=CoverageWindow(
            provider=_RSS_PROVIDER,
            data_family="news_feed",
            subject_key=result.feed_url,
            covered_through=covered_through,
            cursor_state=cursor_state,
        ),
        source_revisions=tuple(revisions),
        events=tuple(events_by_key.values()),
        checked_at=checked_at,
    )
    return batch, dirty_entities


async def crawl_news_feeds(
    worker_db: AsyncEngine,
    feeds: Collection[str],
    *,
    summarize_article: ArticleSummary,
    article_fetcher: Callable[[str], Awaitable[str]] | None = None,
    fetcher: Callable[[str, Mapping[str, Any] | None], Awaitable[FeedFetchResult]] | None = None,
    enqueue_brief: EnqueueBrief | None = None,
    fetch_bodies: bool = True,
    now: datetime | None = None,
) -> NewsCrawlSummary:
    """Fetch and idempotently ingest each configured RSS feed."""
    ingestion = IngestionService()
    changed_commits: list[int] = []
    dirty_entities: set[str] = set()
    feeds_failed = 0
    articles_seen = 0
    articles_failed = 0

    async with worker_db.connect() as conn, conn.begin():
        entity_rows = [dict(r) for r in (await conn.execute(sa.select(db.entities))).mappings()]
        alias_rows = [
            dict(r) for r in (await conn.execute(sa.select(db.entity_aliases))).mappings()
        ]
        cov_rows = {
            row["subject_key"]: dict(row)
            for row in (
                await conn.execute(
                    sa.select(db.source_coverage).where(
                        db.source_coverage.c.provider == _RSS_PROVIDER,
                        db.source_coverage.c.data_family == "news_feed",
                    )
                )
            ).mappings()
        }

    async with (
        httpx.AsyncClient(
            transport=_PublicTransport(),
            timeout=15.0,
            follow_redirects=True,
            trust_env=False,
        ) as client,
        ArticleBrowser() if fetch_bodies else contextlib.nullcontext() as browser,
    ):
        for feed_url in feeds:
            prior_cov = cov_rows.get(feed_url, {})
            prior_cursor = prior_cov.get("cursor_state") or {}
            try:
                if fetcher is not None:
                    result = await fetcher(feed_url, prior_cursor)
                else:
                    # Summary-only or older coverage needs one unconditional read for bodies.
                    result = await fetch_rss_feed(
                        feed_url,
                        client=client,
                        cursor=prior_cursor
                        if (not fetch_bodies or prior_cursor.get("articles_read"))
                        else None,
                    )
            except Exception as exc:
                feeds_failed += 1
                error_code = (
                    exc.code if isinstance(exc, ToolError) and exc.code else "wiki_feed_error"
                )
                error_msg = (
                    str(exc)
                    if isinstance(exc, ToolError)
                    else f"Feed fetch failed ({type(exc).__name__})."
                )
                async with worker_db.begin() as conn:
                    await ingestion.record_coverage_failure(
                        conn,
                        provider=_RSS_PROVIDER,
                        data_family="news_feed",
                        subject_key=feed_url,
                        error_code=error_code,
                        error_message=error_msg,
                        cursor_state=prior_cursor if isinstance(prior_cursor, dict) else None,
                        covered_through=prior_cov.get("covered_through"),
                        checked_at=now or utc_now(),
                    )
                continue

            articles_seen += len(result.articles)
            if fetch_bodies:
                result, pending, exhausted, article_error = await _read_articles(
                    worker_db,
                    result,
                    prior_cursor,
                    article_fetcher or browser.fetch,
                    summarize_article,
                )
            else:
                pending, exhausted, article_error = [], [], None
            # Save analyzed and retry-exhausted RSS versions atomically with coverage state.
            processed_rss = dict(prior_cursor.get("processed_rss") or {})
            for article in result.articles:
                if article.rss_sha256 is not None:
                    processed_rss.pop(article.external_id, None)
                    processed_rss[article.external_id] = article.rss_sha256
            for article in exhausted:
                fingerprint = article.rss_sha256 or article.content_sha256
                processed_rss.pop(article.external_id, None)
                processed_rss[article.external_id] = fingerprint
            articles_failed += len(pending) + len(exhausted)
            batch, dirty = build_news_batch(
                result,
                entity_rows=entity_rows,
                alias_rows=alias_rows,
                prior_cursor=prior_cursor,
                checked_at=now or utc_now(),
            )
            cursor_state = {
                **(batch.coverage.cursor_state or {}),
                "articles_read": fetch_bodies,
                "pending_articles": pending,
                "processed_rss": dict(list(processed_rss.items())[-_CURSOR_SEEN_LIMIT:]),
            }
            failed_count = len(pending) + len(exhausted)
            batch = replace(
                batch,
                coverage=replace(
                    batch.coverage,
                    cursor_state=cursor_state,
                    covered_through=prior_cov.get("covered_through")
                    if pending or exhausted
                    else batch.coverage.covered_through,
                    error_code=article_error.code if failed_count and article_error else None,
                    error_message=f"Could not process {failed_count} articles. {article_error}"
                    if failed_count and article_error
                    else None,
                ),
            )
            async with worker_db.begin() as conn:
                ingest_result = await ingestion.ingest_batch(conn, batch)
            if ingest_result.commit_seq is not None:
                changed_commits.append(ingest_result.commit_seq)
                dirty_entities.update(dirty)

    if dirty_entities and enqueue_brief is not None:
        await SourceRefresher(worker_db, enqueue_brief=enqueue_brief).enqueue_dirty(dirty_entities)

    return NewsCrawlSummary(
        feeds_checked=len(feeds),
        feeds_failed=feeds_failed,
        articles_seen=articles_seen,
        changed_commits=tuple(changed_commits),
        dirty_entities=tuple(sorted(dirty_entities)),
        articles_failed=articles_failed,
    )


async def run_periodic_bist_fetch(
    worker_db: AsyncEngine,
    *,
    enable_istfin: bool,
    enqueue_brief: EnqueueBrief | None = None,
    enqueue_refresh: EnqueueRefresh | None = None,
    refresher: SourceRefresher | None = None,
    now: datetime | None = None,
) -> PeriodicFetchSummary:
    """Refresh XU100 membership if due and schedule or run stale member fetches."""
    current = now or utc_now()
    coord = refresher or SourceRefresher(
        worker_db, enqueue_brief=enqueue_brief, enable_istfin=enable_istfin
    )
    roster_error = await coord.refresh_subject(
        "XIST:XU100",
        "index_roster",
        asyncio.get_running_loop().time() + 12,
        actor_kind="fetcher",
    )

    today = current.astimezone(bist.istanbul()).date()
    enabled_families = [
        family
        for family in _PERIODIC_FAMILIES
        if enable_istfin or SOURCE_PROVIDERS[family] != "istfin"
    ]
    async with worker_db.connect() as conn:
        members = await scans.resolve_active_members(conn, "XIST:XU100", today)
        member_keys = sorted(members)
        cov_rows: dict[tuple[str, str], dict[str, Any]] = {}
        if member_keys:
            rows = (
                await conn.execute(
                    sa.select(db.source_coverage).where(
                        db.source_coverage.c.subject_key.in_(member_keys),
                        db.source_coverage.c.data_family.in_(enabled_families),
                    )
                )
            ).mappings()
            for row in rows:
                if SOURCE_PROVIDERS.get(row["data_family"]) == row["provider"]:
                    cov_rows[(row["subject_key"], row["data_family"])] = dict(row)

    queued_by_family: dict[str, int] = {}
    stamp = current.astimezone(UTC).strftime("%Y%m%dT%H%M")
    for family in enabled_families:
        stale = [
            key
            for key in member_keys
            if is_refresh_due(family, cov_rows.get((key, family), {}), now=current).due
        ]
        queued_by_family[family] = len(stale)
        if not stale:
            continue
        if enqueue_refresh is not None:
            await enqueue_refresh(
                symbols=stale,
                data_family=family,
                dedup_key=f"periodic:{family}:{stamp}",
            )
        else:
            for key in stale:
                deadline = asyncio.get_running_loop().time() + BACKGROUND_REFRESH_TIMEOUT_S
                await coord.refresh_subject(key, family, deadline, actor_kind="fetcher")

    async with worker_db.begin() as conn:
        await IngestionService().ingest_batch(
            conn,
            IngestBatch(
                actor_kind="fetcher",
                summary="Periodic BIST fetch cycle",
                coverage=CoverageWindow(
                    provider="borsapy",
                    data_family="periodic_fetch",
                    subject_key="XIST:XU100",
                    covered_through=current,
                    cursor_state={
                        "active_members": len(member_keys),
                        "queued": queued_by_family,
                    },
                    error_code="wiki_roster_error" if roster_error else None,
                    error_message=roster_error,
                ),
                checked_at=current,
            ),
        )
    return PeriodicFetchSummary(
        active_members=len(member_keys),
        queued_by_family=queued_by_family,
        roster_error=roster_error,
    )
