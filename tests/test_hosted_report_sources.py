# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

from unittest import TestCase

from trading_r1.report.snapshot import DISCLAIMER, DataRow, ReportSnapshot, Source
from trading_r1.saas.public_sources import market_publications, reader_markdown
from trading_r1.tools.web.cache import Citation
from trading_r1.tools.web.references import validate_and_append_references


class HostedReportSourcesTest(TestCase):
    def test_legacy_report_keeps_author_data_and_clickable_citation(self):
        answer = "## Data\n\nRevenue increased [2]."
        snapshot = ReportSnapshot(
            "",
            answer,
            (Source(2, "Filing", "https://www.kap.org.tr/"),),
            (DataRow("e1", "calc()", "", "", True),),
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
        self.assertNotIn("calc()", download)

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
