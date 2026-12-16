# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Stage 3 RSS news crawler, Tier 1 deterministic linker, and periodic BIST fetcher."""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import re
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import httpx
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine

from trading_r1.contract.spec import ToolError
from trading_r1.saas.db import utc_now
from trading_r1.saas.wiki import adapters, query
from trading_r1.saas.wiki import models as db
from trading_r1.saas.wiki.freshness import is_coverage_fresh, is_refresh_due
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
    EnqueueRefresh,
    SourceRefresher,
)
from trading_r1.tools.data import bist
from trading_r1.tools.web.visit_fetch import (
    BlockedAddressError,
    FetchedPage,
    _PublicTransport,
    pin_public_fetches,
    quick_fetch,
)

_TRACKING_PARAMS = frozenset({"fbclid", "gclid", "mc_cid", "mc_eid", "ref", "src"})
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_KAP_URL_RE = re.compile(r"kap\.org\.tr/(?:tr|en)/Bildirim/(\d+)", re.IGNORECASE)
_KAP_REF_RE = re.compile(r"\bKAP(?:\s+Bildirim(?:i)?|\s+ID)?\s*[:#]?\s*(\d{5,})\b", re.IGNORECASE)
_TICKER_RE = re.compile(r"(?<![A-Z0-9])([A-Z]{4,5})(?![A-Z0-9])")
_EXCERPT_LIMIT = 800
_MAX_FEED_BYTES = 5 * 1024 * 1024
_DIGEST_VERSION = 3
_FOREKS_ARTICLE_PATH = "/haber/detay/"
_BODY_CONCURRENCY = 4
_BODY_ATTEMPTS = 3
_PENDING_BODIES_LIMIT = 50
_LOG = logging.getLogger(__name__)
# The provider key for RSS news feeds. It predates other feeds and stays for coverage rows.
_RSS_PROVIDER = "investing_rss"


_USER_AGENT = "QuaResearchWiki/1.0"
_PERIODIC_FAMILIES = ("daily_prices", "financial_statements", "kap_disclosures", "daily_ratios")
type BodyFetcher = Callable[[str], Awaitable[FetchedPage]]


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
    bodies_failed: int = 0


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


def _article_digest(title: str, excerpt: str | None, canonical_url: str) -> str:
    """Fingerprint what is stored, not the provider date string, so feeds agree on one revision."""
    return hashlib.sha256(
        json.dumps(
            [title, excerpt or "", canonical_url],
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()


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
    """Parse RSS 2.0, Atom or news sitemap XML into deduplicated ``NewsArticle`` items."""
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
    elif root.tag.rsplit("}", 1)[-1] == "urlset":
        for url_node in root:
            if url_node.tag.rsplit("}", 1)[-1] != "url":
                continue
            news = next(
                (child for child in url_node if child.tag.rsplit("}", 1)[-1] == "news"),
                None,
            )
            entries.append(
                (
                    _child_text(news, "title") if news is not None else None,
                    _child_text(url_node, "loc"),
                    _child_text(news, "publication_date") if news is not None else None,
                    None,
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
        digest = _article_digest(title, excerpt, canon)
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
    """Fetch one RSS, Atom or news sitemap feed using conditional HTTP headers when available."""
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


def _is_foreks_article(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.netloc.lower() in {"www.foreks.com", "foreks.com"} and parsed.path.startswith(
        _FOREKS_ARTICLE_PATH
    )


async def _default_body_fetcher(url: str) -> FetchedPage:
    with pin_public_fetches():
        return await quick_fetch(url)


async def _read_foreks_bodies(
    result: FeedFetchResult,
    *,
    known_excerpts: Mapping[str, str | None],
    pending: Mapping[str, int],
    fetch: BodyFetcher,
) -> tuple[FeedFetchResult, int, dict[str, int]]:
    """Fetch bodies for new Foreks links, then keep only the first 800 characters as the excerpt."""
    if result.not_modified:
        return result, 0, dict(pending)
    replacements: dict[str, NewsArticle] = {}
    for article in result.articles:
        excerpt = known_excerpts.get(article.external_id)
        if _is_foreks_article(article.url) and excerpt and excerpt != article.excerpt:
            digest = _article_digest(article.title, excerpt, article.url)
            replacements[article.canonical_url] = replace(
                article,
                excerpt=excerpt,
                revision_key=digest[:16],
                content_sha256=digest,
            )
    candidates = [
        article
        for article in result.articles
        if _is_foreks_article(article.url)
        and (article.external_id not in known_excerpts or article.url in pending)
    ]
    if not candidates:
        return _apply_bodies(result, replacements), 0, {}
    semaphore = asyncio.Semaphore(_BODY_CONCURRENCY)

    async def read(article: NewsArticle) -> FetchedPage:
        async with semaphore:
            return await fetch(article.url)

    pages = await asyncio.gather(*(read(article) for article in candidates), return_exceptions=True)
    failures: dict[str, tuple[datetime, int]] = {}
    failed = 0
    for article, page in zip(candidates, pages, strict=True):
        if isinstance(page, FetchedPage) and page.ok and page.text.strip():
            text = " ".join(page.text.split())
            excerpt = text[:_EXCERPT_LIMIT]
            digest = _article_digest(article.title, excerpt, article.canonical_url)
            replacements[article.canonical_url] = replace(
                article,
                body=text,
                excerpt=excerpt,
                revision_key=digest[:16],
                content_sha256=digest,
            )
            continue
        failed += 1
        attempts = int(pending.get(article.url, 0)) + 1
        if attempts < _BODY_ATTEMPTS:
            failures[article.url] = (article.published_at, attempts)
    pending_out = {
        url: attempts
        for url, (_, attempts) in sorted(
            failures.items(), key=lambda item: item[1][0], reverse=True
        )[:_PENDING_BODIES_LIMIT]
    }
    return _apply_bodies(result, replacements), failed, pending_out


def _apply_bodies(
    result: FeedFetchResult, replacements: Mapping[str, NewsArticle]
) -> FeedFetchResult:
    if not replacements:
        return result
    return replace(
        result,
        articles=tuple(
            replacements.get(article.canonical_url, article) for article in result.articles
        ),
    )


def _extract_kap_id(text: str) -> str | None:
    if match := _KAP_URL_RE.search(text):
        return match.group(1)
    if match := _KAP_REF_RE.search(text):
        return match.group(1)
    return None


def _build_entity_matcher(
    entity_rows: list[Mapping[str, Any]],
) -> tuple[dict[str, str], list[tuple[re.Pattern[str], str]]]:
    ticker_map: dict[str, str] = {}
    name_patterns: list[tuple[re.Pattern[str], str]] = []
    seen_names: set[tuple[str, str]] = set()

    def add_name(raw_name: str | None, canonical_key: str) -> None:
        norm = query.fold_tr(raw_name or "")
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
    folded = query.fold_tr(text)
    for pattern, key in name_patterns:
        if pattern.search(folded):
            matched.add(key)
    return tuple(sorted(matched))


def build_news_batch(
    result: FeedFetchResult,
    *,
    entity_rows: list[Mapping[str, Any]],
    prior_cursor: Mapping[str, Any] | None,
    bodies_pending: Mapping[str, int] | None = None,
    checked_at: datetime,
) -> IngestBatch:
    """Convert one fetched feed into a Tier 1 deterministic ``IngestBatch``."""
    ticker_map, name_patterns = _build_entity_matcher(entity_rows)
    revisions: list[SourceRevisionInput] = []
    events_by_key: dict[str, EventInput] = {}
    latest_pub: datetime | None = None

    for article in result.articles:
        if latest_pub is None or article.published_at > latest_pub:
            latest_pub = article.published_at
        text = f"{article.title} {article.body or article.excerpt or ''}"
        entity_keys = _match_entities(text, ticker_map, name_patterns)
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
            excerpt=article.excerpt,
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
                summary=article.excerpt or article.title,
                event_at=article.published_at,
                primary_filing_key=primary_key,
                event_id=event_id,
                entities=entities,
                sources=(source_link,),
                observed_at=checked_at,
            )

    cursor_state: dict[str, Any] = {"digest_version": _DIGEST_VERSION}
    if result.etag:
        cursor_state["etag"] = result.etag
    if result.last_modified:
        cursor_state["last_modified"] = result.last_modified
    if bodies_pending:
        cursor_state["bodies_pending"] = dict(bodies_pending)
    prior_pub = (prior_cursor or {}).get("last_published_at")
    if prior_pub:
        previous_pub = datetime.fromisoformat(str(prior_pub))
        latest_pub = max(latest_pub, previous_pub) if latest_pub is not None else previous_pub
    covered_through = latest_pub or checked_at
    if latest_pub is not None:
        cursor_state["last_published_at"] = latest_pub.isoformat()

    return IngestBatch(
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


async def crawl_news_feeds(
    worker_db: AsyncEngine,
    feeds: Collection[str],
    *,
    fetcher: Callable[[str, Mapping[str, Any] | None], Awaitable[FeedFetchResult]] | None = None,
    body_fetcher: BodyFetcher | None = None,
    now: datetime | None = None,
) -> NewsCrawlSummary:
    """Fetch and idempotently ingest headlines, excerpts and Foreks bodies from each RSS feed."""
    ingestion = IngestionService()
    changed_commits: list[int] = []
    feeds_failed = 0
    articles_seen = 0
    bodies_failed = 0
    seen_urls: set[str] = set()
    read_body = body_fetcher or _default_body_fetcher
    since = (now or utc_now()) - timedelta(days=7)

    async with worker_db.connect() as conn, conn.begin():
        entity_rows = [dict(r) for r in (await conn.execute(sa.select(db.entities))).mappings()]
        latest = (
            sa.select(
                db.source_revisions.c.external_id,
                db.source_revisions.c.excerpt,
                sa.func.row_number()
                .over(
                    partition_by=db.source_revisions.c.external_id,
                    order_by=(
                        db.source_revisions.c.observed_at.desc(),
                        db.source_revisions.c.commit_seq.desc(),
                    ),
                )
                .label("rank"),
            )
            .where(
                db.source_revisions.c.provider == _RSS_PROVIDER,
                db.source_revisions.c.source_kind == "news_article",
                db.source_revisions.c.observed_at >= since,
                db.source_revisions.c.url.ilike("%foreks.com%"),
            )
            .subquery()
        )
        known_excerpts = {
            row["external_id"]: row["excerpt"]
            for row in (
                await conn.execute(
                    sa.select(latest.c.external_id, latest.c.excerpt).where(latest.c.rank == 1)
                )
            ).mappings()
        }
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

    async with httpx.AsyncClient(
        transport=_PublicTransport(),
        timeout=15.0,
        follow_redirects=True,
        trust_env=False,
    ) as client:
        for feed_url in feeds:
            prior_cov = cov_rows.get(feed_url, {})
            prior_cursor = prior_cov.get("cursor_state") or {}
            try:
                # Skip conditional validators when upgrading old digests or retrying failed bodies.
                cursor = (
                    prior_cursor
                    if prior_cursor.get("digest_version") == _DIGEST_VERSION
                    and not prior_cursor.get("bodies_pending")
                    else None
                )
                if fetcher is not None:
                    result = await fetcher(feed_url, cursor)
                else:
                    result = await fetch_rss_feed(feed_url, client=client, cursor=cursor)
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

            result = replace(
                result,
                articles=tuple(
                    article for article in result.articles if article.canonical_url not in seen_urls
                ),
            )
            seen_urls.update(article.canonical_url for article in result.articles)
            result, failed, pending = await _read_foreks_bodies(
                result,
                known_excerpts=known_excerpts,
                pending=prior_cursor.get("bodies_pending") or {},
                fetch=read_body,
            )
            bodies_failed += failed
            articles_seen += len(result.articles)
            batch = build_news_batch(
                result,
                entity_rows=entity_rows,
                prior_cursor=prior_cursor,
                bodies_pending=pending,
                checked_at=now or utc_now(),
            )
            async with worker_db.begin() as conn:
                ingest_result = await ingestion.ingest_batch(conn, batch)
            if ingest_result.commit_seq is not None:
                changed_commits.append(ingest_result.commit_seq)

    if bodies_failed:
        _LOG.warning("wiki news body fetch failed for %d article(s)", bodies_failed)

    return NewsCrawlSummary(
        feeds_checked=len(feeds),
        feeds_failed=feeds_failed,
        articles_seen=articles_seen,
        changed_commits=tuple(changed_commits),
        bodies_failed=bodies_failed,
    )


async def _refresh_index_members(
    worker_db: AsyncEngine,
    *,
    index_key: str,
    now: datetime,
    fetch_index: Callable[[str], Awaitable[list[dict[str, Any]]]] | None = None,
) -> tuple[list[str], str | None]:
    async with worker_db.connect() as conn:
        members, cached = await query.read_cached_index_members(conn, index_key)
    if (
        cached is not None
        and members
        and is_coverage_fresh(
            "index_components",
            cached["fetched_at"],
            now=now,
            invalidated_at=cached.get("invalidated_at"),
        ).fresh
    ):
        return members, None
    try:
        rows = await (fetch_index or adapters.fetch_bist_index_components)(index_key)
    except Exception as exc:
        err = (
            str(exc)
            if isinstance(exc, ToolError)
            else f"Index refresh failed ({type(exc).__name__})."
        )
        return members, err
    entities = tuple(
        adapters.bist_entity(
            adapters.bist_key(row["symbol"]),
            name=row.get("name") if isinstance(row.get("name"), str) else None,
        )
        for row in rows
        if isinstance(row.get("symbol"), str)
    )
    async with worker_db.begin() as conn:
        await query.upsert_dataset_cache(
            conn,
            provider="borsapy",
            dataset="index_components",
            canonical_key=index_key,
            params={},
            payload={"rows": rows},
            as_of=now.astimezone(bist.istanbul()).date().isoformat(),
            fetched_at=now,
        )
        if entities:
            await IngestionService().ingest_batch(
                conn,
                IngestBatch(
                    actor_kind="fetcher",
                    summary=f"Index members for {index_key}",
                    coverage=CoverageWindow(
                        provider="borsapy",
                        data_family="index_components",
                        subject_key=index_key,
                    ),
                    entities=entities,
                    checked_at=now,
                ),
                update_coverage=False,
            )
    return sorted(entity.canonical_key for entity in entities), None


async def run_periodic_bist_fetch(
    worker_db: AsyncEngine,
    *,
    enable_istfin: bool,
    extra_symbols: Collection[str] = (),
    enqueue_refresh: EnqueueRefresh | None = None,
    refresher: SourceRefresher | None = None,
    fetch_index: Callable[[str], Awaitable[list[dict[str, Any]]]] | None = None,
    now: datetime | None = None,
) -> PeriodicFetchSummary:
    """Refresh stale sources for XU100 members and additional covered companies."""
    current = now or utc_now()
    coord = refresher or SourceRefresher(worker_db, enable_istfin=enable_istfin)
    member_keys, roster_error = await _refresh_index_members(
        worker_db, index_key="XIST:XU100", now=current, fetch_index=fetch_index
    )

    subjects = sorted(set(member_keys).union(map(adapters.bist_key, extra_symbols)))
    enabled_families = [
        family
        for family in _PERIODIC_FAMILIES
        if enable_istfin or SOURCE_PROVIDERS[family] != "istfin"
    ]
    async with worker_db.connect() as conn:
        cov_rows: dict[tuple[str, str], dict[str, Any]] = {}
        if subjects:
            rows = (
                await conn.execute(
                    sa.select(db.source_coverage).where(
                        db.source_coverage.c.subject_key.in_(subjects),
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
            for key in subjects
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

    return PeriodicFetchSummary(
        active_members=len(member_keys),
        queued_by_family=queued_by_family,
        roster_error=roster_error,
    )
