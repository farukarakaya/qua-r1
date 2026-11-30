# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

from unittest import TestCase

from trading_r1.report.snapshot import DISCLAIMER, DataRow, ReportSnapshot, Source
from trading_r1.saas.public_sources import market_publications, reader_markdown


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
