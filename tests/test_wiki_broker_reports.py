# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import unittest
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock, patch

import httpx
import sqlalchemy as sa

from tests.saas_pg_helpers import setup_test_postgres
from trading_r1.saas.config import HostedConfig
from trading_r1.saas.db import create_hosted_async_engine, utc_now
from trading_r1.saas.wiki import jobs, models
from trading_r1.saas.wiki.crawler import NewsCrawlSummary
from trading_r1.saas.wiki.ingestion import (
    CoverageWindow,
    EntityInput,
    IngestBatch,
    IngestionService,
)
from trading_r1.saas.wiki.reports import (
    REPORT_INDEX_URL,
    crawl_broker_reports,
    extract_report_links,
    extract_report_text,
    parse_analysis_index,
)
from trading_r1.tools.web.visit_fetch import (
    FetchedPage,
    fetch_text,
    pin_public_fetches,
)

INDEX = """# ForInvest - Tüm Analizler

## Analizler

### ANALİZ- Açığa Satış Raporu (Ahlatcı Yatırım)
- **Tarih:** 2026-11-30 18:54
- **Özet:** Raporun tamamına buradan ulaşabilirsiniz.
- **Detay:** [Analizi oku](https://www.foreks.com/haber/detay/6b0d9c3b95131d72027e6229/FRKS/tr/analiz-aciga-satis-raporu-ahlatci-yatirim-30-11-26/)

---
"""

CONTENT = """<html><body><div class="newsMainBody">
  <div class="Header ">ANALİZ- Açığa Satış Raporu (Ahlatcı Yatırım)</div>
  <div class="Time">30/11/2026 18:54:00</div>
  <div class="Attachments">
    <a href="https://news-files.foreks.com/attachment/2026-11-30/report.pdf"
       class="Button">Rapor İndir</a>
  </div>
  <div class="Detay">
    <p class="Signature"><br/>ForInvest Haber<br/><br/>Burada yer alan yatırım bilgi.</p>
  </div>
</div></body></html>"""

PDF_TEXT = ("Piyasa aciga satis gunluk bulteni ozeti. " * 60) + "Turk Hava Yollari THYAO."


def _page(url: str, text: str) -> FetchedPage:
    return FetchedPage(url=url, text=text, ok=True)


class BrokerReportParsingTests(unittest.TestCase):
    def test_analysis_index_parses_titles_dates_and_brokers(self) -> None:
        reports = parse_analysis_index(
            INDEX
            + """
### ANALİZ- Sektör Notu
- **Tarih:** 2026-11-30 17:00
- **Özet:** Sektör notu.
- **Detay:** [Analizi oku](https://www.foreks.com/haber/detay/abcdef0123456789/FRKS/tr/sektor-notu/)

### ANALİZ- Tekrar Sektör Notu
- **Tarih:** 2026-11-30 17:00
- **Özet:** Tekrar.
- **Detay:** [Analizi oku](https://www.foreks.com/haber/detay/abcdef0123456789/FRKS/tr/sektor-notu/)
"""
        )

        self.assertEqual(
            [report.title for report in reports],
            [
                "Açığa Satış Raporu (Ahlatcı Yatırım)",
                "Sektör Notu",
            ],
        )
        self.assertEqual(reports[0].broker, "Ahlatcı Yatırım")
        self.assertIsNone(reports[1].broker)
        self.assertEqual(reports[0].published_at, datetime(2026, 11, 30, 15, 54, tzinfo=UTC))
        self.assertEqual(
            reports[0].url,
            "https://www.foreks.com/haber/detay/6b0d9c3b95131d72027e6229/FRKS/tr/analiz-aciga-satis-raporu-ahlatci-yatirim-30-11-26",
        )
        self.assertEqual(reports[0].summary, "Raporun tamamına buradan ulaşabilirsiniz.")

    def test_report_content_extracts_public_pdf_links_and_prose(self) -> None:
        page = """<div class="Attachments">
          <a href="https://www.ikonmenkul.com.tr/rapor.pdf">Rapor İndir</a>
          <a href="https://mona-forinvest.s3.eu-west-1.amazonaws.com/a.pdf">Rapor İndir</a>
          <a href="http://news-files.foreks.com/b.pdf">Rapor İndir</a>
          <a href="https://news-files.foreks.com/veri.xlsx">Rapor İndir</a>
          <a href="https://www.foreks.com/haber/detay/abc/">Analizi oku</a>
        </div>
        <div class="Detay">Govde metni ve THYAO.
          <p class="Signature">ForInvest Haber ve yasal metin.</p></div>"""
        self.assertEqual(
            extract_report_links(page),
            [
                "https://www.ikonmenkul.com.tr/rapor.pdf",
                "https://mona-forinvest.s3.eu-west-1.amazonaws.com/a.pdf",
            ],
        )
        self.assertEqual(extract_report_text(page), "Govde metni ve THYAO.")
        self.assertEqual(
            extract_report_text('<div class="Detay"><p class="Signature">yasal</p></div>'), ""
        )


class ReportFetchTests(unittest.IsolatedAsyncioTestCase):
    async def test_fetch_text_returns_raw_html_and_rejects_http_errors(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/missing":
                return httpx.Response(404, text="missing")
            return httpx.Response(
                200, text="<a href='/rapor.pdf'>raw</a>", headers={"content-type": "text/html"}
            )

        with (
            pin_public_fetches(),
            patch(
                "trading_r1.tools.web.visit_fetch._PublicTransport",
                return_value=httpx.MockTransport(handler),
            ),
        ):
            page = await fetch_text("https://news-content.foreks.com/abc")
            missing = await fetch_text("https://news-content.foreks.com/missing")

        self.assertTrue(page.ok)
        self.assertEqual(page.text, "<a href='/rapor.pdf'>raw</a>")
        self.assertFalse(missing.ok)
        self.assertEqual(missing.error, "HTTP 404")


class BrokerReportWiringTests(unittest.IsolatedAsyncioTestCase):
    async def test_disabled_reports_flag_skips_the_crawl(self) -> None:
        database = Mock(dispose=AsyncMock())
        with (
            patch.object(jobs, "create_hosted_async_engine", return_value=database),
            patch.object(
                jobs,
                "crawl_news_feeds",
                AsyncMock(
                    return_value=NewsCrawlSummary(feeds_checked=1, feeds_failed=0, articles_seen=1)
                ),
            ),
            patch.object(jobs, "crawl_broker_reports", AsyncMock()) as reports,
        ):
            config = HostedConfig(
                database_url="postgresql://test",
                wiki_news_tier2_enabled=False,
                wiki_foreks_reports_enabled=False,
            )
            await jobs._run_news_crawl(config, None)
            reports.assert_not_awaited()
            enabled = HostedConfig(
                database_url="postgresql://test",
                wiki_news_tier2_enabled=False,
                wiki_foreks_reports_enabled=True,
            )
            await jobs._run_news_crawl(enabled, None)
            reports.assert_awaited_once()
        database.dispose.assert_awaited()


class BrokerReportPostgresTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._admin_url, _, cls._worker_url = setup_test_postgres(cls)

    def setUp(self) -> None:
        self.worker = create_hosted_async_engine(self._worker_url, pool_size=1, max_overflow=0)
        self.addAsyncCleanup(self.worker.dispose)
        self.ingestion = IngestionService()
        self.now = utc_now()

    async def _reset(self) -> None:
        async with self.worker.begin() as conn:
            await conn.execute(models.event_sources.delete())
            await conn.execute(models.event_entities.delete())
            await conn.execute(models.events.delete())
            await conn.execute(models.source_coverage.delete())
            await conn.execute(models.source_revisions.delete())

    async def _seed_thyao(self) -> None:
        async with self.worker.begin() as conn:
            await self.ingestion.ingest_batch(
                conn,
                IngestBatch(
                    actor_kind="backfill",
                    summary="Seed test entity",
                    coverage=CoverageWindow(
                        provider="seed", data_family="entities", subject_key="global:seed"
                    ),
                    entities=(
                        EntityInput(
                            canonical_key="XIST:THYAO",
                            entity_kind="company",
                            exchange="XIST",
                            ticker="THYAO",
                            name="Turk Hava Yollari",
                            currency="TRY",
                        ),
                    ),
                    checked_at=self.now,
                ),
                update_coverage=False,
            )

    async def test_broker_report_ingests_pdf_text_and_links_entities(self) -> None:
        await self._reset()
        await self._seed_thyao()

        async def fetch(url: str) -> FetchedPage:
            if url == REPORT_INDEX_URL:
                return _page(url, INDEX)
            if url.startswith("https://news-content.foreks.com/"):
                return _page(url, CONTENT)
            return _page(url, PDF_TEXT)

        summary = await crawl_broker_reports(self.worker, fetch=fetch, now=self.now)

        self.assertEqual(summary.reports_ingested, 1)
        self.assertEqual(summary.reports_failed, 0)
        async with self.worker.connect() as conn:
            revision = (await conn.execute(sa.select(models.source_revisions))).mappings().one()
            event = (await conn.execute(sa.select(models.events))).mappings().one()
            source = (await conn.execute(sa.select(models.event_sources))).mappings().one()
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
        self.assertEqual(revision["provider"], "foreks")
        self.assertEqual(revision["source_kind"], "broker_report")
        self.assertEqual(revision["reuse_policy"], "metadata_only")
        self.assertEqual(revision["retention_mode"], "metadata_excerpt")
        self.assertEqual(revision["excerpt"], " ".join(PDF_TEXT.split())[:500])
        self.assertIsNone(revision["raw_payload"])
        self.assertEqual(event["event_kind"], "news")
        self.assertEqual(event["title"], "Açığa Satış Raporu (Ahlatcı Yatırım)")
        self.assertEqual(event["summary"], revision["excerpt"])
        self.assertEqual(source["attribution"], "Ahlatcı Yatırım")
        self.assertTrue(source["is_primary"])
        self.assertIn("XIST:THYAO", linked)

    async def test_report_without_pdf_uses_the_page_text(self) -> None:
        await self._reset()
        await self._seed_thyao()

        async def fetch(url: str) -> FetchedPage:
            if url == REPORT_INDEX_URL:
                return _page(url, INDEX)
            self.assertTrue(url.startswith("https://news-content.foreks.com/"))
            return _page(url, '<div class="Detay">Sirket notu THYAO icin olumlu.</div>')

        summary = await crawl_broker_reports(self.worker, fetch=fetch, now=self.now)

        self.assertEqual(summary.reports_ingested, 1)
        async with self.worker.connect() as conn:
            revision = (await conn.execute(sa.select(models.source_revisions))).mappings().one()
        self.assertEqual(revision["excerpt"], "Sirket notu THYAO icin olumlu.")

    async def test_scanned_report_is_skipped_and_advances_the_cursor(self) -> None:
        await self._reset()

        async def fetch(url: str) -> FetchedPage:
            if url == REPORT_INDEX_URL:
                return _page(url, INDEX)
            if url.startswith("https://news-content.foreks.com/"):
                return _page(url, CONTENT)
            return FetchedPage(url=url, text="", ok=False, error="no extractable content")

        summary = await crawl_broker_reports(self.worker, fetch=fetch, now=self.now)

        self.assertEqual(summary.reports_skipped, 1)
        self.assertEqual(summary.reports_ingested, 0)
        async with self.worker.connect() as conn:
            self.assertEqual(
                await conn.scalar(sa.select(sa.func.count()).select_from(models.source_revisions)),
                0,
            )
            coverage = (
                (
                    await conn.execute(
                        sa.select(models.source_coverage).where(
                            models.source_coverage.c.provider == "foreks"
                        )
                    )
                )
                .mappings()
                .one()
            )
        self.assertEqual(coverage["status"], "ok")
        self.assertEqual(coverage["cursor_state"]["last_published_at"], "2026-11-30T15:54:00+00:00")

    async def test_report_fetch_failure_keeps_the_cursor_for_retry(self) -> None:
        await self._reset()

        async def failing(url: str) -> FetchedPage:
            if url == REPORT_INDEX_URL:
                return _page(url, INDEX)
            return FetchedPage(url=url, text="", ok=False, error="HTTP 503")

        failed = await crawl_broker_reports(self.worker, fetch=failing, now=self.now)

        self.assertEqual(failed.reports_failed, 1)
        async with self.worker.connect() as conn:
            coverage = (
                (
                    await conn.execute(
                        sa.select(models.source_coverage).where(
                            models.source_coverage.c.provider == "foreks"
                        )
                    )
                )
                .mappings()
                .one()
            )
        self.assertEqual(coverage["status"], "partial")
        self.assertEqual(coverage["error_code"], "wiki_reports_partial")
        self.assertEqual(coverage["cursor_state"]["last_published_at"], "2026-11-30T15:54:00+00:00")
        pending = coverage["cursor_state"]["pending_reports"]
        self.assertEqual(len(pending), 1)
        self.assertEqual(next(iter(pending.values())), 1)

        async def working(url: str) -> FetchedPage:
            if url == REPORT_INDEX_URL:
                return _page(url, INDEX)
            if url.startswith("https://news-content.foreks.com/"):
                return _page(url, CONTENT)
            return _page(url, PDF_TEXT)

        retried = await crawl_broker_reports(self.worker, fetch=working, now=self.now)

        self.assertEqual(retried.reports_ingested, 1)
        async with self.worker.connect() as conn:
            coverage = (
                (
                    await conn.execute(
                        sa.select(models.source_coverage).where(
                            models.source_coverage.c.provider == "foreks"
                        )
                    )
                )
                .mappings()
                .one()
            )
        self.assertEqual(coverage["status"], "ok")
        self.assertIsNone(coverage["error_code"])
        self.assertNotIn("pending_reports", coverage["cursor_state"])
