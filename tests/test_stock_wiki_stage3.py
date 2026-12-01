# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import unittest
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID

import httpx
import sqlalchemy as sa
from dbos import DBOS, DBOSClient

from tests.saas_pg_helpers import provision_test_workspace, setup_test_postgres
from trading_r1.contract.spec import ToolError
from trading_r1.providers import ModelProfile
from trading_r1.providers.base import AssistantTurn
from trading_r1.providers.usage import _estimate_input_tokens, record
from trading_r1.saas.app import create_hosted_app
from trading_r1.saas.config import DEFAULT_WIKI_NEWS_FEEDS, HostedConfig
from trading_r1.saas.db import create_hosted_async_engine, normalize_sqlalchemy_url, utc_now
from trading_r1.saas.wiki import adapters, jobs, models, query
from trading_r1.saas.wiki.briefs import BriefResult
from trading_r1.saas.wiki.clustering import EventClusterer, _messages
from trading_r1.saas.wiki.crawler import (
    FeedFetchResult,
    NewsCrawlSummary,
    canonicalize_url,
    crawl_news_feeds,
    fetch_rss_feed,
    parse_rss_feed,
    run_periodic_bist_fetch,
)
from trading_r1.saas.wiki.freshness import is_coverage_fresh
from trading_r1.saas.wiki.ingestion import EntityInput, IngestBatch, IngestionService
from trading_r1.saas.worker import start_worker_async, stop_worker_async
from trading_r1.tools.web.visit_fetch import FetchedPage

RSS_FIXTURE = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Investing.com Turkiye Haberler</title>
    <item>
      <title>THYAO yeni filo siparisi acikladi</title>
      <link>https://tr.investing.com/news/stock-market-news/thyao-siparis-101?utm_source=rss&amp;fbclid=abc</link>
      <pubDate>Fri, 28 Nov 2026 09:30:00 GMT</pubDate>
      <description>&lt;p&gt;Turk Hava Yollari &lt;strong&gt;THYAO&lt;/strong&gt;
        yeni genis govde siparisi verdi.&lt;/p&gt;</description>
    </item>
    <item>
      <title>Sektorel gelisme</title>
      <link>https://tr.investing.com/news/economy/kap-900123-102</link>
      <pubDate>Fri, 28 Nov 2026 09:45:00 GMT</pubDate>
      <description>Ayrintilar https://www.kap.org.tr/tr/Bildirim/900123
        adresinde yayimlandi.</description>
    </item>
  </channel>
</rss>
"""


class WikiStage3UnitTests(unittest.IsolatedAsyncioTestCase):
    async def test_scheduled_news_crawl_uses_the_live_feed_clock(self):
        config = HostedConfig(database_url="postgresql://test", wiki_news_tier2_enabled=False)
        db = Mock(dispose=AsyncMock())
        scheduled_at = datetime(2026, 11, 30, tzinfo=UTC)
        with (
            patch.object(jobs.DBOS, "step", return_value=lambda fn: fn),
            patch.object(jobs.DBOS, "workflow", return_value=lambda fn: fn),
            patch.object(jobs, "create_hosted_async_engine", return_value=db),
            patch.object(
                jobs,
                "crawl_news_feeds",
                return_value=NewsCrawlSummary(
                    feeds_checked=1, feeds_failed=0, articles_seen=1, changed_commits=(19,)
                ),
            ) as crawl,
        ):
            news_workflow, _ = jobs.register_crawl_workflows(config)
            self.assertEqual(await asyncio.to_thread(news_workflow, scheduled_at, None), 1)

        self.assertIsNone(crawl.await_args.kwargs.get("now"))

    async def test_background_workflow_passes_a_sixty_second_deadline(self):
        registered = {}

        def register(**options):
            def decorate(function):
                registered[options["name"]] = function
                return function

            return decorate

        sources = Mock(refresh_subject=AsyncMock(return_value=None), enqueue_dirty=AsyncMock())
        database = Mock(dispose=AsyncMock())
        with (
            patch.object(jobs.DBOS, "step", side_effect=register),
            patch.object(jobs.DBOS, "workflow", side_effect=register),
            patch.object(jobs, "create_hosted_async_engine", return_value=database),
            patch.object(jobs, "SourceRefresher", return_value=sources),
        ):
            jobs.register_refresh_workflow(HostedConfig(database_url="postgresql://test"))
            before = asyncio.get_running_loop().time()
            count = await registered["qua_wiki_refresh_sources"](
                ["XIST:TEST"], "financial_statements"
            )
            after = asyncio.get_running_loop().time()
        self.assertEqual(count, 1)
        deadline = sources.refresh_subject.await_args.args[2]
        self.assertGreaterEqual(deadline, before + 60)
        self.assertLessEqual(deadline, after + 60)
        sources.enqueue_dirty.assert_awaited_once_with({"XIST:TEST"})
        database.dispose.assert_awaited_once()

        failing_sources = Mock(
            refresh_subject=AsyncMock(side_effect=RuntimeError("boom")),
            enqueue_dirty=AsyncMock(),
        )
        failing_db = Mock(dispose=AsyncMock())
        with (
            patch.object(jobs.DBOS, "step", side_effect=register),
            patch.object(jobs.DBOS, "workflow", side_effect=register),
            patch.object(jobs, "create_hosted_async_engine", return_value=failing_db),
            patch.object(jobs, "SourceRefresher", return_value=failing_sources),
        ):
            jobs.register_refresh_workflow(HostedConfig(database_url="postgresql://test"))
            with self.assertRaisesRegex(RuntimeError, "boom"):
                await registered["qua_wiki_refresh_sources"](["XIST:TEST"], "financial_statements")
        failing_sources.enqueue_dirty.assert_not_awaited()
        failing_db.dispose.assert_awaited_once()

    async def test_clustering_retries_truncation_with_a_larger_output_allowance(self):
        profile = ModelProfile(name="gpt", model="test-model", context_window=128_000)
        estimated_input = _estimate_input_tokens(_messages({}), None)
        reported_input = estimated_input + 7_000

        async def generate(_messages, *, max_tokens):
            if max_tokens == 1200:
                record(profile.name, reported_input, max_tokens)
                return AssistantTurn(finish_reason="length")
            record(profile.name, reported_input, 20)
            return AssistantTurn(content='{"clusters": [], "entity_links": []}')

        provider = Mock(generate=AsyncMock(side_effect=generate))
        clusterer = EventClusterer(AsyncMock(), platform_daily_token_budget=100_000)
        with (
            patch("trading_r1.saas.wiki.clustering.get_profile", return_value=profile),
            patch("trading_r1.saas.wiki.clustering.provider_for", return_value=provider),
            patch(
                "trading_r1.saas.wiki.clustering.reserve_platform_tokens", return_value=True
            ) as reserve,
            patch("trading_r1.saas.wiki.clustering.settle_platform_tokens") as settle,
        ):
            response, _ = await clusterer._classify({})
        self.assertEqual(response, {"clusters": [], "entity_links": []})
        self.assertEqual(
            [call.kwargs["max_tokens"] for call in provider.generate.await_args_list], [1200, 4800]
        )
        first_reservation, retry_reservation = [call.args[2] for call in reserve.await_args_list]
        self.assertGreater(first_reservation, estimated_input + 1200)
        self.assertEqual(retry_reservation, reported_input + 4800)
        self.assertEqual(
            [call.args[2:] for call in settle.await_args_list],
            [(first_reservation, reported_input + 1200), (retry_reservation, reported_input + 20)],
        )

    async def test_clustering_respects_the_daily_budget_at_retry(self):
        profile = ModelProfile(name="gpt", model="test-model")
        provider = Mock(generate=AsyncMock(return_value=AssistantTurn(finish_reason="length")))
        candidate = {"id": "fixture", "title": "Headline", "summary": "", "event_at": None}
        clusterer = EventClusterer(AsyncMock(), platform_daily_token_budget=100_000)
        with (
            patch.object(clusterer, "_load_batch", return_value=({}, [candidate], [], [])),
            patch.object(clusterer, "_publish") as publish,
            patch("trading_r1.saas.wiki.clustering.get_profile", return_value=profile),
            patch("trading_r1.saas.wiki.clustering.provider_for", return_value=provider),
            patch(
                "trading_r1.saas.wiki.clustering.reserve_platform_tokens", side_effect=[True, False]
            ),
            patch("trading_r1.saas.wiki.clustering.settle_platform_tokens") as settle,
        ):
            result = await clusterer.cluster_recent()
        self.assertEqual(result.status, "budget_exhausted")
        provider.generate.assert_awaited_once()
        settle.assert_awaited_once()
        publish.assert_not_awaited()

    def test_config_defaults_and_env_overrides(self) -> None:
        cfg = HostedConfig.from_env({})
        self.assertFalse(cfg.wiki_crawl_enabled)
        self.assertTrue(cfg.wiki_news_tier2_enabled)
        self.assertEqual(cfg.wiki_news_feeds, DEFAULT_WIKI_NEWS_FEEDS)
        self.assertEqual(
            cfg.wiki_news_feeds,
            (
                "https://tr.investing.com/rss/news_1067.rss",
                "https://tr.investing.com/rss/news_14.rss",
                "https://tr.investing.com/rss/news_289.rss",
                "https://tr.investing.com/rss/news_12.rss",
                "https://tr.investing.com/rss/news_11.rss",
            ),
        )

        custom = HostedConfig.from_env(
            {
                "QUA_SAAS_WIKI_CRAWL_ENABLED": "true",
                "QUA_SAAS_WIKI_NEWS_TIER2_ENABLED": "false",
                "QUA_SAAS_WIKI_NEWS_FEEDS": "https://a.test/1.rss, https://b.test/2.rss",
                "QUA_SAAS_WIKI_NEWS_POLL_CRON": "*/5 * * * *",
                "QUA_SAAS_WIKI_PERIODIC_FETCH_CRON": "0 19 * * 1-5",
            }
        )
        self.assertTrue(custom.wiki_crawl_enabled)
        self.assertFalse(custom.wiki_news_tier2_enabled)
        self.assertEqual(custom.wiki_news_feeds, ("https://a.test/1.rss", "https://b.test/2.rss"))
        self.assertEqual(custom.wiki_news_poll_cron, "*/5 * * * *")
        self.assertEqual(custom.wiki_periodic_fetch_cron, "0 19 * * 1-5")

    def test_parse_rss_strips_html_tracking_and_detects_silent_edits(self) -> None:
        now = datetime(2026, 11, 28, 10, 0, tzinfo=UTC)
        articles = parse_rss_feed(RSS_FIXTURE, feed_url=DEFAULT_WIKI_NEWS_FEEDS[0], fetched_at=now)
        self.assertEqual(len(articles), 2)
        first = articles[0]
        self.assertEqual(
            first.canonical_url,
            "https://tr.investing.com/news/stock-market-news/thyao-siparis-101",
        )
        self.assertEqual(
            canonicalize_url(first.url + "?utm_medium=social&gclid=xyz"),
            first.canonical_url,
        )
        self.assertEqual(
            first.excerpt,
            "Turk Hava Yollari THYAO yeni genis govde siparisi verdi.",
        )

        edited_xml = RSS_FIXTURE.replace(
            "THYAO yeni filo siparisi acikladi",
            "THYAO guncellenmis filo siparisi acikladi",
        )
        edited = parse_rss_feed(edited_xml, feed_url=DEFAULT_WIKI_NEWS_FEEDS[0], fetched_at=now)
        self.assertEqual(edited[0].external_id, first.external_id)
        self.assertNotEqual(edited[0].revision_key, first.revision_key)

        with self.assertRaisesRegex(ToolError, "Malformed RSS") as err:
            parse_rss_feed(
                "<not-xml", feed_url="https://tr.investing.com/rss/bad.rss", fetched_at=now
            )
        self.assertEqual(err.exception.code, "wiki_feed_fetch_failed")

    def test_parse_news_sitemap_reads_titles_dates_and_duplicate_locs(self) -> None:
        now = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
        xml = """<?xml version="1.0" encoding="UTF-8"?>
        <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"
                xmlns:news="http://www.google.com/schemas/sitemap-news/0.9"
                xmlns:image="http://www.google.com/schemas/sitemap-image/1.1">
          <url>
            <loc>https://www.foreks.com/haber/detay/abc/AA/tr/wire-haber-01-12-26/</loc>
            <news:news>
              <news:publication><news:name>ForInvest</news:name></news:publication>
              <news:publication_date>2026-11-30T21:47:44+00:00</news:publication_date>
              <news:title>AA kaynakli haber</news:title>
            </news:news>
            <image:image><image:loc>https://news-files.foreks.com/images/x.jpeg</image:loc></image:image>
          </url>
          <url>
            <loc>https://www.foreks.com/haber/detay/def/AA/tr/diger-haber-01-12-26/</loc>
            <news:news>
              <news:publication_date></news:publication_date>
              <news:title>Diger haber</news:title>
            </news:news>
          </url>
          <url>
            <loc>https://www.foreks.com/haber/detay/abc/AA/tr/wire-haber-01-12-26/</loc>
            <news:news><news:title>Tekrar</news:title></news:news>
          </url>
        </urlset>"""
        articles = parse_rss_feed(
            xml, feed_url="https://www.foreks.com/sitemap-news.xml", fetched_at=now
        )

        self.assertEqual(
            [article.title for article in articles], ["AA kaynakli haber", "Diger haber"]
        )
        self.assertEqual(articles[0].published_at, datetime(2026, 11, 30, 21, 47, 44, tzinfo=UTC))
        self.assertEqual(articles[1].published_at, now)
        self.assertTrue(all(article.excerpt is None for article in articles))
        self.assertEqual(
            articles[0].canonical_url,
            "https://www.foreks.com/haber/detay/abc/AA/tr/wire-haber-01-12-26",
        )

    def test_rss_fingerprint_ignores_provider_dates_and_the_fetch_time(self) -> None:
        now = datetime(2026, 11, 28, 10, 0, tzinfo=UTC)
        feed = DEFAULT_WIKI_NEWS_FEEDS[0]
        xml = """<rss><channel><item><title>Development</title>
          <link>https://news.test/development</link></item></channel></rss>"""
        first = parse_rss_feed(xml, feed_url=feed, fetched_at=now)[0]
        later = parse_rss_feed(xml, feed_url=feed, fetched_at=now + timedelta(minutes=15))[0]
        self.assertEqual(first.content_sha256, later.content_sha256)
        dated = xml.replace("</item>", "<pubDate>Fri, 28 Nov 2026 09:30:00 GMT</pubDate></item>")
        updated = parse_rss_feed(dated, feed_url=feed, fetched_at=now)[0]
        self.assertEqual(first.content_sha256, updated.content_sha256)
        edited = xml.replace("Development", "Updated development")
        changed = parse_rss_feed(edited, feed_url=feed, fetched_at=now)[0]
        self.assertNotEqual(first.content_sha256, changed.content_sha256)

    async def test_fetch_rss_feed_uses_conditional_headers_and_handles_304_and_errors(self) -> None:
        seen_headers: list[dict[str, str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_headers.append(dict(request.headers))
            if request.url.path.endswith("304.rss"):
                return httpx.Response(304, headers={"ETag": '"v2"'})
            if request.url.path.endswith("503.rss"):
                return httpx.Response(503, text="Service unavailable")
            return httpx.Response(200, text=RSS_FIXTURE, headers={"ETag": '"v1"'})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            ok = await fetch_rss_feed("https://feed.test/ok.rss", client=client)
            self.assertFalse(ok.not_modified)
            self.assertEqual(ok.etag, '"v1"')
            self.assertEqual(len(ok.articles), 2)

            cached = await fetch_rss_feed(
                "https://feed.test/304.rss",
                client=client,
                cursor={"etag": '"v1"', "last_modified": "Fri, 28 Nov 2026 09:00:00 GMT"},
            )
            self.assertTrue(cached.not_modified)
            self.assertEqual(cached.articles, ())
            self.assertEqual(seen_headers[-1]["if-none-match"], '"v1"')
            self.assertEqual(seen_headers[-1]["if-modified-since"], "Fri, 28 Nov 2026 09:00:00 GMT")

            with self.assertRaisesRegex(ToolError, "HTTP 503") as err:
                await fetch_rss_feed("https://feed.test/503.rss", client=client)
            self.assertEqual(err.exception.code, "wiki_feed_fetch_failed")

    def test_news_feed_freshness_cadence(self) -> None:
        now = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
        self.assertTrue(is_coverage_fresh("news_feed", now - timedelta(minutes=10), now=now).fresh)
        self.assertFalse(is_coverage_fresh("news_feed", now - timedelta(minutes=16), now=now).fresh)


class WikiStage3PostgresTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._admin_url, cls._api_url, cls._worker_url = setup_test_postgres(cls)

    def setUp(self) -> None:
        self.api = create_hosted_async_engine(self._api_url, pool_size=1, max_overflow=0)
        self.worker = create_hosted_async_engine(self._worker_url, pool_size=1, max_overflow=0)
        self.addAsyncCleanup(self.api.dispose)
        self.addAsyncCleanup(self.worker.dispose)
        self.ingestion = IngestionService()
        self.now = utc_now()

    async def _reset_news_tables(self) -> None:
        async with self.worker.begin() as conn:
            await conn.execute(models.event_sources.delete())
            await conn.execute(models.event_entities.delete())
            await conn.execute(models.events.delete())
            await conn.execute(models.brief_section_state.delete())
            await conn.execute(models.brief_sections.delete())
            await conn.execute(models.observations.delete())
            await conn.execute(models.universe_memberships.delete())
            await conn.execute(models.source_coverage.delete())
            await conn.execute(models.platform_llm_usage.delete())
            await conn.execute(models.source_revisions.delete())

    async def _seed_entities(self) -> tuple[str, str]:
        thyao = "XIST:THYAO"
        macro = "MACRO:TR_CPI"
        async with self.worker.begin() as conn:
            await self.ingestion.ingest_batch(
                conn,
                IngestBatch(
                    actor_kind="backfill",
                    summary="Seed test entities",
                    coverage=adapters.CoverageWindow(
                        provider="seed", data_family="entities", subject_key="global:seed"
                    ),
                    entities=(
                        EntityInput(
                            canonical_key=thyao,
                            entity_kind="company",
                            exchange="XIST",
                            ticker="THYAO",
                            name="Turk Hava Yollari",
                            currency="TRY",
                            sector="Transportation",
                            aliases=(("name_norm", "turk hava yollari"),),
                        ),
                        EntityInput(
                            canonical_key=macro,
                            entity_kind="macro_topic",
                            name="Turkiye Enflasyon TUFE",
                        ),
                    ),
                    checked_at=self.now,
                ),
                update_coverage=False,
            )
        return thyao, macro

    def _provision(self, name: str) -> tuple[UUID, UUID, str]:
        return provision_test_workspace(self._admin_url, "wiki-stage3", name)

    async def test_crawl_replaces_legacy_article_cursor_and_only_requests_the_feed(self) -> None:
        await self._reset_news_tables()
        thyao, _ = await self._seed_entities()
        feed = "https://news.test/feed"
        article = "https://news.test/development"
        excerpt = "THYAO announced a fleet order."
        xml = f"""<rss><channel><item>
          <title>Company development</title>
          <link>{article}</link>
          <pubDate>Fri, 28 Nov 2026 09:30:00 GMT</pubDate>
          <description>{excerpt}</description>
        </item></channel></rss>"""
        async with self.worker.begin() as conn:
            await conn.execute(
                models.source_coverage.insert().values(
                    provider="investing_rss",
                    data_family="news_feed",
                    subject_key=feed,
                    last_checked_at=self.now,
                    status="partial",
                    error_code="wiki_article_fetch_failed",
                    cursor_state={
                        "etag": '"legacy"',
                        "articles_read": True,
                        "pending_articles": [{"canonical_url": article}],
                        "processed_rss": {"old_article": "fingerprint"},
                    },
                )
            )

        requests = []

        def respond(request):
            self.assertEqual(str(request.url), feed)
            requests.append(request.headers.get("If-None-Match"))
            if requests[-1] == '"current"':
                return httpx.Response(304)
            return httpx.Response(200, text=xml, headers={"etag": '"current"'})

        with patch(
            "trading_r1.saas.wiki.crawler._PublicTransport",
            return_value=httpx.MockTransport(respond),
        ):
            first = await crawl_news_feeds(self.worker, (feed,))
            replay = await crawl_news_feeds(self.worker, (feed,))

        self.assertEqual(requests, [None, '"current"'])
        self.assertEqual(first.articles_seen, 1)
        self.assertEqual(first.dirty_entities, (thyao,))
        self.assertEqual(replay.changed_commits, ())
        async with self.worker.connect() as conn:
            source = (await conn.execute(sa.select(models.source_revisions))).mappings().one()
            event = (await conn.execute(sa.select(models.events))).mappings().one()
            coverage = (
                (
                    await conn.execute(
                        sa.select(models.source_coverage).where(
                            models.source_coverage.c.subject_key == feed
                        )
                    )
                )
                .mappings()
                .one()
            )
        self.assertEqual(source["url"], article)
        self.assertEqual(source["excerpt"], excerpt)
        self.assertIsNone(source["raw_payload"])
        self.assertEqual(event["summary"], excerpt)
        self.assertEqual(coverage["status"], "ok")
        self.assertIsNone(coverage["error_code"])
        self.assertEqual(
            set(coverage["cursor_state"]), {"digest_version", "etag", "last_published_at"}
        )

    def _foreks_feed(self, *links: str) -> str:
        items = "".join(
            "<item><title>Foreks gelismesi</title>"
            f"<link>{link}</link>"
            "<pubDate>Mon, 30 Nov 2026 21:47:44 GMT</pubDate>"
            "<description>Ozet metni.</description></item>"
            for link in links
        )
        return f"<rss><channel>{items}</channel></rss>"

    async def test_foreks_body_links_entities_and_kap_ids(self) -> None:
        await self._reset_news_tables()
        thyao, _ = await self._seed_entities()
        feed = "https://www.foreks.com/rss"
        article = (
            "https://www.foreks.com/haber/detay/"
            "6b0def0095131d72027e65dd/PICNEWS/tr/test-haber-01-12-26/"
        )
        body = (
            "Turk Hava Yollari THYAO yeni bir siparis duyurdu. "
            "Ayrintilar https://www.kap.org.tr/tr/Bildirim/900123 adresinde. "
            + "Uzun govde metni. "
            * 40
        )
        fetched: list[str] = []

        async def body_fetcher(url: str) -> FetchedPage:
            fetched.append(url)
            return FetchedPage(url=url, text=body, ok=True)

        summary = await crawl_news_feeds(
            self.worker,
            (feed,),
            fetcher=AsyncMock(
                return_value=FeedFetchResult(
                    feed_url=feed,
                    articles=tuple(
                        parse_rss_feed(
                            self._foreks_feed(article), feed_url=feed, fetched_at=self.now
                        )
                    ),
                )
            ),
            body_fetcher=body_fetcher,
            now=self.now,
        )

        self.assertEqual(fetched, [canonicalize_url(article)])
        self.assertEqual(summary.bodies_failed, 0)
        async with self.worker.connect() as conn:
            source = (await conn.execute(sa.select(models.source_revisions))).mappings().one()
            event = (await conn.execute(sa.select(models.events))).mappings().one()
            linked = set(
                (
                    await conn.execute(
                        sa.select(models.entities.c.canonical_key)
                        .join(
                            models.event_entities,
                            models.event_entities.c.entity_id == models.entities.c.id,
                        )
                        .where(models.event_entities.c.event_id == event["id"])
                    )
                ).scalars()
            )
        self.assertEqual(source["excerpt"], " ".join(body.split())[:500])
        self.assertEqual(source["retention_mode"], "metadata_excerpt")
        self.assertIsNone(source["raw_payload"])
        self.assertIn(thyao, linked)
        self.assertEqual(event["primary_filing_key"], "kap:900123")

    async def test_foreks_bodies_are_fetched_once_and_keep_the_body_excerpt(self) -> None:
        await self._reset_news_tables()
        await self._seed_entities()
        feed = "https://www.foreks.com/rss"
        article = "https://www.foreks.com/haber/detay/abc/FRKS/tr/haber-01-12-26/"
        calendar = "https://www.foreks.com/haberler/ekonomik-takvim/detay/abc/"
        external = "https://tr.investing.com/news/other"
        body = "Sirket ayrintisi. " * 40
        fetched: list[str] = []

        async def body_fetcher(url: str) -> FetchedPage:
            fetched.append(url)
            return FetchedPage(url=url, text=body, ok=True)

        def feed_result() -> FeedFetchResult:
            return FeedFetchResult(
                feed_url=feed,
                articles=tuple(
                    parse_rss_feed(
                        self._foreks_feed(article, calendar, external),
                        feed_url=feed,
                        fetched_at=self.now,
                    )
                ),
            )

        first = await crawl_news_feeds(
            self.worker,
            (feed,),
            fetcher=AsyncMock(return_value=feed_result()),
            body_fetcher=body_fetcher,
            now=self.now,
        )
        replay = await crawl_news_feeds(
            self.worker,
            (feed,),
            fetcher=AsyncMock(return_value=feed_result()),
            body_fetcher=body_fetcher,
            now=self.now,
        )

        self.assertEqual(fetched, [canonicalize_url(article)])
        self.assertEqual(len(first.changed_commits), 1)
        self.assertEqual(replay.changed_commits, ())
        async with self.worker.connect() as conn:
            sources = (await conn.execute(sa.select(models.source_revisions))).mappings().all()
        self.assertEqual(len(sources), 3)
        stored = next(row for row in sources if row["url"] == canonicalize_url(article))
        self.assertEqual(stored["excerpt"], " ".join(body.split())[:500])

    async def test_rss_and_sitemap_ingest_a_shared_url_once(self) -> None:
        await self._reset_news_tables()
        await self._seed_entities()
        rss_feed = "https://www.foreks.com/rss"
        sitemap_feed = "https://www.foreks.com/sitemap-news.xml"
        shared = "https://www.foreks.com/haber/detay/abc/FRKS/tr/shared-01-12-26/"
        wire = "https://www.foreks.com/haber/detay/def/AA/tr/wire-01-12-26/"
        rss_xml = f"""<rss><channel><item>
          <title>Shared story</title><link>{shared}</link>
          <pubDate>Mon, 30 Nov 2026 21:47:44 GMT</pubDate>
          <description>Shared summary.</description>
        </item></channel></rss>"""
        sitemap_xml = f"""<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"
          xmlns:news="http://www.google.com/schemas/sitemap-news/0.9">
          <url><loc>{shared}</loc><news:news>
            <news:publication_date>2026-11-30T21:47:44+00:00</news:publication_date>
            <news:title>Shared story</news:title>
          </news:news></url>
          <url><loc>{wire}</loc><news:news>
            <news:publication_date>2026-11-30T22:00:00+00:00</news:publication_date>
            <news:title>Wire story</news:title>
          </news:news></url>
        </urlset>"""
        fetched: list[str] = []

        async def body_fetcher(url: str) -> FetchedPage:
            fetched.append(url)
            return FetchedPage(url=url, text="THYAO govdesi", ok=True)

        async def fetcher(feed_url: str, _cursor) -> FeedFetchResult:
            xml = rss_xml if feed_url == rss_feed else sitemap_xml
            return FeedFetchResult(
                feed_url=feed_url,
                articles=tuple(parse_rss_feed(xml, feed_url=feed_url, fetched_at=self.now)),
            )

        summary = await crawl_news_feeds(
            self.worker,
            (rss_feed, sitemap_feed),
            fetcher=fetcher,
            body_fetcher=body_fetcher,
            now=self.now,
        )

        self.assertEqual(summary.articles_seen, 2)
        self.assertEqual(
            sorted(fetched),
            sorted([canonicalize_url(shared), canonicalize_url(wire)]),
        )
        async with self.worker.connect() as conn:
            urls = list((await conn.execute(sa.select(models.source_revisions.c.url))).scalars())
        self.assertEqual(len(urls), 2)
        self.assertEqual(urls.count(canonicalize_url(shared)), 1)
        self.assertIn(canonicalize_url(wire), urls)

    async def test_failed_foreks_body_keeps_the_feed_excerpt_and_retries(self) -> None:
        await self._reset_news_tables()
        thyao, _ = await self._seed_entities()
        feed = "https://www.foreks.com/rss"
        article = "https://www.foreks.com/haber/detay/abc/FRKS/tr/haber-02-12-26/"
        body = "Turk Hava Yollari THYAO govdesi. " * 40
        pages = [
            FetchedPage(url=canonicalize_url(article), text="", ok=False, error="timeout"),
            FetchedPage(url=canonicalize_url(article), text=body, ok=True),
        ]

        async def body_fetcher(_url: str) -> FetchedPage:
            return pages.pop(0)

        def feed_result() -> FeedFetchResult:
            return FeedFetchResult(
                feed_url=feed,
                articles=tuple(
                    parse_rss_feed(self._foreks_feed(article), feed_url=feed, fetched_at=self.now)
                ),
                etag='"foreks-v1"',
            )

        failed_crawl = await crawl_news_feeds(
            self.worker,
            (feed,),
            fetcher=AsyncMock(return_value=feed_result()),
            body_fetcher=body_fetcher,
            now=self.now,
        )
        self.assertEqual(failed_crawl.bodies_failed, 1)
        async with self.worker.connect() as conn:
            source = (await conn.execute(sa.select(models.source_revisions))).mappings().one()
            coverage = (
                (
                    await conn.execute(
                        sa.select(models.source_coverage).where(
                            models.source_coverage.c.subject_key == feed
                        )
                    )
                )
                .mappings()
                .one()
            )
        self.assertEqual(source["excerpt"], "Ozet metni.")
        self.assertEqual(coverage["cursor_state"]["bodies_pending"], {canonicalize_url(article): 1})

        # A 304 response must not drop pending body retries, and pending retries skip validators.
        not_modified_fetcher = AsyncMock(
            return_value=FeedFetchResult(feed_url=feed, not_modified=True, etag='"foreks-v1"')
        )
        await crawl_news_feeds(
            self.worker,
            (feed,),
            fetcher=not_modified_fetcher,
            body_fetcher=body_fetcher,
            now=self.now,
        )
        not_modified_fetcher.assert_awaited_once_with(feed, None)
        async with self.worker.connect() as conn:
            coverage = (
                (
                    await conn.execute(
                        sa.select(models.source_coverage).where(
                            models.source_coverage.c.subject_key == feed
                        )
                    )
                )
                .mappings()
                .one()
            )
        self.assertEqual(coverage["cursor_state"]["bodies_pending"], {canonicalize_url(article): 1})

        retry_fetcher = AsyncMock(return_value=feed_result())
        retried = await crawl_news_feeds(
            self.worker,
            (feed,),
            fetcher=retry_fetcher,
            body_fetcher=body_fetcher,
            now=self.now,
        )
        retry_fetcher.assert_awaited_once_with(feed, None)
        self.assertEqual(retried.bodies_failed, 0)
        async with self.worker.connect() as conn:
            sources = (await conn.execute(sa.select(models.source_revisions))).mappings().all()
            coverage = (
                (
                    await conn.execute(
                        sa.select(models.source_coverage).where(
                            models.source_coverage.c.subject_key == feed
                        )
                    )
                )
                .mappings()
                .one()
            )
            linked = set(
                (
                    await conn.execute(
                        sa.select(models.entities.c.canonical_key).join(
                            models.event_entities,
                            models.event_entities.c.entity_id == models.entities.c.id,
                        )
                    )
                ).scalars()
            )
        self.assertEqual(len(sources), 2)
        self.assertEqual(
            max(sources, key=lambda row: row["commit_seq"])["excerpt"],
            " ".join(body.split())[:500],
        )
        self.assertNotIn("bodies_pending", coverage["cursor_state"])
        self.assertIn(thyao, linked)

    async def test_news_crawler_replay_idempotency_and_partial_feed_failures(self) -> None:
        await self._reset_news_tables()
        thyao, _ = await self._seed_entities()
        feed_a = "https://tr.investing.com/rss/news_1067.rss"
        feed_b = "https://tr.investing.com/rss/news_14.rss"
        feed_bad = "https://tr.investing.com/rss/news_11.rss"

        shared_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel>
          <item>
            <title>THYAO yolcu sayisi artti</title>
            <link>https://tr.investing.com/news/thyao-yolcu-55?utm_source=feed_b</link>
            <pubDate>Fri, 28 Nov 2026 09:00:00 GMT</pubDate>
            <description>Turk Hava Yollari kasim ayinda rekor kirdi.</description>
          </item>
        </channel></rss>"""

        async def fetcher(url: str, cursor):
            if url == feed_bad:
                raise ToolError("HTTP 502 from upstream feed.", code="wiki_feed_fetch_failed")
            if url == feed_a and cursor and cursor.get("etag") == '"e1"':
                return FeedFetchResult(feed_url=url, articles=(), not_modified=True, etag='"e1"')
            articles = parse_rss_feed(
                RSS_FIXTURE if url == feed_a else shared_xml,
                feed_url=url,
                fetched_at=self.now,
            )
            return FeedFetchResult(
                feed_url=url,
                articles=tuple(articles),
                etag='"e1"' if url == feed_a else '"e2"',
            )

        summary1 = await crawl_news_feeds(
            self.worker,
            (feed_a, feed_b, feed_bad),
            fetcher=fetcher,
            now=self.now,
        )
        self.assertEqual(summary1.feeds_checked, 3)
        self.assertEqual(summary1.feeds_failed, 1)
        self.assertEqual(summary1.articles_seen, 3)
        self.assertEqual(len(summary1.changed_commits), 2)
        self.assertIn(thyao, summary1.dirty_entities)

        async with self.worker.connect() as conn:
            revs = (await conn.execute(sa.select(models.source_revisions))).mappings().all()
            obs_count = await conn.scalar(
                sa.select(sa.func.count()).select_from(models.observations)
            )
            covs = {
                row["subject_key"]: dict(row)
                for row in (await conn.execute(sa.select(models.source_coverage))).mappings()
            }
        self.assertEqual(len(revs), 3)
        self.assertTrue(all(r["retention_mode"] == "metadata_excerpt" for r in revs))
        self.assertTrue(all(r["raw_payload"] is None for r in revs))
        self.assertEqual(obs_count, 0)
        self.assertEqual(covs[feed_a]["status"], "ok")
        self.assertEqual(covs[feed_a]["cursor_state"]["etag"], '"e1"')
        self.assertEqual(covs[feed_bad]["status"], "error")
        self.assertEqual(covs[feed_bad]["error_code"], "wiki_feed_fetch_failed")

        later = self.now + timedelta(minutes=16)

        async def replay_fetcher(url: str, cursor):
            if url == feed_a:
                return FeedFetchResult(feed_url=url, articles=(), not_modified=True, etag='"e1"')
            return await fetcher(url, cursor)

        summary2 = await crawl_news_feeds(
            self.worker,
            (feed_a, feed_b),
            fetcher=replay_fetcher,
            now=later,
        )
        self.assertEqual(summary2.changed_commits, ())
        async with self.worker.connect() as conn:
            cov_a = (
                (
                    await conn.execute(
                        sa.select(models.source_coverage).where(
                            models.source_coverage.c.subject_key == feed_a
                        )
                    )
                )
                .mappings()
                .one()
            )
            self.assertEqual(cov_a["last_commit_seq"], covs[feed_a]["last_commit_seq"])
            self.assertGreater(cov_a["last_checked_at"], covs[feed_a]["last_checked_at"])

    async def test_tier1_links_five_articles_to_one_kap_filing_without_overwriting(self) -> None:
        await self._reset_news_tables()
        thyao, _ = await self._seed_entities()
        kap_batch = adapters.normalize_istfin_disclosures(
            thyao,
            [
                {
                    "id": 900123,
                    "title": "3Q26 Finansal Rapor",
                    "type": "FR",
                    "symbols": [thyao],
                    "published_at": (self.now - timedelta(hours=2)).isoformat(),
                }
            ],
            checked_at=self.now,
        )
        async with self.worker.begin() as conn:
            await self.ingestion.ingest_batch(conn, kap_batch)

        outlets = [
            f"""<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>
              <item>
                <title>Haber {i}: THYAO bilancosunu acikladi</title>
                <link>https://tr.investing.com/news/article-{i}</link>
                <pubDate>Fri, 28 Nov 2026 10:0{i}:00 GMT</pubDate>
                <description>Detaylar https://www.kap.org.tr/tr/Bildirim/900123
                  iceriginde.</description>
              </item>
            </channel></rss>"""
            for i in range(1, 6)
        ]

        async def fetcher(url: str, _cursor):
            idx = int(url.rsplit("_", 1)[1].split(".")[0]) - 1
            return FeedFetchResult(
                feed_url=url,
                articles=tuple(parse_rss_feed(outlets[idx], feed_url=url, fetched_at=self.now)),
            )

        feeds = tuple(f"https://tr.investing.com/rss/news_{i}.rss" for i in range(1, 6))
        await crawl_news_feeds(
            self.worker,
            feeds,
            fetcher=fetcher,
            now=self.now,
        )

        async with self.worker.connect() as conn:
            ev_rows = (await conn.execute(sa.select(models.events))).mappings().all()
            self.assertEqual(len(ev_rows), 1)
            event = ev_rows[0]
            self.assertEqual(event["primary_filing_key"], "kap:900123")
            self.assertEqual(event["event_kind"], "earnings")
            self.assertEqual(event["title"], "3Q26 Finansal Rapor")
            src_rows = (
                (
                    await conn.execute(
                        sa.select(models.event_sources).where(
                            models.event_sources.c.event_id == event["id"]
                        )
                    )
                )
                .mappings()
                .all()
            )
        self.assertEqual(len(src_rows), 6)
        self.assertEqual(sum(1 for row in src_rows if row["is_primary"]), 1)
        self.assertEqual(sum(1 for row in src_rows if not row["is_primary"]), 5)

    async def test_tier2_clustering_merges_high_confidence_and_keeps_low_confidence_separate(
        self,
    ) -> None:
        await self._reset_news_tables()
        thyao, macro = await self._seed_entities()
        # The lowercase ticker and suffixed macro name leave both links for Tier 2.
        xml = """<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>
          <item>
            <title>Havacilik vergisi gundemde</title>
            <link>https://tr.investing.com/news/story-a</link>
            <pubDate>Fri, 28 Nov 2026 09:10:00 GMT</pubDate>
            <description>Yeni duzenleme thyao hisselerini etkileyebilir.</description>
          </item>
          <item>
            <title>Ulastirma sektoru vergi taslagi</title>
            <link>https://tr.investing.com/news/story-b</link>
            <pubDate>Fri, 28 Nov 2026 09:20:00 GMT</pubDate>
            <description>Bakanlik vergi taslagini paylasti.</description>
          </item>
          <item>
            <title>TCMB faiz karari bekleniyor</title>
            <link>https://tr.investing.com/news/story-c</link>
            <pubDate>Fri, 28 Nov 2026 09:30:00 GMT</pubDate>
            <description>Turkiye Enflasyon TUFEsi ekonomistlerin gundeminde.</description>
          </item>
        </channel></rss>"""

        await crawl_news_feeds(
            self.worker,
            (DEFAULT_WIKI_NEWS_FEEDS[0],),
            fetcher=lambda url, _: AsyncMock(
                return_value=FeedFetchResult(
                    feed_url=url,
                    articles=tuple(parse_rss_feed(xml, feed_url=url, fetched_at=self.now)),
                )
            )(),
            now=self.now,
        )

        async with self.worker.connect() as conn:
            evs = {
                row["title"]: str(row["id"])
                for row in (await conn.execute(sa.select(models.events))).mappings()
            }

        id_a = evs["Havacilik vergisi gundemde"]
        id_b = evs["Ulastirma sektoru vergi taslagi"]
        id_c = evs["TCMB faiz karari bekleniyor"]

        classifier = AsyncMock(
            return_value=(
                {
                    "clusters": [
                        {"target_event_id": id_a, "merge_event_ids": [id_b], "confidence": 0.91},
                        {"target_event_id": id_a, "merge_event_ids": [id_c], "confidence": 0.65},
                    ],
                    "entity_links": [
                        {
                            "event_id": id_a,
                            "entity_key": thyao,
                            "role": "sector",
                            "confidence": 0.88,
                        },
                        {
                            "event_id": id_c,
                            "entity_key": macro,
                            "role": "macro",
                            "confidence": 0.92,
                        },
                        {
                            "event_id": id_c,
                            "entity_key": thyao,
                            "role": "mentioned",
                            "confidence": 0.55,
                        },
                    ],
                },
                320,
            )
        )

        clusterer = EventClusterer(
            self.worker, platform_daily_token_budget=50_000, classifier=classifier
        )
        res = await clusterer.cluster_recent()
        self.assertEqual(res.status, "clustered")
        self.assertEqual(res.merged_count, 1)
        self.assertEqual(res.linked_count, 2)
        self.assertEqual(res.affected_entities, (thyao,))
        classifier.assert_awaited_once()

        async with self.worker.connect() as conn:
            remaining = {
                str(row["id"]): dict(row)
                for row in (await conn.execute(sa.select(models.events))).mappings()
            }
            sources_a = (
                await conn.execute(
                    sa.select(models.event_sources).where(
                        models.event_sources.c.event_id == UUID(id_a)
                    )
                )
            ).all()
            pending = (
                (
                    await conn.execute(
                        sa.select(models.brief_section_state).where(
                            models.brief_section_state.c.section_key == "recent_developments"
                        )
                    )
                )
                .mappings()
                .all()
            )
            usage = (await conn.execute(sa.select(models.platform_llm_usage))).mappings().one()
            obs_count = await conn.scalar(
                sa.select(sa.func.count()).select_from(models.observations)
            )

        self.assertNotIn(id_b, remaining)
        self.assertIn(id_a, remaining)
        self.assertIn(id_c, remaining)
        self.assertEqual(remaining[id_a]["grouping_tier"], "llm_clustered")
        self.assertEqual(remaining[id_a]["confidence"], Decimal("0.91"))
        self.assertEqual(remaining[id_c]["grouping_tier"], "deterministic")
        self.assertEqual(len(sources_a), 2)
        self.assertEqual(len(pending), 1)
        self.assertIsNotNone(pending[0]["pending_basis_hash"])
        self.assertEqual(usage["used_tokens"], 320)
        self.assertEqual(usage["reserved_tokens"], 0)
        self.assertEqual(obs_count, 0)

        noop = await clusterer.cluster_recent()
        self.assertEqual(noop.status, "noop")
        self.assertEqual(classifier.await_count, 1)

        exhausted = EventClusterer(
            self.worker, platform_daily_token_budget=10, classifier=classifier
        )
        # Rewind watermark on test check to force candidate eligibility against tiny budget
        async with self.worker.begin() as conn:
            await conn.execute(
                sa.update(models.source_coverage)
                .where(models.source_coverage.c.data_family == "news_clustering")
                .values(cursor_state={"last_clustered_commit_seq": 0})
            )
            await conn.execute(sa.update(models.events).values(cluster_reviewed_seq=None))
        self.assertEqual((await exhausted.cluster_recent()).status, "budget_exhausted")

    async def _cluster_articles(self, count):
        await self._reset_news_tables()
        await self._seed_entities()
        feed = DEFAULT_WIKI_NEWS_FEEDS[0]
        xml = (
            "<rss><channel>"
            + "".join(
                f"<item><title>Development {i}</title><link>https://news.test/{i}</link>"
                "<description>Shares of thyao are in focus.</description></item>"
                for i in range(count)
            )
            + "</channel></rss>"
        )
        result = FeedFetchResult(
            feed_url=feed, articles=tuple(parse_rss_feed(xml, feed_url=feed, fetched_at=self.now))
        )
        await crawl_news_feeds(
            self.worker,
            (feed,),
            fetcher=AsyncMock(return_value=result),
        )
        return result

    async def test_clustering_pages_every_event_in_a_single_commit(self):
        await self._cluster_articles(30)
        classifier = AsyncMock(return_value=({"clusters": [], "entity_links": []}, 1))
        clusterer = EventClusterer(
            self.worker, platform_daily_token_budget=100_000, classifier=classifier
        )
        await clusterer.cluster_recent()
        await clusterer.cluster_recent()
        await clusterer.cluster_recent()
        batches = [call.args[0]["candidates"] for call in classifier.await_args_list]
        self.assertEqual([len(batch) for batch in batches], [25, 5])
        self.assertEqual(len({row["event_id"] for batch in batches for row in batch}), 30)

    async def test_merged_articles_do_not_reappear_on_feed_replay(self):
        result = await self._cluster_articles(2)
        async with self.worker.connect() as conn:
            ids = list((await conn.execute(sa.select(models.events.c.id))).scalars())
        classifier = AsyncMock(
            return_value=(
                {
                    "clusters": [
                        {
                            "target_event_id": str(ids[0]),
                            "merge_event_ids": [str(ids[1])],
                            "confidence": 0.95,
                        }
                    ],
                    "entity_links": [],
                },
                1,
            )
        )
        await EventClusterer(
            self.worker, platform_daily_token_budget=100_000, classifier=classifier
        ).cluster_recent()
        replay = await crawl_news_feeds(
            self.worker,
            (result.feed_url,),
            fetcher=AsyncMock(return_value=result),
        )
        self.assertEqual(replay.changed_commits, ())
        async with self.worker.connect() as conn:
            self.assertEqual(
                await conn.scalar(sa.select(sa.func.count()).select_from(models.events)), 1
            )
            self.assertEqual(
                await conn.scalar(sa.select(sa.func.count()).select_from(models.event_redirects)), 1
            )

    async def test_new_company_links_are_visible_after_the_previous_change_cutoff(self):
        await self._cluster_articles(1)
        async with self.worker.connect() as conn:
            event = (await conn.execute(sa.select(models.events))).mappings().one()
        classifier = AsyncMock(
            return_value=(
                {
                    "clusters": [],
                    "entity_links": [
                        {
                            "event_id": str(event["id"]),
                            "entity_key": "XIST:THYAO",
                            "role": "subject",
                            "confidence": 0.99,
                        }
                    ],
                },
                1,
            )
        )
        clusterer = EventClusterer(
            self.worker, platform_daily_token_budget=100_000, classifier=classifier
        )
        result = await clusterer.cluster_recent()
        async with self.worker.connect() as conn:
            changes = await query.query_changes(
                conn, canonical_key="XIST:THYAO", since_commit_seq=event["commit_seq"]
            )
        self.assertEqual([row["id"] for row in changes["events"]], [str(event["id"])])
        self.assertEqual(changes["events"][0]["commit_seq"], result.commit_seq)
        self.assertEqual((await clusterer.cluster_recent()).status, "noop")
        self.assertEqual(classifier.await_count, 1)

    async def test_unchanged_feeds_retry_failed_clustering(self):
        result = await self._cluster_articles(1)
        classifier = AsyncMock(
            side_effect=[ValueError("fixture"), ({"clusters": [], "entity_links": []}, 1)]
        )
        config = HostedConfig(database_url=self._worker_url, wiki_news_feeds=(result.feed_url,))
        with patch("trading_r1.saas.wiki.clustering.EventClusterer._classify", classifier):
            self.assertEqual(
                (
                    await EventClusterer(
                        self.worker, platform_daily_token_budget=100_000
                    ).cluster_recent()
                ).status,
                "failed",
            )
            with patch(
                "trading_r1.saas.wiki.crawler.fetch_rss_feed",
                return_value=FeedFetchResult(feed_url=result.feed_url, not_modified=True),
            ):
                await jobs._run_news_crawl(config, None)
        self.assertEqual(classifier.await_count, 2)

    async def test_brief_workflow_marks_terminal_failures_as_errors(self) -> None:
        config = HostedConfig(database_url=self._worker_url, engine_mode="stub")
        await start_worker_async(config, run_dbos_migrations=True)
        client = DBOSClient(system_database_url=normalize_sqlalchemy_url(self._worker_url))
        try:
            schedules = {s["schedule_name"] for s in await DBOS.list_schedules_async()}
            self.assertIn(jobs.BRIEF_RECOVERY_SCHEDULE, schedules)
            self.assertNotIn("qua_wiki_news_poll", schedules)
            options = {
                "workflow_name": jobs.BRIEF_WORKFLOW_NAME,
                "queue_name": config.wiki_briefs_queue,
            }
            outcomes = {
                "deferred": BriefResult("deferred", error_code="provider_rate_limited"),
                "failed": BriefResult("failed", error_code="invalid_citations"),
            }
            with patch.object(jobs, "_write_section", side_effect=lambda *args: outcomes[args[-1]]):
                deferred = await client.enqueue_async(options, "entity", "overview", "deferred")
                result = await asyncio.wait_for(deferred.get_result(), timeout=5)
                self.assertEqual(result, "deferred:provider_rate_limited")
                failure = await client.enqueue_async(options, "entity", "overview", "failed")
                with self.assertRaisesRegex(RuntimeError, "invalid_citations"):
                    await asyncio.wait_for(failure.get_result(), timeout=5)
                self.assertEqual((await failure.get_status()).status, "ERROR")
        finally:
            try:
                client.destroy()
                await DBOS.delete_schedule_async(jobs.BRIEF_RECOVERY_SCHEDULE)
            finally:
                await stop_worker_async()

    async def test_periodic_fetcher_dbos_schedules_and_feed_status_endpoint(self) -> None:
        await self._reset_news_tables()
        thyao, _ = await self._seed_entities()
        fresh_member = thyao
        stale_member = "XIST:ASELS"

        async with self.worker.begin() as conn:
            await self.ingestion.ingest_batch(
                conn,
                adapters.normalize_bist_index_roster(
                    "XIST:XU100",
                    [{"symbol": fresh_member}, {"symbol": stale_member}],
                    as_of_date=self.now.astimezone(adapters.bist.istanbul()).date(),
                    checked_at=self.now,
                ),
            )
            await self.ingestion.ingest_batch(
                conn,
                adapters.normalize_bist_prices(
                    fresh_member,
                    [
                        {
                            "date": self.now.astimezone(adapters.bist.istanbul())
                            .date()
                            .isoformat(),
                            "close": 310.5,
                        }
                    ],
                    checked_at=self.now,
                ),
            )

        enqueued: list[tuple[list[str], str]] = []

        async def mock_enqueue(*, symbols, data_family, dedup_key):
            del dedup_key
            enqueued.append((list(symbols), data_family))

        periodic = await run_periodic_bist_fetch(
            self.worker,
            enable_istfin=False,
            enqueue_refresh=mock_enqueue,
            now=self.now,
        )
        self.assertEqual(periodic.active_members, 2)
        self.assertEqual(periodic.queued_by_family["daily_prices"], 1)
        self.assertIn(([stale_member], "daily_prices"), enqueued)

        ws_a, _, subject_a = self._provision("feeds-a")
        ws_b, _, subject_b = self._provision("feeds-b")

        config = HostedConfig(
            database_url=self._api_url,
            worker_database_url=self._worker_url,
            session_secret="test-hosted-secret-32bytes-minimum!!",
            cookie_secure=False,
            dev_auth_enabled=True,
            app_origin="http://testserver",
            engine_mode="stub",
            wiki_crawl_enabled=True,
        )
        await start_worker_async(config, run_dbos_migrations=True)
        try:
            schedules = {s["schedule_name"]: s for s in await DBOS.list_schedules_async()}
            self.assertIn("qua_wiki_news_poll", schedules)
            self.assertIn("qua_wiki_periodic_fetch", schedules)
            self.assertEqual(schedules["qua_wiki_news_poll"]["schedule"], "*/15 * * * *")
            self.assertEqual(schedules["qua_wiki_periodic_fetch"]["schedule"], "30 18 * * 1-5")
            self.assertEqual(schedules["qua_wiki_news_poll"]["queue_name"], "qua_wiki_crawl")
            self.assertEqual(schedules["qua_wiki_news_poll"]["cron_timezone"], "Europe/Istanbul")
            self.assertEqual(
                schedules[jobs.BRIEF_RECOVERY_SCHEDULE]["queue_name"], config.wiki_briefs_queue
            )
            self.assertEqual(schedules[jobs.BRIEF_RECOVERY_SCHEDULE]["schedule"], "*/5 * * * *")
        finally:
            try:
                for name in (
                    "qua_wiki_news_poll",
                    "qua_wiki_periodic_fetch",
                    jobs.BRIEF_RECOVERY_SCHEDULE,
                ):
                    await DBOS.delete_schedule_async(name)
            finally:
                await stop_worker_async()

        app = create_hosted_app(config, engine=self.api)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=config.app_origin,
            headers={"Origin": config.app_origin},
        ) as client:
            await client.post(
                "/api/v1/auth/dev-login", json={"subject": subject_a, "display_name": subject_a}
            )
            res = await client.get(f"/api/v1/workspaces/{ws_a}/wiki/feeds/status")
            self.assertEqual(res.status_code, 200, res.text)
            payload = res.json()
            families = {
                (f["provider"], f["data_family"], f["subject_key"]) for f in payload["feeds"]
            }
            self.assertIn(("borsapy", "periodic_fetch", "XIST:XU100"), families)
            self.assertIn("pending_briefs", payload)

            forbidden = await client.get(f"/api/v1/workspaces/{ws_b}/wiki/feeds/status")
            self.assertEqual(forbidden.status_code, 404, forbidden.text)
