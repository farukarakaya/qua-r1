# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

import unittest
from dataclasses import dataclass
from unittest.mock import AsyncMock, patch

from trading_r1.assembly import build_run_registry, builtin_skill_registry, catalog_tool_registry
from trading_r1.providers import get_profile
from trading_r1.runtime.dispatch import dispatch
from trading_r1.runtime.prompts import build_system_prompt
from trading_r1.runtime.skill_registry import SkillSessionState
from trading_r1.runtime.sources import active_source_lines, source_scope
from trading_r1.runtime.taxonomy import classify_issues, classify_skill
from trading_r1.runtime.tool_registry import ToolSessionState
from trading_r1.state.runtime_config import ReaderConfig, RuntimeConfig
from trading_r1.tools.web.cache import FetchCache
from trading_r1.tools.web.search import build_search_spec
from trading_r1.tools.web.search_engines import SearchResult
from trading_r1.tools.web.visit import build_visit_spec
from trading_r1.tools.web.visit_fetch import FetchedPage, _format_pdf_text, is_pdf_url


@dataclass
class _FakeSearchEngine:
    hits: list[SearchResult]
    name: str = "fake"

    async def search(self, query: str, limit: int) -> list[SearchResult]:
        return self.hits[:limit]


class WebPdfVisitAndSearchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.profile = get_profile("vllm-reader", env={})

    def test_is_pdf_url_and_pdf_text_formatting(self) -> None:
        self.assertTrue(is_pdf_url("https://www.enka.com/report/ENKAI_30.09.2026.PDF?dl=1"))
        self.assertTrue(is_pdf_url("https://kap.org.tr/tr/api/BildirimPdf/1694287"))
        self.assertTrue(is_pdf_url("https://www.kap.org.tr/tr/api/file/download/abc123"))
        self.assertFalse(is_pdf_url("https://www.enka.com/en/investor-relations/"))
        self.assertEqual(
            _format_pdf_text(("Cover", "", "Note 5 Billings")),
            "[Page 1]\nCover\n\n[Page 3]\nNote 5 Billings",
        )

    async def test_search_validation_preserves_pdf_urls_without_quick_fetching(self) -> None:
        cache = FetchCache()
        pdf_url = "https://www.epdk.gov.tr/Detay/DownloadDocument/2025_dogalgaz_raporu.pdf"
        html_ok = "https://example.com/article"
        html_wall = "https://example.com/paywall"
        engine = _FakeSearchEngine(
            hits=[
                SearchResult(title="EPDK Report", url=pdf_url, snippet="Natural gas report"),
                SearchResult(title="Good Article", url=html_ok, snippet="Summary"),
                SearchResult(title="Paywalled", url=html_wall, snippet="Locked"),
            ]
        )
        validated_urls: list[str] = []

        async def fake_validator(url: str) -> FetchedPage:
            validated_urls.append(url)
            if url == html_ok:
                return FetchedPage(url=url, text="x" * 300, ok=True)
            return FetchedPage(url=url, text="", ok=False, error="HTTP 403")

        spec = build_search_spec(cache, engine, validator=fake_validator)
        result = await spec.handler(spec.request_schema(queries=["EPDK dogalgaz"]))
        urls = [row["url"] for row in result.payload["results"]]
        self.assertEqual(urls, [pdf_url, html_ok])
        self.assertNotIn(pdf_url, validated_urls)
        self.assertTrue(cache.has_content(html_ok))
        self.assertFalse(cache.has_content(pdf_url))

    async def test_visit_pdf_query_and_verbatim_pages_reuse_cache_and_bypass_reader(self) -> None:
        cache = FetchCache()
        pdf_url = "https://www.enka.com/wp-content/uploads/2026/11/ENKAI_9M26.pdf"
        cache.set_title(pdf_url, "ENKA 9M2026 Interim Report")
        pdf_pages = (
            "Table of Contents\nNote 4 Segment Information p.2\nNote 5 Construction Contracts p.3",
            "Note 4 Segment Information\nInsaat faaliyet kari: 168 USDm; Rental: 204 USDm.",
            "Note 5 Construction Contracts\nBillings in excess of costs rose by $218m in 9M26.",
            "Note 13 Fair Value Hierarchy\nLevel 1 quoted securities totaled $4.30bn.",
        )
        fetch_calls: list[str] = []

        async def fake_fetch(url: str) -> FetchedPage:
            fetch_calls.append(url)
            return FetchedPage(url=url, text=_format_pdf_text(pdf_pages), ok=True, pages=pdf_pages)

        spec = build_visit_spec(cache, self.profile, fetcher=fake_fetch)

        with patch("trading_r1.tools.web.visit.read_page", new_callable=AsyncMock) as mock_reader:
            # 1. Turkish diacritic-insensitive keyword search locates page 2 without reader LLM.
            search_res = await spec.handler(
                spec.request_schema(urls=[pdf_url], query="İnşaat faaliyet karı")
            )
            mock_reader.assert_not_awaited()
            page = search_res.payload["pages"][0]
            self.assertTrue(page["accessible"])
            self.assertEqual(page["page_count"], 4)
            self.assertEqual(page["matched_pages"][0], 2)
            self.assertIn("168 USDm", page["evidence"])

            # 2. Verbatim page-range read hits cache (no second fetch) and cites #page=2.
            read_res = await spec.handler(
                spec.request_schema(urls=[f"{pdf_url}#page=99"], pages="2-3")
            )
            mock_reader.assert_not_awaited()
            self.assertEqual(fetch_calls, [pdf_url])
            read_page_out = read_res.payload["pages"][0]
            self.assertTrue(read_page_out["accessible"])
            self.assertEqual(read_page_out["url"], f"{pdf_url}#page=2")
            self.assertEqual(read_page_out["matched_pages"], [2, 3])
            self.assertIn("--- Page 2 ---", read_page_out["evidence"])
            self.assertIn("--- Page 3 ---", read_page_out["evidence"])
            self.assertIn("$218m", read_page_out["evidence"])
            cite = cache.citations[read_page_out["citation_index"] - 1]
            self.assertEqual(cite.url, f"{pdf_url}#page=2")
            self.assertEqual(cite.title, "ENKA 9M2026 Interim Report, pp. 2-3")

    async def test_visit_pdf_page_validation_errors_and_default_reader_page_count(self) -> None:
        cache = FetchCache()
        pdf_url = "https://example.com/report.pdf"
        html_url = "https://example.com/post"
        big_pdf_url = "https://example.com/big.pdf"
        pdf_pages = tuple(f"Bolum {i} Ozeti\nPage {i} text" for i in range(1, 9))

        async def fake_fetch(url: str) -> FetchedPage:
            if url == html_url:
                return FetchedPage(url=url, text="Plain HTML article body.", ok=True)
            if url == big_pdf_url:
                return FetchedPage(url=url, text="Big", ok=True, pages=("A" * 5_000,))
            return FetchedPage(url=url, text=_format_pdf_text(pdf_pages), ok=True, pages=pdf_pages)

        cfg = RuntimeConfig(
            reader=ReaderConfig(pdf_max_pages_per_read=4, pdf_max_verbatim_chars=2_000)
        )
        spec = build_visit_spec(cache, self.profile, fetcher=fake_fetch, config=cfg)

        for bad_spec, expected_error in (
            ("0", "within 1 to 8"),
            ("5-3", "within 1 to 8"),
            ("1-5", "at most 4"),
            ("abc", "invalid page range"),
        ):
            with self.subTest(bad_spec=bad_spec):
                out = await spec.handler(spec.request_schema(urls=[pdf_url], pages=bad_spec))
                self.assertFalse(out.payload["pages"][0]["accessible"])
                self.assertIn(expected_error, out.payload["pages"][0]["error"])

        html_err = await spec.handler(spec.request_schema(urls=[html_url], pages="1"))
        self.assertFalse(html_err.payload["pages"][0]["accessible"])
        self.assertIn("multi-page PDF", html_err.payload["pages"][0]["error"])

        too_long = await spec.handler(spec.request_schema(urls=[big_pdf_url], pages="1"))
        self.assertFalse(too_long.payload["pages"][0]["accessible"])
        self.assertIn("too long", too_long.payload["pages"][0]["error"])

        # Zero-hit PDF query falls back to page-by-page headings so the agent can jump cleanly.
        miss = await spec.handler(spec.request_schema(urls=[pdf_url], query="nonexistent_term"))
        miss_page = miss.payload["pages"][0]
        self.assertTrue(miss_page["accessible"])
        self.assertEqual(miss_page["matched_pages"], [])
        self.assertIn("p. 1: Bolum 1 Ozeti", miss_page["evidence"])
        self.assertIn("Turkish", miss_page["summary"])

        with patch(
            "trading_r1.tools.web.visit.read_page",
            new=AsyncMock(
                return_value={
                    "accessible": True,
                    "summary": "Summary with [Page 2].",
                    "evidence": "",
                }
            ),
        ):
            summary_out = await spec.handler(spec.request_schema(urls=[pdf_url]))
        self.assertEqual(summary_out.payload["pages"][0]["page_count"], 8)

    def test_active_source_lines_reads_bound_bibliography(self) -> None:
        cache = FetchCache()
        cache.add_citation("https://www.kap.org.tr/tr/Bildirim/100", "KAP Filing")
        self.assertEqual(active_source_lines(), [])
        with source_scope(cache):
            self.assertEqual(
                active_source_lines(),
                ["- [1] KAP Filing (https://www.kap.org.tr/tr/Bildirim/100)"],
            )


class BistDeepDiveSkillTests(unittest.IsolatedAsyncioTestCase):
    async def test_bist_deep_dive_skill_taxonomy_loads_tools_and_surfaces_in_prompt(self) -> None:
        skills = builtin_skill_registry()
        base = catalog_tool_registry()
        self.assertEqual(classify_issues(base, skills), [])

        skill = skills.get("bist-deep-dive")
        self.assertIsNotNone(skill)
        self.assertEqual(classify_skill(skill), ("workflow", "equity"))

        tool_state = ToolSessionState()
        run = build_run_registry(base, skills, tool_state, SkillSessionState(), lambda *_: None)
        loaded = await dispatch("load_skill", {"skills": ["bist-deep-dive"]}, registry=run)
        self.assertTrue(loaded.ok, loaded.text)
        expected = set(skill.requires_tools)
        self.assertEqual(set(loaded.payload["skills"][0]["tools_loaded"]), expected)
        self.assertTrue(
            expected <= {t["function"]["name"] for t in tool_state.visible_schemas(run)}
        )

        prompt = build_system_prompt(base, skill_registry=skills)
        self.assertIn("bist-deep-dive", prompt)
        self.assertIn("read PDF pages verbatim", prompt)

    async def test_consecutive_evidence_rounds_inject_loop_breaker_note(self) -> None:
        from types import SimpleNamespace

        from trading_r1.providers.base import AssistantTurn, ToolCall
        from trading_r1.runtime.loop import _EVIDENCE_LOOP_NOTE, Run
        from trading_r1.runtime.run_state import RunState
        from trading_r1.tools.core.evidence import build_evidence_spec

        tool_state = ToolSessionState()
        registry = catalog_tool_registry()
        registry.register(build_evidence_spec(tool_state.evidence))
        state = RunState(
            messages=[{"role": "user", "content": "check"}],
            wrap_up_at=1e9,
            evidence_from=0,
        )
        run = Run(
            SimpleNamespace(config=RuntimeConfig()),
            state,
            registry,
            tool_state,
            lambda *_: None,
        )
        ev_turn = AssistantTurn(
            content="",
            tool_calls=[ToolCall(id="c1", name="evidence", arguments="{}")],
            finish_reason="tool_calls",
        )
        for _ in range(3):
            await run.tool_step(ev_turn)
        self.assertFalse(any(_EVIDENCE_LOOP_NOTE in str(m.get("content")) for m in state.messages))
        await run.tool_step(ev_turn)
        self.assertTrue(any(_EVIDENCE_LOOP_NOTE in str(m.get("content")) for m in state.messages))

    def test_pdf_table_keeps_year_column_unbroken_and_encodes_non_ascii_uris(self) -> None:
        import io

        import pdfplumber

        from trading_r1.report.pdf import render_pdf
        from trading_r1.report.snapshot import ReportSnapshot, Source

        md = (
            "# NTGAZ\n\n"
            "| Year | Revenue (TRY mn) | EBITDA (TRY mn) | EBIT (TRY mn) | Net profit (TRY mn) "
            "| Volume (mn Sm3) | Revenue (USD mn) | EBITDA (USD mn) |\n"
            "|---|---|---|---|---|---|---|---|\n"
            "| 2021 | 696 | 100 | 58 | 26 | 139.2 | 52 | 8 |\n"
            "| 2025 | 9,884 | 1,698 | 1,521 | 1,120 | 358.9 | 230 | 40 |\n\n"
            "Sector data [1]."
        )
        snap = ReportSnapshot(
            question="NTGAZ deep dive",
            answer=md,
            sources=(
                Source(
                    1,
                    "GAZBİR Aralık 2025 Sektör Raporu",
                    "https://gazbir.org.tr/uploads/file/Aralık-2025-Sektor-Raporu.pdf#page=3",
                ),
            ),
            data=(),
            mode="auto",
            model="glm-5.3",
            created="",
            version="0.1.3",
        )
        pdf_bytes = render_pdf(snap)
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            text = "\n".join(p.extract_text() or "" for p in pdf.pages)
            uris = [a.get("uri") for p in pdf.pages for a in (p.annots or []) if a.get("uri")]
        self.assertIn("2021", text)
        self.assertIn("2025", text)
        self.assertNotIn("Ye\nar", text)
        self.assertTrue(
            any("Aral%C4%B1k-2025-Sektor-Raporu.pdf#page=3" in u for u in uris),
            uris,
        )

    def test_fallback_pdf_title_prefers_filename_or_first_heading(self) -> None:
        from trading_r1.tools.web.visit import _fallback_pdf_title

        self.assertEqual(
            _fallback_pdf_title(
                "https://gazbir.org.tr/uploads/file/Aral%C4%B1k-2025-Sektor-Raporu.pdf",
                ("Page 1",),
            ),
            "Aralık 2025 Sektor Raporu (gazbir.org.tr)",
        )
        self.assertEqual(
            _fallback_pdf_title(
                "https://www.kap.org.tr/tr/api/file/download/4028328ca17e4f5e01",
                ("NATURELGAZ SANAYİ VE TİCARET A.Ş.\n30 Eylül 2026 Faaliyet Raporu",),
            ),
            "NATURELGAZ SANAYİ VE TİCARET A.Ş. (kap.org.tr)",
        )
