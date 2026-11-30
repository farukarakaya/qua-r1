# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import json
import unittest
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID

import httpx
import sqlalchemy as sa
from dbos import DBOS

from tests.saas_pg_helpers import provision_test_workspace, setup_test_postgres
from trading_r1.contract.spec import ToolError
from trading_r1.providers import ModelProfile
from trading_r1.providers.base import AssistantTurn
from trading_r1.saas.app import create_hosted_app
from trading_r1.saas.config import DEFAULT_WIKI_NEWS_FEEDS, HostedConfig
from trading_r1.saas.db import create_hosted_async_engine, utc_now
from trading_r1.saas.wiki import adapters, jobs, models, query
from trading_r1.saas.wiki.articles import ArticleSummarizer
from trading_r1.saas.wiki.clustering import EventClusterer
from trading_r1.saas.wiki.crawler import (
    FeedFetchResult,
    NewsCrawlSummary,
    build_news_batch,
    canonicalize_url,
    crawl_news_feeds,
    fetch_rss_feed,
    parse_rss_feed,
    run_periodic_bist_fetch,
)
from trading_r1.saas.wiki.freshness import is_coverage_fresh
from trading_r1.saas.wiki.ingestion import EntityInput, IngestBatch, IngestionService
from trading_r1.saas.worker import start_worker_async, stop_worker_async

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
        provider = AsyncMock()
        provider.generate.side_effect = [
            AssistantTurn(content="", finish_reason="length"),
            AssistantTurn(content='{"clusters": [], "entity_links": []}'),
        ]
        profile = ModelProfile(name="gpt", model="test-model", context_window=128_000)
        with (
            patch("trading_r1.saas.wiki.clustering.get_profile", return_value=profile),
            patch("trading_r1.saas.wiki.clustering.provider_for", return_value=provider),
        ):
            response, _ = await EventClusterer(
                AsyncMock(), platform_daily_token_budget=100_000
            )._classify({})
        self.assertEqual(response, {"clusters": [], "entity_links": []})
        self.assertEqual(
            [call.kwargs["max_tokens"] for call in provider.generate.await_args_list], [1200, 4800]
        )

    async def test_article_analysis_reads_full_body_and_settles_budget_on_truncation(self) -> None:
        provider = AsyncMock()
        provider.generate.return_value = AssistantTurn(content="Reported facts from the article.")
        profile = ModelProfile(name="gpt", model="test-model", context_window=128_000)
        writer = ArticleSummarizer(
            AsyncMock(),
            wiki_model_profile="gpt",
            platform_daily_token_budget=100_000,
            provider_credentials={},
        )
        with (
            patch("trading_r1.saas.wiki.articles.get_profile", return_value=profile),
            patch("trading_r1.saas.wiki.articles.provider_for", return_value=provider),
            patch("trading_r1.saas.wiki.articles.reserve_platform_tokens", return_value=True),
            patch("trading_r1.saas.wiki.articles.settle_platform_tokens") as settle,
        ):
            body = "Opening paragraph. " + "Supporting facts. " * 100 + "Important final fact."
            self.assertEqual(
                await writer.summarize("Headline", body), "Reported facts from the article."
            )
            self.assertIn(
                body, json.loads(provider.generate.await_args.args[0][1]["content"])["article"]
            )
            provider.generate.return_value = AssistantTurn(content="", finish_reason="length")
            with self.assertRaises(ToolError) as error:
                await writer.summarize("Headline", body)
            self.assertEqual(error.exception.code, "wiki_article_analysis_failed")
            self.assertEqual(settle.await_count, 2)

        provider.generate.reset_mock()
        with patch("trading_r1.saas.wiki.articles.reserve_platform_tokens", return_value=False):
            with self.assertRaises(ToolError) as error:
                await writer.summarize("Headline", body)
            self.assertEqual(error.exception.code, "wiki_article_budget_exhausted")
        provider.generate.assert_not_awaited()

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

    def test_rss_fingerprint_tracks_provider_dates_without_using_the_fetch_time(self) -> None:
        now = datetime(2026, 11, 28, 10, 0, tzinfo=UTC)
        feed = DEFAULT_WIKI_NEWS_FEEDS[0]
        xml = """<rss><channel><item><title>Development</title>
          <link>https://news.test/development</link></item></channel></rss>"""
        first = parse_rss_feed(xml, feed_url=feed, fetched_at=now)[0]
        later = parse_rss_feed(xml, feed_url=feed, fetched_at=now + timedelta(minutes=15))[0]
        self.assertEqual(first.content_sha256, later.content_sha256)
        dated = xml.replace("</item>", "<pubDate>Fri, 28 Nov 2026 09:30:00 GMT</pubDate></item>")
        updated = parse_rss_feed(dated, feed_url=feed, fetched_at=now)[0]
        self.assertNotEqual(first.content_sha256, updated.content_sha256)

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
        self.article_fetch = AsyncMock(return_value="Extracted article body.")
        self.article_summary = AsyncMock(return_value="Factual article summary.")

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

    async def test_article_body_drives_links_and_revisions_but_only_summary_is_retained(
        self,
    ) -> None:
        await self._reset_news_tables()
        thyao, _ = await self._seed_entities()
        feed = DEFAULT_WIKI_NEWS_FEEDS[0]
        xml = """<rss><channel><item><title>Company development</title>
          <link>https://news.test/development</link></item></channel></rss>"""
        result = FeedFetchResult(
            feed_url=feed, articles=tuple(parse_rss_feed(xml, feed_url=feed, fetched_at=self.now))
        )
        body = "PRIVATE_BODY_MARKER THYAO announced a fleet order. " + "Detailed context. " * 100
        checked_at = self.now + timedelta(minutes=2)
        clock_now = Mock(return_value=self.now - timedelta(minutes=2))

        def read_article(_url: str) -> str:
            clock_now.return_value = checked_at
            return body

        fetch = AsyncMock(side_effect=read_article)
        summarize = AsyncMock(return_value="THYAO announced a fleet order.")
        feed_fetch = AsyncMock(return_value=result)
        with (
            patch("trading_r1.saas.wiki.crawler.ArticleBrowser") as browser,
            patch("trading_r1.saas.wiki.crawler.utc_now", clock_now),
        ):
            browser.return_value.__aenter__.return_value.fetch = fetch
            first = await crawl_news_feeds(
                self.worker,
                (feed,),
                fetcher=feed_fetch,
                summarize_article=summarize,
            )
            browser.return_value.__aexit__.assert_awaited_once()
        fetch.assert_awaited_once_with("https://news.test/development")
        self.assertEqual(first.articles_failed, 0)
        summarize.assert_awaited_once_with("Company development", body)
        async with self.worker.connect() as conn:
            source = (await conn.execute(sa.select(models.source_revisions))).mappings().one()
            event = (await conn.execute(sa.select(models.events))).mappings().one()
            entity_keys = (
                (
                    await conn.execute(
                        sa.select(models.entities.c.canonical_key).join(
                            models.event_entities,
                            models.event_entities.c.entity_id == models.entities.c.id,
                        )
                    )
                )
                .scalars()
                .all()
            )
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
        self.assertIsNone(source["raw_payload"])
        self.assertEqual(source["excerpt"], summarize.return_value)
        self.assertEqual(source["observed_at"], checked_at)
        self.assertEqual(event["observed_at"], checked_at)
        self.assertEqual(coverage["last_checked_at"], checked_at)
        self.assertEqual(event["summary"], summarize.return_value)
        self.assertIn(thyao, entity_keys)
        self.assertNotIn("PRIVATE_BODY_MARKER", json.dumps(coverage["cursor_state"]))

        replay = await crawl_news_feeds(
            self.worker,
            (feed,),
            fetcher=feed_fetch,
            article_fetcher=fetch,
            summarize_article=summarize,
        )
        self.assertEqual(replay.changed_commits, ())
        self.assertEqual(fetch.await_count, 1)
        self.assertEqual(summarize.await_count, 1)
        feed_fetch.return_value = FeedFetchResult(
            feed_url=feed,
            articles=tuple(
                parse_rss_feed(
                    xml.replace("</item>", "<description>More context.</description></item>"),
                    feed_url=feed,
                    fetched_at=self.now,
                )
            ),
        )
        unchanged_body = await crawl_news_feeds(
            self.worker,
            (feed,),
            fetcher=feed_fetch,
            article_fetcher=fetch,
            summarize_article=summarize,
        )
        self.assertEqual(unchanged_body.changed_commits, ())
        self.assertEqual(fetch.await_count, 2)
        self.assertEqual(summarize.await_count, 1)
        feed_fetch.return_value = FeedFetchResult(
            feed_url=feed,
            articles=tuple(
                parse_rss_feed(
                    xml.replace("Company development", "Updated company development"),
                    feed_url=feed,
                    fetched_at=self.now,
                )
            ),
        )
        fetch.return_value = body + " The order was revised."
        summarize.return_value = "THYAO revised its fleet order."
        await crawl_news_feeds(
            self.worker,
            (feed,),
            fetcher=feed_fetch,
            article_fetcher=fetch,
            summarize_article=summarize,
        )
        self.assertEqual(fetch.await_count, 3)
        self.assertEqual(summarize.await_count, 2)
        async with self.worker.connect() as conn:
            rows = (await conn.execute(sa.select(models.source_revisions))).mappings().all()
        self.assertEqual(len(rows), 2)
        self.assertNotEqual(rows[0]["content_sha256"], rows[1]["content_sha256"])
        self.assertTrue(all(row["raw_payload"] is None for row in rows))

    async def test_summary_only_crawl_skips_browser_and_uses_the_feed_excerpt(self) -> None:
        await self._reset_news_tables()
        await self._seed_entities()
        feed = "https://news.test/feed"
        xml = """<rss><channel><item>
          <title>Company development</title>
          <link>https://news.test/development</link>
          <pubDate>Fri, 28 Nov 2026 09:30:00 GMT</pubDate>
          <description>THYAO announced a fleet order.</description>
        </item></channel></rss>"""
        result = FeedFetchResult(
            feed_url=feed, articles=tuple(parse_rss_feed(xml, feed_url=feed, fetched_at=self.now))
        )
        feed_fetch = AsyncMock(return_value=result)
        with patch("trading_r1.saas.wiki.crawler.ArticleBrowser") as browser:
            summary = await crawl_news_feeds(
                self.worker,
                (feed,),
                fetcher=feed_fetch,
                article_fetcher=self.article_fetch,
                summarize_article=self.article_summary,
                fetch_bodies=False,
            )
        browser.assert_not_called()
        self.article_fetch.assert_not_awaited()
        self.article_summary.assert_not_awaited()
        self.assertEqual(summary.articles_seen, 1)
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
        self.assertEqual(source["excerpt"], "THYAO announced a fleet order.")
        self.assertEqual(coverage["cursor_state"]["pending_articles"], [])
        self.assertFalse(coverage["cursor_state"]["articles_read"])

    async def test_unchanged_200_feed_skips_browser_but_processes_new_articles(self) -> None:
        await self._reset_news_tables()
        feed = DEFAULT_WIKI_NEWS_FEEDS[0]
        articles = tuple(parse_rss_feed(RSS_FIXTURE, feed_url=feed, fetched_at=self.now))
        feed_fetch = AsyncMock(return_value=FeedFetchResult(feed_url=feed, articles=articles[:1]))
        for _ in range(2):
            await crawl_news_feeds(
                self.worker,
                (feed,),
                fetcher=feed_fetch,
                article_fetcher=self.article_fetch,
                summarize_article=self.article_summary,
            )
        self.article_fetch.assert_awaited_once_with(articles[0].canonical_url)

        # A new browser object on every crawl must stay lazy when the 200 feed is unchanged.
        with patch("trading_r1.saas.wiki.crawler.ArticleBrowser") as browser:
            result = await crawl_news_feeds(
                self.worker,
                (feed,),
                fetcher=feed_fetch,
                summarize_article=self.article_summary,
            )
            browser.return_value.__aenter__.return_value.fetch.assert_not_awaited()
        self.assertEqual(result.changed_commits, ())

        feed_fetch.return_value = FeedFetchResult(feed_url=feed, articles=articles)
        await crawl_news_feeds(
            self.worker,
            (feed,),
            fetcher=feed_fetch,
            article_fetcher=self.article_fetch,
            summarize_article=self.article_summary,
        )
        self.assertEqual(self.article_fetch.await_count, 2)
        self.assertEqual(self.article_fetch.await_args.args, (articles[1].canonical_url,))
        self.assertEqual(self.article_summary.await_count, 2)

    async def test_summary_failure_is_retried_on_200_before_marking_article_processed(self) -> None:
        await self._reset_news_tables()
        feed = DEFAULT_WIKI_NEWS_FEEDS[0]
        articles = tuple(parse_rss_feed(RSS_FIXTURE, feed_url=feed, fetched_at=self.now))
        feed_fetch = AsyncMock(return_value=FeedFetchResult(feed_url=feed, articles=articles))

        async def summarize(title, body):
            if title == articles[0].title:
                raise ToolError("Summary failed.", code="wiki_article_analysis_failed")
            return "Saved article summary."

        first = await crawl_news_feeds(
            self.worker,
            (feed,),
            fetcher=feed_fetch,
            article_fetcher=self.article_fetch,
            summarize_article=summarize,
        )
        self.assertEqual(first.articles_failed, 1)
        retry = AsyncMock(return_value="Recovered article body.")
        second = await crawl_news_feeds(
            self.worker,
            (feed,),
            fetcher=feed_fetch,
            article_fetcher=retry,
            summarize_article=self.article_summary,
        )
        self.assertEqual(second.articles_failed, 0)
        retry.assert_awaited_once_with(articles[0].canonical_url)
        self.article_summary.assert_awaited_once_with(articles[0].title, retry.return_value)
        third = await crawl_news_feeds(
            self.worker,
            (feed,),
            fetcher=feed_fetch,
            article_fetcher=retry,
            summarize_article=self.article_summary,
        )
        self.assertEqual(third.changed_commits, ())
        self.assertEqual(retry.await_count, 1)

    async def test_legacy_headline_coverage_gets_an_unconditional_article_backfill(self) -> None:
        await self._reset_news_tables()
        feed = DEFAULT_WIKI_NEWS_FEEDS[0]
        result = FeedFetchResult(
            feed_url=feed,
            etag='"old"',
            articles=tuple(parse_rss_feed(RSS_FIXTURE, feed_url=feed, fetched_at=self.now)),
        )
        batch, _ = build_news_batch(
            result, entity_rows=[], alias_rows=[], prior_cursor=None, checked_at=self.now
        )
        async with self.worker.begin() as conn:
            await self.ingestion.ingest_batch(conn, batch)
        with patch("trading_r1.saas.wiki.crawler.fetch_rss_feed", return_value=result) as fetch:
            await crawl_news_feeds(
                self.worker,
                (feed,),
                article_fetcher=self.article_fetch,
                summarize_article=self.article_summary,
            )
            self.assertIsNone(fetch.await_args.kwargs["cursor"])
            fetch.return_value = FeedFetchResult(feed_url=feed, not_modified=True, etag='"old"')
            await crawl_news_feeds(
                self.worker,
                (feed,),
                article_fetcher=self.article_fetch,
                summarize_article=self.article_summary,
            )
            self.assertTrue(fetch.await_args.kwargs["cursor"]["articles_read"])
        self.assertEqual(self.article_summary.await_count, 2)

    async def test_article_failures_retry_on_304_without_losing_successful_items(self) -> None:
        await self._reset_news_tables()
        feed = DEFAULT_WIKI_NEWS_FEEDS[0]
        articles = tuple(parse_rss_feed(RSS_FIXTURE, feed_url=feed, fetched_at=self.now))
        initial = FeedFetchResult(feed_url=feed, articles=articles, etag='"v1"')
        feed_fetch = AsyncMock(
            side_effect=[initial, FeedFetchResult(feed_url=feed, not_modified=True, etag='"v1"')]
        )

        async def fetch(url):
            if url == articles[0].canonical_url:
                raise ToolError("Article request failed.", code="wiki_article_fetch_failed")
            return "Full article body."

        first = await crawl_news_feeds(
            self.worker,
            (feed,),
            fetcher=feed_fetch,
            article_fetcher=fetch,
            summarize_article=self.article_summary,
        )
        self.assertEqual(first.articles_failed, 1)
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
            count = await conn.scalar(
                sa.select(sa.func.count()).select_from(models.source_revisions)
            )
        self.assertEqual(count, 1)
        self.assertEqual(coverage["status"], "partial")
        self.assertIsNone(coverage["covered_through"])
        self.assertEqual(len(coverage["cursor_state"]["pending_articles"]), 1)
        retry = AsyncMock(return_value="Recovered article body.")
        second = await crawl_news_feeds(
            self.worker,
            (feed,),
            fetcher=feed_fetch,
            article_fetcher=retry,
            summarize_article=self.article_summary,
        )
        self.assertEqual(second.articles_failed, 0)
        retry.assert_awaited_once_with(articles[0].canonical_url)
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
        self.assertEqual(coverage["status"], "ok")
        self.assertEqual(coverage["covered_through"], articles[1].published_at)
        self.assertEqual(coverage["cursor_state"]["pending_articles"], [])

    async def test_permanently_failing_articles_stop_retrying_after_max_attempts(self) -> None:
        await self._reset_news_tables()
        feed = DEFAULT_WIKI_NEWS_FEEDS[0]
        xml = """<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>
          <item>
            <title>Kalici hata veren haber</title>
            <link>https://tr.investing.com/news/broken-story</link>
            <pubDate>Fri, 28 Nov 2026 10:00:00 GMT</pubDate>
            <description>Bozuk sayfa.</description>
          </item>
        </channel></rss>"""
        articles = tuple(parse_rss_feed(xml, feed_url=feed, fetched_at=self.now))
        edited = tuple(
            parse_rss_feed(
                xml.replace("Kalici hata veren haber", "Duzeltilmis haber"),
                feed_url=feed,
                fetched_at=self.now,
            )
        )
        feed_fetch = AsyncMock(
            side_effect=[
                FeedFetchResult(feed_url=feed, articles=articles, etag='"v1"'),
                FeedFetchResult(feed_url=feed, not_modified=True, etag='"v1"'),
                FeedFetchResult(feed_url=feed, not_modified=True, etag='"v1"'),
                FeedFetchResult(feed_url=feed, articles=articles, etag='"v2"'),
                FeedFetchResult(feed_url=feed, articles=edited, etag='"v3"'),
            ]
        )
        article_calls = 0

        async def fetch(url: str) -> str:
            nonlocal article_calls
            article_calls += 1
            if article_calls <= 3:
                raise ToolError("HTTP 404 Not Found.", code="wiki_article_fetch_failed")
            return f"Recovered body for {url}"

        for expected_calls, expected_status, expected_pending in (
            (1, "partial", 1),
            (2, "partial", 1),
            (3, "ok", 0),
        ):
            await crawl_news_feeds(
                self.worker,
                (feed,),
                fetcher=feed_fetch,
                article_fetcher=fetch,
                summarize_article=self.article_summary,
                now=self.now,
            )
            self.assertEqual(article_calls, expected_calls)
            async with self.worker.connect() as conn:
                cov = (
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
            self.assertEqual(cov["status"], expected_status)
            self.assertEqual(len(cov["cursor_state"]["pending_articles"]), expected_pending)

        # Same unchanged RSS item on a later HTTP 200 poll does not spin another retry.
        fourth = await crawl_news_feeds(
            self.worker,
            (feed,),
            fetcher=feed_fetch,
            article_fetcher=fetch,
            summarize_article=self.article_summary,
            now=self.now,
        )
        self.assertEqual(article_calls, 3)
        self.assertEqual(fourth.articles_failed, 0)

        # Updated RSS entry gets a fresh attempt and is ingested cleanly.
        fifth = await crawl_news_feeds(
            self.worker,
            (feed,),
            fetcher=feed_fetch,
            article_fetcher=fetch,
            summarize_article=self.article_summary,
            now=self.now,
        )
        self.assertEqual(article_calls, 4)
        self.assertEqual(len(fifth.changed_commits), 1)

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
            article_fetcher=self.article_fetch,
            summarize_article=self.article_summary,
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
            article_fetcher=self.article_fetch,
            summarize_article=self.article_summary,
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
            article_fetcher=self.article_fetch,
            summarize_article=self.article_summary,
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
        xml = """<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>
          <item>
            <title>Havacilik vergisi gundemde</title>
            <link>https://tr.investing.com/news/story-a</link>
            <pubDate>Fri, 28 Nov 2026 09:10:00 GMT</pubDate>
            <description>Yeni duzenleme sektore etki edebilir.</description>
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
            <description>Ekonomistler enflasyon verisini izliyor.</description>
          </item>
        </channel></rss>"""

        await crawl_news_feeds(
            self.worker,
            (DEFAULT_WIKI_NEWS_FEEDS[0],),
            article_fetcher=self.article_fetch,
            summarize_article=self.article_summary,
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
                f"<item><title>Development {i}</title><link>https://news.test/{i}</link></item>"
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
            article_fetcher=self.article_fetch,
            summarize_article=self.article_summary,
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
        # Revisit articles after their RSS cache is lost or evicted, exercising ingestion redirects.
        async with self.worker.begin() as conn:
            await conn.execute(
                sa.update(models.source_coverage)
                .where(models.source_coverage.c.subject_key == result.feed_url)
                .values(cursor_state=models.source_coverage.c.cursor_state.op("-")("processed_rss"))
            )
        self.article_fetch.reset_mock()
        replay = await crawl_news_feeds(
            self.worker,
            (result.feed_url,),
            fetcher=AsyncMock(return_value=result),
            article_fetcher=self.article_fetch,
            summarize_article=self.article_summary,
        )
        self.assertEqual(self.article_fetch.await_count, 2)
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
        finally:
            try:
                for name in ("qua_wiki_news_poll", "qua_wiki_periodic_fetch"):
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
