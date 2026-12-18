# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock

from trading_r1.report.snapshot import DISCLAIMER, ReportSnapshot, Source
from trading_r1.runtime.sources import active_source_lines, source_scope
from trading_r1.saas.public_sources import market_publications, reader_markdown
from trading_r1.tools.data.market import wiki as wiki_tools
from trading_r1.tools.data.wiki_port import WikiPort, wiki_scope
from trading_r1.tools.web.cache import Citation, FetchCache
from trading_r1.tools.web.citations import ComposeCitationsRequest, build_citations_spec
from trading_r1.tools.web.references import validate_and_append_references


class HostedReportSourcesTest(TestCase):
    def test_report_markdown_strips_references_inline_and_keeps_them_on_download(self):
        answer = "## Data\n\nRevenue increased [2]."
        snapshot = ReportSnapshot(
            "",
            answer,
            (Source(2, "Filing", "https://www.kap.org.tr/"),),
            (),
            "",
            "",
            "",
            "",
        )
        self.assertEqual(
            reader_markdown(snapshot.markdown(), inline=True), f"{answer}\n\n{DISCLAIMER}\n"
        )
        reader = reader_markdown(snapshot.markdown(), inline=True, disclaimer=False)
        self.assertEqual(reader, f"{answer}\n")
        self.assertNotIn(DISCLAIMER, reader)
        download = reader_markdown(snapshot.markdown(), inline=False)
        self.assertIn("## References", download)

    def test_market_publishers_are_deduplicated_and_keep_individual_filings(self):
        quote = {"source": "borsapy (TradingView BIST) + borsapy (FX)"}
        sources = market_publications(
            [quote, quote, {"source": "KAP via IstFin", "subject": "KAP 123"}]
        )
        self.assertEqual(len(sources), 3)
        self.assertEqual(sources[-1]["url"], "https://www.kap.org.tr/tr/Bildirim/123")
        self.assertEqual(sources[1]["title"], "Canlı Döviz exchange rates")


class ReferenceValidationTests(TestCase):
    def test_citation_ranges_add_each_source_to_references(self) -> None:
        sources = [Citation(i, f"https://example.com/{i}", f"Source {i}") for i in range(75, 79)]
        expected_references = "\n".join(
            f"- [{source.index}] [{source.title}]({source.url})" for source in sources
        )
        for separator in ("-", "\u2013"):
            with self.subTest(separator=separator):
                text, stats = validate_and_append_references(f"Report [75{separator}78].", sources)
                self.assertEqual(
                    text, f"Report [75, 76, 77, 78].\n\n## References\n\n{expected_references}\n"
                )
                self.assertEqual(stats["cited_indices"], [75, 76, 77, 78])

    def test_mixed_ranges_leave_code_links_and_years_intact(self) -> None:
        sources = [Citation(i, f"https://example.com/{i}", f"Source {i}") for i in range(1, 7)]
        body = (
            "Report [1, 3-5]. Single [3]. List [1, 4]. `[2-6]` `` [2-6] `` "
            "[2](url) [2-6](url) [2026]."
        )
        text, stats = validate_and_append_references(body, sources)
        self.assertEqual(text.split("\n\n")[0], body.replace("[1, 3-5]", "[1, 3, 4, 5]"))
        self.assertEqual(stats["unused_indices"], [2, 6])
        self.assertEqual(stats["n_orphans_stripped"], 0)

    def test_ranges_strip_orphans_and_skip_reversed_or_oversized_ranges(self) -> None:
        sources = [Citation(i, f"https://example.com/{i}", f"Source {i}") for i in (75, 77, 80)]
        text, stats = validate_and_append_references(
            "Report [75-78]. Ignore [78-75] and [1-999]. Orphans [90-91]. "
            "Mixed [80, 1-999, 78-75].",
            sources,
        )
        self.assertEqual(text.split("\n\n")[0], "Report [75, 77]. Ignore and. Orphans. Mixed [80].")
        self.assertEqual(stats["cited_indices"], [75, 77, 80])
        self.assertEqual(stats["n_orphans_stripped"], 4)

    def test_leaked_evidence_tags_resolve_single_source_and_strip_unmapped(self) -> None:
        sources = [
            Citation(1, "https://example.com/filing", "9M26 Filing", record="e79"),
            Citation(2, "https://example.com/a", "Dossier A", record="e27"),
            Citation(3, "https://example.com/b", "Dossier B", record="e27"),
        ]
        body = "Margin was 9.1% [e79]. EV is $1.6bn [e87]. Dossier [e27]. Code `[e79]`."
        text, stats = validate_and_append_references(body, sources)
        self.assertEqual(
            text.split("\n\n")[0],
            "Margin was 9.1% [1]. EV is $1.6bn. Dossier. Code `[e79]`.",
        )
        self.assertEqual(stats["cited_indices"], [1])
        self.assertIn("- [1] [9M26 Filing](https://example.com/filing)", text)

    def test_year_ranges_survive_partial_and_full_citation_overlap(self) -> None:
        sources = [Citation(i, f"https://example.com/{i}", str(i)) for i in range(2023, 2027)]
        body = "Period [2023-2026] compared with [2023 \u2013 2024]."
        for available in (sources[:2], sources):
            text, stats = validate_and_append_references(body, available)
            self.assertEqual(text, body + "\n")
            self.assertEqual(stats["n_orphans_stripped"], 0)

    def test_four_digit_citations_resolve_while_unknown_years_stay_intact(self) -> None:
        sources = [
            Citation(40, "https://example.com/40", "Source 40"),
            Citation(1351, "https://example.com/1351", "Spot Gas"),
            Citation(3647, "https://example.com/3647", "Torunlar GYO 9M26"),
            Citation(3648, "https://example.com/3648", "Naturelgaz 9M26"),
        ]
        body = (
            "Outlook for [2026] and [2023-2026] stays intact. "
            "Single [3647], pair [3647, 3648], mixed [40, 1351, 9999]."
        )
        text, stats = validate_and_append_references(body, sources)
        self.assertEqual(
            text.split("\n\n")[0],
            "Outlook for [2026] and [2023-2026] stays intact. "
            "Single [3647], pair [3647, 3648], mixed [40, 1351].",
        )
        self.assertEqual(stats["cited_indices"], [40, 1351, 3647, 3648])
        self.assertEqual(stats["n_orphans_stripped"], 1)
        self.assertIn("- [3647] [Torunlar GYO 9M26](https://example.com/3647)", text)
        self.assertIn("- [3648] [Naturelgaz 9M26](https://example.com/3648)", text)


class ComposeAndWikiCitationTests(IsolatedAsyncioTestCase):
    async def test_compose_citations_bounds_and_filters_sources(self) -> None:
        cache = FetchCache()
        for i in range(1, 101):
            cache.add_citation(f"https://example.com/item/{i}", f"Source {i}")
        cache.add_citation("https://torunlargyo.com.tr/9m26.pdf", "Torunlar GYO 9M26 Report")

        spec = build_citations_spec(cache)
        latest = (await spec.handler(ComposeCitationsRequest())).output
        self.assertEqual(latest.count, 101)
        self.assertEqual(latest.matched, 101)
        self.assertEqual(latest.shown, 80)
        self.assertTrue(latest.truncated)
        self.assertIn("[101] Torunlar GYO 9M26 Report", latest.references)
        self.assertNotIn("[1] Source 1\n", latest.references)

        filtered = (await spec.handler(ComposeCitationsRequest(query="torunlar 9m26"))).output
        self.assertEqual(filtered.matched, 1)
        self.assertEqual(filtered.shown, 1)
        self.assertFalse(filtered.truncated)
        self.assertIn("[101] Torunlar GYO 9M26 Report", filtered.references)

        by_idx = (await spec.handler(ComposeCitationsRequest(indices=[2, 101]))).output
        self.assertEqual(by_idx.matched, 2)
        self.assertIn("[2] Source 2", by_idx.references)
        self.assertIn("[101] Torunlar GYO 9M26 Report", by_idx.references)

        paged = (await spec.handler(ComposeCitationsRequest(offset=0, limit=5))).output
        self.assertEqual(paged.shown, 5)
        self.assertIn("[1] Source 1", paged.references)
        self.assertIn("[5] Source 5", paged.references)

        missing = (await spec.handler(ComposeCitationsRequest(query="nonexistent"))).output
        self.assertEqual(missing.matched, 0)
        self.assertIsNone(missing.references)

        with source_scope(cache):
            lines = active_source_lines(limit=3)
        self.assertEqual(len(lines), 4)
        self.assertIn("earlier sources omitted", lines[0])
        self.assertIn("[101] Torunlar GYO 9M26 Report", lines[-1])

    def test_market_card_refresh_keeps_each_revision_pinned(self) -> None:
        cache = FetchCache()
        url = "https://tr.tradingview.com/symbols/BIST-BIMAS/"
        old = {"id": "old", "url": url, "revision_key": "v1"}
        new = {"id": "new", "url": url, "revision_key": "v2"}
        with source_scope(cache):
            wiki_tools._cite_revisions([old])
            wiki_tools._cite_revisions([new])
            wiki_tools._cite_revisions([old])
        self.assertEqual([old["citation"], new["citation"]], [1, 2])
        self.assertEqual([c.wiki_source_revision_id for c in cache.citations], ["old", "new"])

    async def test_wiki_tools_preserve_revisions_filter_and_bound_citations(self) -> None:
        port = AsyncMock(spec=WikiPort)
        port.read_bist_dossier.return_value = {
            "entity": {"canonical_key": "XIST:BIMAS", "name": "BIM"},
            "profile": {},
            "key_metrics": [
                {"metric_key": "revenue", "source_revision_id": "rev-card-1"},
                {"metric_key": "net_income", "source_revision_id": "rev-card-2"},
                {"metric_key": "pe", "source_revision_id": "rev-istfin"},
            ],
            "income_statement": [],
            "balance_sheet": [],
            "cash_flow": [],
            "corporate_actions": [],
            "holders": [],
            "events": [
                {"title": "Visible Filing", "source_revision_ids": ["rev-kap-1", "rev-kap-2"]},
                *[{"title": f"Filler {i}"} for i in range(7)],
                {"title": "Hidden Filing", "source_revision_ids": ["rev-hidden"]},
            ],
            "source_revisions": [
                {
                    "id": "rev-card-1",
                    "url": "https://www.isyatirim.com.tr/tr-tr/analiz/hisse/Sayfalar/sirket-karti.aspx?hisse=BIMAS",
                    "title": "XIST:BIMAS revenue",
                    "revision_key": "hash-1",
                },
                {
                    "id": "rev-card-2",
                    "url": "https://www.isyatirim.com.tr/tr-tr/analiz/hisse/Sayfalar/sirket-karti.aspx?hisse=BIMAS",
                    "title": "XIST:BIMAS net income",
                    "revision_key": "hash-2",
                },
                {
                    "id": "rev-istfin",
                    "url": "https://api.istfin.com/v1/ratios/BIMAS",
                    "title": "XIST:BIMAS pe",
                    "revision_key": "hash-3",
                },
                {
                    "id": "rev-kap-1",
                    "url": "https://www.kap.org.tr/tr/Bildirim/100",
                    "title": "Finansal Rapor",
                    "revision_key": "kap-a",
                },
                {
                    "id": "rev-kap-2",
                    "url": "https://www.kap.org.tr/tr/Bildirim/100",
                    "title": "Finansal Rapor",
                    "revision_key": "kap-b",
                },
                {
                    "id": "rev-hidden",
                    "url": "https://www.kap.org.tr/tr/Bildirim/999",
                    "title": "Hidden",
                    "revision_key": "kap-hidden",
                },
            ],
            "freshness": {},
            "refresh_errors": {},
        }
        port.read_bist_deep_dive.return_value = {
            "symbol": "XIST:BIMAS",
            "available": True,
            "sections": {"business_and_moat": "Discount grocer"},
            "sources": [
                {"title": "API", "url": "https://api.istfin.com/v1/ratios/BIMAS"},
                {"title": "TV", "url": "https://tr.tradingview.com/symbols/BIST-BIMAS/"},
                *[
                    {
                        "title": "SPK İşlem Yasağı Nedeniyle Pay Duyurusu",
                        "url": f"https://www.kap.org.tr/tr/Bildirim/{2000 + i}",
                    }
                    for i in range(30)
                ],
                {
                    "title": "BIM 9M26 Activity Report",
                    "url": "https://www.bim.com.tr/reports/9m26.pdf#page=4",
                },
            ],
            "new_events_since": [],
            "source_revisions": [],
        }
        port.search_news_radar.return_value = {
            "active_themes": [
                {
                    "title": "Rates",
                    "source_revision_ids": [f"r{i}" for i in range(10)],
                }
            ],
            "fresh_catalysts": [],
            "articles": [],
            "source_revisions": [
                {
                    "id": f"r{i}",
                    "title": f"Macro {i}",
                    "url": f"https://www.foreks.com/haber/{i}",
                    "revision_key": f"k{i}",
                }
                for i in range(10)
            ],
        }

        cache = FetchCache()
        with wiki_scope(port), source_scope(cache):
            dossier = (await wiki_tools._dossier(wiki_tools.DossierRequest(symbol="BIMAS"))).output
            self.assertEqual(len(cache.citations), 4)
            self.assertEqual(dossier.key_metrics[0]["citation"], 1)
            self.assertEqual(dossier.key_metrics[1]["citation"], 2)
            self.assertIsNone(dossier.key_metrics[2].get("citation"))
            self.assertEqual(dossier.events[0]["citation"], 3)
            self.assertIsNone(dossier.events[-1].get("citation"))

            deep_dive = (
                await wiki_tools._deep_dive_cache(wiki_tools.DeepDiveCacheRequest(symbol="BIMAS"))
            ).output
            self.assertEqual(len(deep_dive.sources), 25)
            self.assertEqual(
                deep_dive.sources[0]["url"], "https://www.bim.com.tr/reports/9m26.pdf#page=4"
            )
            self.assertTrue(all("api.istfin.com" not in s["url"] for s in deep_dive.sources))
            self.assertTrue(all("tradingview.com" not in s["url"] for s in deep_dive.sources))

            before_radar = len(cache.citations)
            radar = (await wiki_tools._news_radar(wiki_tools.NewsRadarRequest())).output
            self.assertEqual(len(cache.citations) - before_radar, 2)
            self.assertEqual(len(radar.active_themes[0]["citations"]), 2)
