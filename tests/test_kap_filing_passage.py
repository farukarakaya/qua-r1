# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Offline acceptance tests for KAP PDF filing retrieval and strict verdict parsing."""

from __future__ import annotations

import datetime as dt
import json
import unittest
from unittest.mock import patch

from scripts.run_evidence_pilot import _parse_verdict
from trading_r1.contract.spec import ToolError
from trading_r1.providers import ModelProfile
from trading_r1.providers.base import AssistantTurn, Completion, ToolCall
from trading_r1.runtime.agent import Agent
from trading_r1.runtime.council import CouncilSpec
from trading_r1.runtime.evidence import EvidenceRecord, EvidenceStore
from trading_r1.runtime.tool_registry import ToolRegistry
from trading_r1.state.runtime_config import CouncilConfig, RuntimeConfig
from trading_r1.tools.data.market import istfin
from trading_r1.tools.web import visit_fetch

_MPARK_PDF_URL = "https://www.kap.org.tr/tr/api/file/download/4028328da17e515f01a1a709cc8e70d3"

_TOC_PAGE = (
    2,
    "İÇİNDEKİLER\n"
    "Dipnot 1 Organizasyon .... 5\n"
    "Dipnot 2 Finansal Tabloların Sunum Esasları .... 8\n"
    "Dipnot 3 İlişkili Taraf Açıklamaları .... 15\n"
    "Dipnot 4 Finansal Borçlar .... 20\n",
)

_NOTE3_SEPT_2026_PAGE = (
    17,
    "MLP SAĞLIK HİZMETLERİ A.Ş. VE BAĞLI ORTAKLIKLARI\n"
    "30 EYLÜL 2026 TARİHİNDE SONA EREN ARA HESAP DÖNEMİNE AİT\n"
    "ÖZET KONSOLİDE FİNANSAL TABLO DİPNOTLARI\n"
    "(Tutarlar aksi belirtilmedikçe bin TL olarak ifade edilmiştir.)\n\n"
    "DİPNOT 3 - İLİŞKİLİ TARAF AÇIKLAMALARI\n"
    "30 Eylül 2026 | Ticari Alacaklar | Ticari Olmayan Kısa Vadeli Alacaklar | Ticari Borçlar\n"
    "Muharrem Usta (Hakim Ortak) | - | 593.616 | -\n"
    "F.O.M. Grup | - | 2.280.000 | -\n"
    "(*) Hakim ortak Muharrem Usta'dan olan ticari olmayan alacaklara piyasa koşullarında "
    "faiz işletilmektedir.\n"
    "15\n",
)

# Preserves the exact September 2026 running header above the December 31, 2025 comparative table.
_NOTE3_DEC_2025_COMPARATIVE_PAGE = (
    18,
    "MLP SAĞLIK HİZMETLERİ A.Ş. VE BAĞLI ORTAKLIKLARI\n"
    "30 EYLÜL 2026 TARİHİNDE SONA EREN ARA HESAP DÖNEMİNE AİT\n"
    "ÖZET KONSOLİDE FİNANSAL TABLO DİPNOTLARI\n"
    "(Tutarlar aksi belirtilmedikçe bin TL olarak ifade edilmiştir.)\n\n"
    "DİPNOT 3 - İLİŞKİLİ TARAF AÇIKLAMALARI (Devamı)\n"
    "31 Aralık 2025 | Ticari Alacaklar | Ticari Olmayan Kısa Vadeli Alacaklar | Ticari Borçlar\n"
    "Muharrem Usta (Hakim Ortak) | - | 515.130 | -\n"
    "16\n",
)


def _profile(name: str, model: str) -> ModelProfile:
    return ModelProfile(
        name=name,
        model=model,
        base_url="https://example.invalid/v1",
        api_key_literal="test-key",
    )


class _ScriptedProvider:
    def __init__(self, *, turns=None, completions=None) -> None:
        self._turns = list(turns or [])
        self._completions = list(completions or [])

    async def generate(self, messages, tools, *, max_tokens, **_kwargs):
        if not self._turns:
            raise AssertionError("Unexpected generate call")
        return self._turns.pop(0)

    async def complete(self, messages, *, max_tokens, response_schema=None):
        if not self._completions:
            raise AssertionError("Unexpected complete call")
        return self._completions.pop(0)


class StrictPilotVerdictParserTests(unittest.TestCase):
    def test_rejects_truncated_and_malformed_verdicts(self) -> None:
        v, reason = _parse_verdict('{"verdict":"supported', finish_reason="length")
        self.assertEqual(v, "invalid_output")
        self.assertIn("length", reason)

        v2, _ = _parse_verdict('{"verdict":"supported', finish_reason="stop")
        self.assertEqual(v2, "invalid_output")

        v3, _ = _parse_verdict("", finish_reason="stop")
        self.assertEqual(v3, "invalid_output")

        v4, reason4 = _parse_verdict(
            '{"verdict": "supported", "reason": "Note 3 p.17 confirms 593.616 bin TL."}',
            finish_reason="stop",
        )
        self.assertEqual(v4, "supported")
        self.assertIn("593.616", reason4)


class IstfinFilingPassageTests(unittest.IsolatedAsyncioTestCase):
    def _news_pages(self) -> dict[int | None, istfin.NewsOutput]:
        cov = istfin.Coverage(queried_from="2026-09-30", queried_to="2026-12-06", narrowed=False)
        page1 = istfin.NewsOutput(
            items=[
                istfin.Disclosure(
                    id=1690100,
                    title="Finansal Rapor 2026/6",
                    type="FR",
                    symbols=["MPARK"],
                    publishedAt="2026-10-02",
                    isUpdate=False,
                    isCorrection=False,
                )
            ],
            next_cursor=2,
            coverage=cov,
        )
        page2 = istfin.NewsOutput(
            items=[
                istfin.Disclosure(
                    id=1692560,
                    title="Finansal Rapor 30.09.2026",
                    type="FR",
                    symbols=["MPARK"],
                    publishedAt="2026-11-04",
                    isUpdate=False,
                    isCorrection=False,
                ),
                istfin.Disclosure(
                    id=1692568,
                    title="Finansal Rapor 30.09.2026 (Düzeltme)",
                    type="FR",
                    symbols=["MPARK"],
                    publishedAt="2026-11-05",
                    isUpdate=True,
                    isCorrection=True,
                ),
            ],
            next_cursor=None,
            coverage=cov,
        )
        return {None: page1, 2: page2}

    def _detail(self, disclosure_id: int, *, with_attachment: bool) -> istfin.DisclosureDetail:
        attachments = (
            [istfin.Attachment(fileName="MPARK_30_09_2026_Finansal_Rapor.pdf", url=_MPARK_PDF_URL)]
            if with_attachment
            else []
        )
        return istfin.DisclosureDetail(
            id=disclosure_id,
            title="Finansal Rapor 30.09.2026",
            type="FR",
            symbols=["MPARK"],
            publishedAt="2026-11-05" if disclosure_id == 1692568 else "2026-11-04",
            isUpdate=disclosure_id == 1692568,
            isCorrection=disclosure_id == 1692568,
            content=[],
            attachments=attachments,
        )

    async def test_follows_cursor_honors_correction_skips_toc_and_prefers_sept_page_17(
        self,
    ) -> None:
        pages_by_cursor = self._news_pages()

        async def fake_fetch_news(req: istfin.NewsRequest) -> istfin.NewsOutput:
            return pages_by_cursor[req.cursor]

        async def fake_fetch_disclosure(did: int) -> istfin.DisclosureDetail:
            return self._detail(did, with_attachment=True)

        async def fake_fetch_pages(_url: str) -> list[tuple[int, str]]:
            return [_TOC_PAGE, _NOTE3_SEPT_2026_PAGE, _NOTE3_DEC_2025_COMPARATIVE_PAGE]

        with (
            patch.object(istfin, "fetch_news", side_effect=fake_fetch_news),
            patch.object(istfin, "fetch_disclosure", side_effect=fake_fetch_disclosure),
            patch.object(istfin, "fetch_pdf_pages", side_effect=fake_fetch_pages),
        ):
            res = await istfin._filing_passage(
                istfin.FilingPassageRequest(
                    symbol="MPARK.IS",
                    period=dt.date(2026, 9, 30),
                    query="ilişkili taraf",
                    as_of=dt.date(2026, 12, 6),
                )
            )

        out = res.output
        self.assertEqual(out.disclosure_id, 1692568)
        self.assertTrue(out.is_correction)
        self.assertEqual(out.units, "bin TL")
        # TOC page 2 excluded; Sept 30, 2026 PDF page 17 matched and ranked ahead of p.18.
        self.assertEqual(out.matches[0].pdf_page, 17)
        self.assertEqual(out.matches[0].printed_page, 15)
        self.assertTrue(out.matches[0].period_matched)
        self.assertIn("Ticari Olmayan Kısa Vadeli Alacaklar", out.matches[0].passage)
        self.assertIn("593.616", out.matches[0].passage)
        self.assertIn("Muharrem Usta", out.matches[0].passage)
        self.assertIn("faiz işletilmektedir", out.matches[0].passage)
        self.assertEqual(out.matches[1].pdf_page, 18)
        self.assertFalse(out.matches[1].period_matched)
        self.assertNotIn(2, [m.pdf_page for m in out.matches])

    async def test_historical_quarter_behind_eight_more_recent_financial_reports(self) -> None:
        listing = self._news_pages()[2]
        current = listing.items[-1]
        newer = [
            current.model_copy(
                update={"id": 1800000 + i, "title": "Finansal Rapor", "published_at": "2027-03-01"}
            )
            for i in range(9)
        ]

        async def detail(did):
            report = self._detail(did, with_attachment=True)
            if did >= 1800000:
                return report.model_copy(update={"title": "Finansal Rapor 31.12.2026"})
            return report

        with (
            patch.object(
                istfin,
                "fetch_news",
                return_value=listing.model_copy(update={"items": [*newer, current]}),
            ),
            patch.object(istfin, "fetch_disclosure", side_effect=detail),
            patch.object(istfin, "fetch_pdf_pages", return_value=[_NOTE3_SEPT_2026_PAGE]),
        ):
            result = await istfin._filing_passage(
                istfin.FilingPassageRequest(
                    symbol="MPARK.IS", period=dt.date(2026, 9, 30), query="Muharrem Usta"
                )
            )
        self.assertEqual(result.output.disclosure_id, current.id)

    async def test_comparative_page_with_sept_running_header_stays_unmatched_at_tool_boundary(
        self,
    ) -> None:
        pages_by_cursor = self._news_pages()

        async def fake_fetch_news(req: istfin.NewsRequest) -> istfin.NewsOutput:
            return pages_by_cursor[req.cursor]

        async def fake_fetch_disclosure(did: int) -> istfin.DisclosureDetail:
            return self._detail(did, with_attachment=True)

        async def fake_fetch_pages(_url: str) -> list[tuple[int, str]]:
            return [_TOC_PAGE, _NOTE3_DEC_2025_COMPARATIVE_PAGE]

        with (
            patch.object(istfin, "fetch_news", side_effect=fake_fetch_news),
            patch.object(istfin, "fetch_disclosure", side_effect=fake_fetch_disclosure),
            patch.object(istfin, "fetch_pdf_pages", side_effect=fake_fetch_pages),
        ):
            res = await istfin._filing_passage(
                istfin.FilingPassageRequest(
                    symbol="MPARK.IS",
                    period=dt.date(2026, 9, 30),
                    query="ilişkili taraf",
                    as_of=dt.date(2026, 12, 6),
                )
            )

        out = res.output
        self.assertEqual(len(out.matches), 1)
        self.assertEqual(out.matches[0].pdf_page, 18)
        # Even though "30 EYLÜL 2026" is in the running header, the table is dated 31 Aralık 2025.
        self.assertFalse(out.matches[0].period_matched)
        self.assertIn("515.130", out.matches[0].passage)

    async def test_missing_attachment_on_authoritative_correction_never_falls_back_to_original(
        self,
    ) -> None:
        pages_by_cursor = self._news_pages()

        async def fake_fetch_news(req: istfin.NewsRequest) -> istfin.NewsOutput:
            return pages_by_cursor[req.cursor]

        async def fake_fetch_disclosure(did: int) -> istfin.DisclosureDetail:
            # Correction 1692568 lacks an attachment while superseded 1692560 still has one.
            return self._detail(did, with_attachment=(did != 1692568))

        with (
            patch.object(istfin, "fetch_news", side_effect=fake_fetch_news),
            patch.object(istfin, "fetch_disclosure", side_effect=fake_fetch_disclosure),
            self.assertRaises(ToolError) as ctx,
        ):
            await istfin._filing_passage(
                istfin.FilingPassageRequest(
                    symbol="MPARK.IS",
                    period=dt.date(2026, 9, 30),
                    query="ilişkili taraf",
                    as_of=dt.date(2026, 12, 6),
                )
            )

        msg = str(ctx.exception)
        self.assertIn("MPARK", msg)
        self.assertIn("2026-09-30", msg)
        self.assertIn("1692568", msg)
        self.assertIn("Missing PDF attachment", msg)

    async def test_rejects_wrong_period_filing_with_requested_date_only_in_comparative(
        self,
    ) -> None:
        cov = istfin.Coverage(queried_from="2026-09-30", queried_to="2027-03-10", narrowed=False)
        annual = istfin.NewsOutput(
            items=[
                istfin.Disclosure(
                    id=1700001,
                    title="Finansal Rapor",
                    type="FR",
                    symbols=["MPARK"],
                    publishedAt="2027-03-01",
                    isUpdate=False,
                    isCorrection=False,
                )
            ],
            next_cursor=None,
            coverage=cov,
        )

        async def fake_fetch_news(_req: istfin.NewsRequest) -> istfin.NewsOutput:
            return annual

        async def fake_fetch_disclosure(did: int) -> istfin.DisclosureDetail:
            return istfin.DisclosureDetail(
                id=did,
                title="Finansal Rapor",
                type="FR",
                symbols=["MPARK"],
                publishedAt="2027-03-01",
                isUpdate=False,
                isCorrection=False,
                content=[],
                attachments=[
                    istfin.Attachment(fileName="MPARK_Finansal_Rapor.pdf", url=_MPARK_PDF_URL)
                ],
            )

        async def fake_fetch_pages(_url: str) -> list[tuple[int, str]]:
            return [
                (1, "MLP SAĞLIK HİZMETLERİ A.Ş.\n31 ARALIK 2026 FİNANSAL TABLOLARI\n"),
                (4, "Karşılaştırmalı Dönem: 30 Eylül 2026 | İlişkili Taraf\n"),
            ]

        with (
            patch.object(istfin, "fetch_news", side_effect=fake_fetch_news),
            patch.object(istfin, "fetch_disclosure", side_effect=fake_fetch_disclosure),
            patch.object(istfin, "fetch_pdf_pages", side_effect=fake_fetch_pages),
            self.assertRaises(ToolError),
        ):
            await istfin._filing_passage(
                istfin.FilingPassageRequest(
                    symbol="MPARK.IS",
                    period=dt.date(2026, 9, 30),
                    query="ilişkili taraf",
                    as_of=dt.date(2027, 3, 10),
                )
            )

    def test_long_table_excerpt_centers_on_matching_row_and_preserves_headers_and_footnote(
        self,
    ) -> None:
        filler = "\n".join(
            f"Diğer İlişkili Şirket {i:02d} A.Ş. | {i * 100} | - | {i * 50}" for i in range(1, 70)
        )
        long_page = (
            17,
            "MLP SAĞLIK HİZMETLERİ A.Ş. VE BAĞLI ORTAKLIKLARI\n"
            "30 EYLÜL 2026 TARİHİNDE SONA EREN ARA HESAP DÖNEMİNE AİT\n"
            "ÖZET KONSOLİDE FİNANSAL TABLO DİPNOTLARI\n"
            "(Tutarlar aksi belirtilmedikçe bin TL olarak ifade edilmiştir.)\n\n"
            "DİPNOT 3 - İLİŞKİLİ TARAF AÇIKLAMALARI\n"
            "30 Eylül 2026 | Ticari Alacaklar | "
            "Ticari Olmayan Kısa Vadeli Alacaklar | Ticari Borçlar\n"
            f"{filler}\n"
            "Muharrem Usta (Hakim Ortak) | - | 593.616 | -\n"
            "(*) Hakim ortak Muharrem Usta'dan olan ticari olmayan alacaklara piyasa koşullarında "
            "faiz işletilmektedir.\n"
            "15\n",
        )
        self.assertGreater(len(long_page[1]), 3_000)
        _, matches = istfin._extract_filing_passages(
            [long_page],
            query="Muharrem Usta",
            period=dt.date(2026, 9, 30),
        )
        self.assertEqual(len(matches), 1)
        m = matches[0]
        self.assertTrue(m.period_matched)
        self.assertLessEqual(len(m.passage), istfin._MAX_PASSAGE_CHARS)
        self.assertIn("bin TL", m.passage)
        self.assertIn("30 Eylül 2026", m.passage)
        self.assertIn("Ticari Olmayan Kısa Vadeli Alacaklar", m.passage)
        self.assertIn("Muharrem Usta", m.passage)
        self.assertIn("593.616", m.passage)
        self.assertIn("faiz işletilmektedir", m.passage)

    async def test_attachment_fetch_uses_protected_path_for_private_and_oversized_responses(
        self,
    ) -> None:
        with (
            patch.object(
                istfin,
                "fetch_pdf_pages",
                side_effect=visit_fetch.BlockedAddressError("127.0.0.1"),
            ),
            self.assertRaises(ToolError) as blocked_ctx,
        ):
            await istfin._fetch_attachment_pages("http://127.0.0.1/secret.pdf")
        self.assertIn("non-public", str(blocked_ctx.exception))

        with (
            patch.object(
                istfin,
                "fetch_pdf_pages",
                side_effect=visit_fetch.ResponseTooLargeError("too large"),
            ),
            self.assertRaises(ToolError) as size_ctx,
        ):
            await istfin._fetch_attachment_pages(_MPARK_PDF_URL)
        self.assertIn("maximum allowed download size", str(size_ctx.exception))

        # Verify fetch_pdf_pages rejects loopback addresses and runs parsing on _parse worker.
        with self.assertRaises(visit_fetch.BlockedAddressError):
            await visit_fetch.fetch_pdf_pages("http://127.0.0.1/secret.pdf", timeout=5.0)

        parse_calls: list[object] = []

        async def fake_stream(_url: str, *, timeout: float, max_bytes: int):
            return 200, b"%PDF-1.4 fake", "application/pdf", "utf-8"

        async def fake_parse(fn, *args):
            parse_calls.append(fn)
            return [(1, "ok")]

        with (
            patch.object(visit_fetch, "_stream_public_bytes", side_effect=fake_stream),
            patch.object(visit_fetch, "_parse", side_effect=fake_parse),
        ):
            pages = await visit_fetch.fetch_pdf_pages(_MPARK_PDF_URL)
        self.assertEqual(pages, [(1, "ok")])
        self.assertEqual(parse_calls, [visit_fetch.extract_pdf_pages])

    async def test_prefers_finansal_rapor_over_later_faaliyet_and_sorumluluk_and_picks_tr_pdf(
        self,
    ) -> None:
        cov = istfin.Coverage(queried_from="2026-09-30", queried_to="2026-12-07", narrowed=False)
        same_day = istfin.NewsOutput(
            items=[
                istfin.Disclosure(
                    id=1692585,
                    title="Sorumluluk Beyanı (Konsolide)",
                    type="FR",
                    symbols=["MPARK"],
                    publishedAt="2026-11-04T15:18:41.000Z",
                    isUpdate=False,
                    isCorrection=False,
                ),
                istfin.Disclosure(
                    id=1692574,
                    title="Faaliyet Raporu (Konsolide)",
                    type="FR",
                    symbols=["MPARK"],
                    publishedAt="2026-11-04T15:17:49.000Z",
                    isUpdate=False,
                    isCorrection=False,
                ),
                istfin.Disclosure(
                    id=1692568,
                    title="Finansal Rapor",
                    type="FR",
                    symbols=["MPARK"],
                    publishedAt="2026-11-04T15:17:08.000Z",
                    isUpdate=False,
                    isCorrection=False,
                ),
            ],
            next_cursor=None,
            coverage=cov,
        )

        async def fake_fetch_news(_req: istfin.NewsRequest) -> istfin.NewsOutput:
            return same_day

        async def fake_fetch_disclosure(did: int) -> istfin.DisclosureDetail:
            if did == 1692568:
                return istfin.DisclosureDetail(
                    id=1692568,
                    title="Finansal Rapor",
                    type="FR",
                    symbols=["MPARK"],
                    publishedAt="2026-11-04T15:17:08.000Z",
                    isUpdate=False,
                    isCorrection=False,
                    content=[],
                    attachments=[
                        istfin.Attachment(
                            fileName="MLP Care 30.09.2026 (EN).pdf",
                            url="https://www.kap.org.tr/tr/api/file/download/en-pdf",
                        ),
                        istfin.Attachment(
                            fileName="MLP Care 30.09.2026 (TR).pdf",
                            url=_MPARK_PDF_URL,
                        ),
                    ],
                )
            return self._detail(did, with_attachment=True)

        fetched_urls: list[str] = []

        async def fake_fetch_pages(url: str) -> list[tuple[int, str]]:
            fetched_urls.append(url)
            return [_TOC_PAGE, _NOTE3_SEPT_2026_PAGE]

        with (
            patch.object(istfin, "fetch_news", side_effect=fake_fetch_news),
            patch.object(istfin, "fetch_disclosure", side_effect=fake_fetch_disclosure),
            patch.object(istfin, "fetch_pdf_pages", side_effect=fake_fetch_pages),
        ):
            res = await istfin._filing_passage(
                istfin.FilingPassageRequest(
                    symbol="MPARK.IS",
                    period=dt.date(2026, 9, 30),
                    query="ilişkili taraf",
                    as_of=dt.date(2026, 12, 7),
                )
            )

        self.assertEqual(res.output.disclosure_id, 1692568)
        self.assertEqual(res.output.attachment_name, "MLP Care 30.09.2026 (TR).pdf")
        self.assertEqual(fetched_urls, [_MPARK_PDF_URL])

    async def test_mpark_three_outcomes_through_council_trace(self) -> None:
        filing_spec = next(
            s for s in istfin.ISTFIN_SPECS if s.name == "data_market_istfin_filing_passage"
        )
        pages_by_cursor = self._news_pages()

        async def fake_fetch_news(req: istfin.NewsRequest) -> istfin.NewsOutput:
            return pages_by_cursor[req.cursor]

        async def fake_fetch_disclosure_with_att(did: int) -> istfin.DisclosureDetail:
            return self._detail(did, with_attachment=True)

        async def fake_fetch_disclosure_no_att(did: int) -> istfin.DisclosureDetail:
            return self._detail(did, with_attachment=False)

        analyst = _profile("analyst", "model-analyst")
        reviewer = _profile("reviewer", "model-reviewer")
        chair = _profile("chair", "model-chair")

        # Outcome 1: September attachment available -> resolves only the related-party check
        # (citing PDF page 17 and dispatcher-assigned e2), keeping audit_opinion unresolved.
        reg_ok = ToolRegistry()
        reg_ok.register(filing_spec)
        p_analyst_1 = _ScriptedProvider(
            turns=[AssistantTurn(content="Draft picks MPARK.", finish_reason="stop")]
        )
        p_rev_1 = _ScriptedProvider(
            completions=[
                Completion(
                    text=(
                        "Check MPARK Note 3.\n\n## Follow-Up Checks\n"
                        "- MPARK: check 2026-09-30 related-party receivables\n"
                        "- MPARK_AUDIT: verify FY2025 independent audit opinion\n"
                    )
                )
            ]
        )
        p_chair_1 = _ScriptedProvider(
            turns=[
                AssistantTurn(
                    content="",
                    tool_calls=[
                        ToolCall(
                            id="v1",
                            name="data_market_istfin_filing_passage",
                            arguments=json.dumps(
                                {
                                    "symbol": "MPARK.IS",
                                    "period": "2026-09-30",
                                    "query": "ilişkili taraf",
                                }
                            ),
                        )
                    ],
                    finish_reason="tool_calls",
                ),
                AssistantTurn(
                    content=(
                        "CHECK 1: resolved | evidence=e2 | passage="
                        "Muharrem Usta (Hakim Ortak) | - | 593.616 | -\n"
                        "CHECK 2: unresolved | evidence=none | passage=FY2025 audit opinion not "
                        "in interim filing.\n"
                    ),
                    finish_reason="stop",
                ),
            ],
            completions=[Completion(text="MPARK blocked pending related-party review (p.17).")],
        )
        providers_1 = {"analyst": p_analyst_1, "reviewer": p_rev_1, "chair": p_chair_1}

        async def pages_full(_url: str) -> list[tuple[int, str]]:
            return [_TOC_PAGE, _NOTE3_SEPT_2026_PAGE, _NOTE3_DEC_2025_COMPARATIVE_PAGE]

        with (
            patch.object(istfin, "fetch_news", side_effect=fake_fetch_news),
            patch.object(
                istfin,
                "fetch_disclosure",
                side_effect=fake_fetch_disclosure_with_att,
            ),
            patch.object(istfin, "fetch_pdf_pages", side_effect=pages_full),
            patch(
                "trading_r1.runtime.agent.provider_for",
                side_effect=lambda p, c: providers_1[p.name],
            ),
            patch(
                "trading_r1.runtime.model_call.provider_for",
                side_effect=lambda p, c: providers_1[p.name],
            ),
        ):
            agent_1 = Agent(
                profile=analyst,
                registry=reg_ok,
                config=RuntimeConfig(),
                evidence=EvidenceStore(
                    [
                        EvidenceRecord(
                            id="e1",
                            tool="data_market_bist_dossier",
                            args={"symbol": "MPARK"},
                            payload={},
                            output="MPARK dossier.",
                        )
                    ]
                ),
                council=CouncilSpec(
                    reviewers=(reviewer,),
                    chairman=chair,
                    config=CouncilConfig(enabled=True, reviewers=["reviewer"], chairman="chair"),
                ),
            )
            traj_1 = await agent_1.run("Check MPARK 2026-09-30 related-party receivables")

        trace_1 = traj_1["council_trace"]
        self.assertEqual(trace_1["verification_status"], "partial")
        self.assertEqual(trace_1["verified_evidence_ids"], ["e2"])
        self.assertEqual(trace_1["follow_up_outcomes"][0]["status"], "resolved")
        self.assertEqual(trace_1["follow_up_outcomes"][0]["evidence_id"], "e2")
        self.assertIn("593.616", trace_1["follow_up_outcomes"][0]["passage"])
        self.assertEqual(trace_1["follow_up_outcomes"][1]["status"], "unresolved")
        ev1 = agent_1.evidence.get("e2")
        self.assertIsNotNone(ev1)
        self.assertTrue(ev1.payload["matches"][0]["period_matched"])
        self.assertEqual(ev1.payload["matches"][0]["pdf_page"], 17)

        # Outcome 2: Only December 2025 comparative (with Sept 2026 running header) + TOC pages ->
        # tool itself reports period_matched=False and check stays unresolved.
        reg_comp = ToolRegistry()
        reg_comp.register(filing_spec)
        p_analyst_comp = _ScriptedProvider(
            turns=[AssistantTurn(content="Draft picks MPARK.", finish_reason="stop")]
        )
        p_rev_comp = _ScriptedProvider(
            completions=[
                Completion(
                    text=(
                        "Check MPARK Note 3.\n\n## Follow-Up Checks\n"
                        "- MPARK: check 2026-09-30 related-party receivables\n"
                    )
                )
            ]
        )
        p_chair_comp = _ScriptedProvider(
            turns=[
                AssistantTurn(
                    content="",
                    tool_calls=[
                        ToolCall(
                            id="v1",
                            name="data_market_istfin_filing_passage",
                            arguments=json.dumps(
                                {
                                    "symbol": "MPARK.IS",
                                    "period": "2026-09-30",
                                    "query": "ilişkili taraf",
                                }
                            ),
                        )
                    ],
                    finish_reason="tool_calls",
                ),
                AssistantTurn(
                    content=(
                        "CHECK 1: resolved | evidence=e2 | passage="
                        "Muharrem Usta (Hakim Ortak) | - | 515.130 | -\n"
                    ),
                    finish_reason="stop",
                ),
            ],
            completions=[Completion(text="MPARK 2026-09-30 receivable remains unresolved.")],
        )
        providers_comp = {
            "analyst": p_analyst_comp,
            "reviewer": p_rev_comp,
            "chair": p_chair_comp,
        }

        async def pages_comp(_url: str) -> list[tuple[int, str]]:
            return [_TOC_PAGE, _NOTE3_DEC_2025_COMPARATIVE_PAGE]

        with (
            patch.object(istfin, "fetch_news", side_effect=fake_fetch_news),
            patch.object(
                istfin,
                "fetch_disclosure",
                side_effect=fake_fetch_disclosure_with_att,
            ),
            patch.object(istfin, "fetch_pdf_pages", side_effect=pages_comp),
            patch(
                "trading_r1.runtime.agent.provider_for",
                side_effect=lambda p, c: providers_comp[p.name],
            ),
            patch(
                "trading_r1.runtime.model_call.provider_for",
                side_effect=lambda p, c: providers_comp[p.name],
            ),
        ):
            agent_comp = Agent(
                profile=analyst,
                registry=reg_comp,
                config=RuntimeConfig(),
                evidence=EvidenceStore(
                    [
                        EvidenceRecord(
                            id="e1",
                            tool="data_market_bist_dossier",
                            args={"symbol": "MPARK"},
                            payload={},
                            output="MPARK dossier.",
                        )
                    ]
                ),
                council=CouncilSpec(
                    reviewers=(reviewer,),
                    chairman=chair,
                    config=CouncilConfig(enabled=True, reviewers=["reviewer"], chairman="chair"),
                ),
            )
            traj_comp = await agent_comp.run("Check MPARK 2026-09-30 related-party receivables")

        trace_comp = traj_comp["council_trace"]
        self.assertEqual(trace_comp["verification_status"], "unresolved")
        self.assertEqual(trace_comp["follow_up_outcomes"][0]["status"], "unresolved")
        self.assertEqual(trace_comp["follow_up_outcomes"][0]["passage"], "")
        ev_comp = agent_comp.evidence.get("e2")
        self.assertIsNotNone(ev_comp)
        self.assertFalse(ev_comp.payload["matches"][0]["period_matched"])
        self.assertEqual(ev_comp.payload["matches"][0]["pdf_page"], 18)

        # Outcome 3: Attachment withheld -> tool fails explicitly; check stays unresolved.
        reg_missing = ToolRegistry()
        reg_missing.register(filing_spec)
        p_analyst_2 = _ScriptedProvider(
            turns=[AssistantTurn(content="Draft picks MPARK.", finish_reason="stop")]
        )
        p_rev_2 = _ScriptedProvider(
            completions=[
                Completion(
                    text=(
                        "Check MPARK Note 3.\n\n## Follow-Up Checks\n"
                        "- MPARK: check 2026-09-30 related-party receivables\n"
                    )
                )
            ]
        )
        p_chair_2 = _ScriptedProvider(
            turns=[
                AssistantTurn(
                    content="",
                    tool_calls=[
                        ToolCall(
                            id="v1",
                            name="data_market_istfin_filing_passage",
                            arguments=json.dumps(
                                {
                                    "symbol": "MPARK.IS",
                                    "period": "2026-09-30",
                                    "query": "ilişkili taraf",
                                }
                            ),
                        )
                    ],
                    finish_reason="tool_calls",
                ),
                AssistantTurn(
                    content=(
                        "CHECK 1: unresolved | evidence=none | passage=Missing PDF attachment "
                        "for MPARK 2026-09-30 (disclosure_id=1692568).\n"
                    ),
                    finish_reason="stop",
                ),
            ],
            completions=[Completion(text="MPARK related-party check remains unresolved.")],
        )
        providers_2 = {"analyst": p_analyst_2, "reviewer": p_rev_2, "chair": p_chair_2}

        with (
            patch.object(istfin, "fetch_news", side_effect=fake_fetch_news),
            patch.object(
                istfin,
                "fetch_disclosure",
                side_effect=fake_fetch_disclosure_no_att,
            ),
            patch(
                "trading_r1.runtime.agent.provider_for",
                side_effect=lambda p, c: providers_2[p.name],
            ),
            patch(
                "trading_r1.runtime.model_call.provider_for",
                side_effect=lambda p, c: providers_2[p.name],
            ),
        ):
            agent_2 = Agent(
                profile=analyst,
                registry=reg_missing,
                config=RuntimeConfig(),
                evidence=EvidenceStore(
                    [
                        EvidenceRecord(
                            id="e1",
                            tool="data_market_bist_dossier",
                            args={"symbol": "MPARK"},
                            payload={},
                            output="MPARK dossier.",
                        )
                    ]
                ),
                council=CouncilSpec(
                    reviewers=(reviewer,),
                    chairman=chair,
                    config=CouncilConfig(enabled=True, reviewers=["reviewer"], chairman="chair"),
                ),
            )
            traj_2 = await agent_2.run("Check MPARK 2026-09-30 related-party receivables")

        trace_2 = traj_2["council_trace"]
        self.assertEqual(trace_2["verification_status"], "unresolved")
        self.assertEqual(trace_2["follow_up_outcomes"][0]["status"], "unresolved")
        self.assertIsNone(trace_2["follow_up_outcomes"][0]["evidence_id"])
        self.assertFalse(traj_2["tool_log"][0]["ok"])
        unresolved_reason = trace_2["follow_up_outcomes"][0]["passage"]
        self.assertIn("MPARK", unresolved_reason)
        self.assertIn("2026-09-30", unresolved_reason)
        self.assertIn("1692568", unresolved_reason)
        self.assertIn("Missing PDF attachment", unresolved_reason)


if __name__ == "__main__":
    unittest.main()
