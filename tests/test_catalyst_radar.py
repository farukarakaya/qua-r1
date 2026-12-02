# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock, patch

from sqlalchemy.dialects import postgresql as pg

from trading_r1.assembly import builtin_skill_registry, catalog_tool_registry
from trading_r1.providers import ModelProfile
from trading_r1.providers.base import Completion
from trading_r1.runtime.taxonomy import classify_issues
from trading_r1.saas.config import DEFAULT_PILOT_TOOLS, DEFAULT_WIKI_NEWS_FEEDS, HostedConfig
from trading_r1.saas.engine import EngineRunRequest, HostedResearchEngine
from trading_r1.saas.wiki import jobs, query, radar
from trading_r1.saas.wiki.crawler import parse_rss_feed
from trading_r1.tools.data.market import wiki as wiki_tool

NOW = datetime(2026, 12, 2, 9, 30, tzinfo=UTC)


def _rss(item: str) -> str:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Feed</title>{item}</channel></rss>"""


def _candidate(revision_id: str, commit_seq: int, *, title: str = "Policy move") -> dict:
    return {
        "source_revision_id": revision_id,
        "commit_seq": commit_seq,
        "published_at": "2026-12-02T09:00:00+03:00",
        "title": title,
        "excerpt": "A macro wire story.",
        "url": f"https://www.example.com/{revision_id}",
        "source": "example.com",
    }


def _theme(theme_id: str, *, expires_at: str = "2026-12-20", revision_id: str = "r1") -> dict:
    return {
        "id": theme_id,
        "title": f"{theme_id} title",
        "summary": f"{theme_id} summary",
        "status": "confirmed_policy",
        "first_seen": "2026-11-20",
        "last_updated": "2026-12-01",
        "expires_at": expires_at,
        "sectors": ["banking"],
        "transmission_channel": "funding costs",
        "source_revision_ids": [revision_id],
    }


def _catalyst(
    catalyst_id: str, *, published_at: str = "2026-12-01", revision_id: str = "r1"
) -> dict:
    return {
        "id": catalyst_id,
        "title": f"{catalyst_id} title",
        "summary": f"{catalyst_id} summary",
        "status": "reported_statement",
        "published_at": published_at,
        "sectors": ["energy"],
        "transmission_channel": "input costs",
        "source_revision_ids": [revision_id],
    }


class _NewsRows:
    def __init__(self, rows: list[dict]):
        self._rows = rows

    def mappings(self):
        return self

    def __iter__(self):
        return iter(self._rows)


class _FakeConn:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _FakeEngine:
    def connect(self):
        return _FakeConn()

    def begin(self):
        return _FakeConn()


class _StubCurator(radar.CatalystRadarCurator):
    def __init__(self, *, response=None, error: Exception | None = None):
        super().__init__(_FakeEngine(), now=NOW)
        self.response = response
        self.error = error
        self.calls = 0

    async def _ask(self, candidates, current):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.response


class RssFeedTests(unittest.TestCase):
    def test_standard_rss_feeds_keep_their_full_excerpts(self):
        oil_text = "Oil market " * 55
        cnbce_text = "Piyasa " * 90
        fixtures = (
            (
                "https://www.bloomberght.com/rss",
                _rss(
                    """
                    <item>
                      <title><![CDATA[TCMB faiz karari]]></title>
                      <link>https://www.bloomberght.com/tcmb-faiz</link>
                      <pubDate>Tue, 02 Dec 2026 09:00:00 +0300</pubDate>
                      <description><![CDATA[<p>Merkez Bankasi <b>politika faizini</b>
                      sabit tuttu.</p>]]></description>
                    </item>
                    """
                ),
                "Merkez Bankasi politika faizini sabit tuttu.",
            ),
            (
                "https://www.aa.com.tr/tr/rss/default?cat=ekonomi",
                _rss(
                    """
                    <item>
                      <title><![CDATA[Sanayi uretimi artti]]></title>
                      <link>https://www.aa.com.tr/tr/ekonomi/sanayi</link>
                      <pubDate>Tue, 02 Dec 2026 08:30:00 +0300</pubDate>
                      <description><![CDATA[<p>Takvim etkisinden arindirilmis sanayi uretimi
                      yuzde 2 artti.</p>]]></description>
                    </item>
                    """
                ),
                "Takvim etkisinden arindirilmis sanayi uretimi yuzde 2 artti.",
            ),
            (
                "https://oilprice.com/rss/main",
                _rss(
                    f"""
                    <item>
                      <title>Brent climbs on supply cuts</title>
                      <link>https://oilprice.com/Latest-Energy-News/brent</link>
                      <pubDate>Tue, 02 Dec 2026 07:00:00 GMT</pubDate>
                      <description><![CDATA[<p>{oil_text}</p>]]></description>
                    </item>
                    """
                ),
                "Oil market " * 55,
            ),
            (
                "https://www.cnbce.com/rss",
                _rss(
                    f"""
                    <item>
                      <title>Borsa gunu yukselisle kapatti</title>
                      <link>https://www.cnbce.com/borsa</link>
                      <pubDate>Tue, 02 Dec 2026 18:00:00 +0300</pubDate>
                      <content:encoded><![CDATA[<p>{cnbce_text}</p>]]></content:encoded>
                    </item>
                    """
                ).replace(
                    "<rss ", '<rss xmlns:content="http://purl.org/rss/1.0/modules/content/" '
                ),
                "Piyasa " * 90,
            ),
        )
        for feed_url, xml, expected in fixtures:
            with self.subTest(feed=feed_url):
                [article] = parse_rss_feed(xml, feed_url=feed_url, fetched_at=NOW)
                self.assertEqual(article.excerpt, expected.strip())
                if feed_url in ("https://oilprice.com/rss/main", "https://www.cnbce.com/rss"):
                    self.assertGreater(len(article.excerpt), 500)

    def test_excerpts_still_stop_at_the_new_limit(self):
        long_text = "x" * 1200
        [article] = parse_rss_feed(
            _rss(
                f"""
                <item>
                  <title>Long description</title>
                  <link>https://www.cnbce.com/long</link>
                  <description>{long_text}</description>
                </item>
                """
            ),
            feed_url="https://www.cnbce.com/rss",
            fetched_at=NOW,
        )
        self.assertEqual(len(article.excerpt), 800)


class RadarPromptTests(unittest.TestCase):
    def test_prompt_is_compact_and_keeps_the_epistemic_guardrails(self):
        themes = [_theme("theme-a"), _theme("theme-b")]
        catalysts = [
            {
                "id": "fresh-a",
                "title": "Fresh catalyst",
                "summary": "A new sector policy was reported.",
                "status": "reported_statement",
                "published_at": "2026-12-02",
                "sectors": ["energy"],
                "transmission_channel": "input costs",
                "source_revision_ids": ["r2"],
            }
        ]
        prompt = radar.render_catalyst_prompt(themes, catalysts, NOW)
        self.assertIn("Europe/Istanbul", prompt)
        self.assertIn("leads, not cited facts", prompt)
        self.assertIn("data_market_news_radar", prompt)
        self.assertIn("confirmed policy", prompt)
        self.assertIn("base, downside and upside", prompt)
        self.assertIn("[2026-12-02 | reported_statement | energy]", prompt)
        self.assertLess(len(prompt), 3500)
        for forbidden in ("\u2014", "\u2013", "\u00b7"):
            self.assertNotIn(forbidden, prompt)

    def test_empty_radar_renders_no_prompt(self):
        self.assertEqual(radar.render_catalyst_prompt([], [], NOW), "")


class RadarCurationTests(unittest.IsolatedAsyncioTestCase):
    async def test_no_new_commits_and_no_expired_themes_skip_the_model(self):
        current = {
            "last_commit_seq": 10,
            "active_themes": [_theme("old")],
            "fresh_catalysts": [],
        }
        curator = _StubCurator(response={})
        with (
            patch.object(query, "read_catalyst_radar", AsyncMock(return_value=current)),
            patch.object(
                radar, "_recent_news_candidates", AsyncMock(return_value=[_candidate("r1", 10)])
            ),
            patch.object(radar, "_save_success", AsyncMock()) as save_success,
            patch.object(radar, "_save_failure", AsyncMock()),
        ):
            result = await curator.curate()
        self.assertEqual(curator.calls, 0)
        save_success.assert_not_awaited()
        self.assertEqual(result.active_themes, 1)
        self.assertIsNone(result.error)

    async def test_expired_themes_and_stale_catalysts_prune_without_the_model(self):
        current = {
            "last_commit_seq": 10,
            "active_themes": [_theme("expired", expires_at="2026-12-02")],
            "fresh_catalysts": [_catalyst("stale", published_at="2026-11-28")],
            "rendered_prompt": "old prompt",
        }
        curator = _StubCurator(response={})
        with (
            patch.object(query, "read_catalyst_radar", AsyncMock(return_value=current)),
            patch.object(
                radar, "_recent_news_candidates", AsyncMock(return_value=[_candidate("r1", 10)])
            ),
            patch.object(radar, "_save_success", AsyncMock()) as save_success,
            patch.object(radar, "_save_failure", AsyncMock()),
        ):
            result = await curator.curate()
        self.assertEqual(curator.calls, 0)
        save_success.assert_awaited_once()
        saved = save_success.await_args.kwargs
        self.assertEqual(saved["themes"], [])
        self.assertEqual(saved["catalysts"], [])
        self.assertEqual(saved["rendered_prompt"], "")
        self.assertEqual(saved["last_commit_seq"], 10)
        self.assertEqual(result.active_themes, 0)
        self.assertEqual(result.fresh_catalysts, 0)
        self.assertIsNone(result.error)

    def test_finalize_does_not_reappend_themes_the_model_dropped(self):
        payload = {
            "active_themes": [
                {
                    "id": "new",
                    "title": "New theme",
                    "summary": "A new confirmed policy.",
                    "status": "confirmed_policy",
                    "first_seen": "2026-12-01",
                    "last_updated": "2026-12-02",
                    "expires_at": "2026-12-28",
                    "sectors": ["banking"],
                    "transmission_channel": "net interest margin",
                    "source_revision_ids": ["r1"],
                },
                _theme("expired", expires_at="2026-12-02"),
            ],
            "fresh_catalysts": [],
        }
        current = {
            "active_themes": [
                _theme("dropped", revision_id="old"),
                _theme("expired", expires_at="2026-12-02"),
            ]
        }
        themes, catalysts, prompt = radar._finalize_radar(
            payload,
            candidates=[_candidate("r1", 11), _candidate("r2", 12)],
            current=current,
            now=NOW,
        )
        self.assertEqual([theme["id"] for theme in themes], ["new"])
        self.assertEqual(catalysts, [])
        self.assertIn("New theme", prompt)
        self.assertNotIn("dropped title", prompt)
        self.assertNotIn("expired title", prompt)

    def test_finalize_clamps_expiry_to_thirty_days_after_first_seen(self):
        payload = {
            "active_themes": [
                {
                    "id": "long",
                    "title": "Long theme",
                    "summary": "A long-lived policy theme.",
                    "status": "confirmed_policy",
                    "first_seen": "2026-11-20",
                    "last_updated": "2026-12-02",
                    "expires_at": "2027-03-01",
                    "source_revision_ids": ["r1"],
                }
            ],
            "fresh_catalysts": [],
        }
        themes, _, _ = radar._finalize_radar(
            payload, candidates=[_candidate("r1", 11)], current={}, now=NOW
        )
        self.assertEqual(themes[0]["expires_at"], "2026-12-20")

    def test_malformed_payloads_are_rejected(self):
        for payload in (
            {},
            {"active_themes": []},
            {"active_themes": [], "fresh_catalysts": None},
            ["active_themes", "fresh_catalysts"],
        ):
            with (
                self.subTest(payload=payload),
                self.assertRaisesRegex(ValueError, "Malformed catalyst radar JSON"),
            ):
                radar._finalize_radar(
                    payload, candidates=[_candidate("r1", 10)], current={}, now=NOW
                )

    async def test_truncated_completion_is_rejected(self):
        curator = radar.CatalystRadarCurator(_FakeEngine(), now=NOW)
        provider = Mock(
            complete=AsyncMock(
                return_value=Completion(
                    text='{"active_themes": [], "fresh_catalysts": []}',
                    finish_reason="length",
                )
            )
        )
        with (
            patch.object(
                radar, "get_profile", return_value=ModelProfile(name="gpt", model="gpt-4o")
            ),
            patch.object(radar, "provider_for", return_value=provider),
            self.assertRaisesRegex(ValueError, "Malformed catalyst radar JSON"),
        ):
            await curator._ask([], {})

    def test_finalize_strips_unknown_ids_and_normalizes_status(self):
        payload = {
            "active_themes": [
                {
                    "id": "theme",
                    "title": "Theme",
                    "summary": "Summary",
                    "status": "speculation",
                    "sectors": ["energy"],
                    "transmission_channel": "input costs",
                    "source_revision_ids": ["r1", "unknown"],
                }
            ],
            "fresh_catalysts": [],
        }
        themes, catalysts, _ = radar._finalize_radar(
            payload,
            candidates=[_candidate("r1", 10)],
            current={},
            now=NOW,
        )
        self.assertEqual(themes[0]["source_revision_ids"], ["r1"])
        self.assertEqual(themes[0]["status"], "reported_statement")
        self.assertEqual(catalysts, [])

    def test_finalize_rejects_malformed_items_in_either_list(self):
        valid = _catalyst("valid")
        for key in ("active_themes", "fresh_catalysts"):
            for item in (
                "not an object",
                {},
                {**valid, "title": " "},
                {**valid, "summary": None},
                {**valid, "source_revision_ids": "r1"},
                {**valid, "source_revision_ids": ["unknown"]},
            ):
                payload = {"active_themes": [], "fresh_catalysts": [], key: [item]}
                with (
                    self.subTest(key=key, item=item),
                    self.assertRaisesRegex(ValueError, r"^Malformed catalyst radar item\.$"),
                ):
                    radar._finalize_radar(
                        payload, candidates=[_candidate("r1", 11)], current={}, now=NOW
                    )

    def test_finalize_uses_newest_source_timestamp_in_utc(self):
        payload = {
            "active_themes": [],
            "fresh_catalysts": [
                {**_catalyst("fresh"), "source_revision_ids": ["older", "r1"]},
                _catalyst("stale", published_at=NOW.isoformat(), revision_id="older"),
                _catalyst("fallback", published_at="2026-12-01T23:00:00Z", revision_id="prior"),
            ],
        }
        _, catalysts, prompt = radar._finalize_radar(
            payload,
            candidates=[
                _candidate("r1", 12),
                {
                    **_candidate("older", 11),
                    "published_at": (NOW - timedelta(hours=73)).isoformat(),
                },
            ],
            current={"active_themes": [_theme("prior", revision_id="prior")]},
            now=NOW,
        )
        self.assertEqual(
            [(item["id"], item["published_at"]) for item in catalysts],
            [("fresh", "2026-12-02T06:00:00+00:00"), ("fallback", "2026-12-01T23:00:00+00:00")],
        )
        self.assertIn("[2026-12-02 | reported_statement", prompt)

    def test_pruning_uses_the_exact_72_hour_window(self):
        now = NOW.replace(hour=23)
        cutoff = now - timedelta(hours=72)
        row = {
            "fresh_catalysts": [
                _catalyst(str(hours), published_at=(now - timedelta(hours=hours)).isoformat())
                for hours in (71, 72, 73, 89)
            ]
            + [_catalyst("legacy date", published_at=cutoff.date().isoformat())]
        }
        view = radar.prune_radar_view(row, now)
        self.assertEqual([item["id"] for item in view["fresh_catalysts"]], ["71", "72"])

    async def test_model_failure_preserves_the_prior_radar_and_records_the_error(self):
        current = {
            "last_commit_seq": 10,
            "active_themes": [_theme("old")],
            "fresh_catalysts": [],
            "rendered_prompt": "existing prompt",
        }
        curator = _StubCurator(error=ValueError("bad json"))
        with (
            patch.object(query, "read_catalyst_radar", AsyncMock(return_value=current)),
            patch.object(
                radar, "_recent_news_candidates", AsyncMock(return_value=[_candidate("r2", 11)])
            ),
            patch.object(radar, "_save_success", AsyncMock()) as save_success,
            patch.object(radar, "_save_failure", AsyncMock()) as save_failure,
        ):
            result = await curator.curate()
        save_success.assert_not_awaited()
        save_failure.assert_awaited_once()
        self.assertEqual(result.error, "Catalyst radar failed (ValueError).")
        self.assertEqual(result.last_commit_seq, 10)

    async def test_malformed_reply_does_not_advance_the_cursor_or_save(self):
        current = {
            "last_commit_seq": 10,
            "active_themes": [_theme("old")],
            "fresh_catalysts": [],
            "rendered_prompt": "existing prompt",
        }
        curator = _StubCurator(response={"active_themes": [{}], "fresh_catalysts": []})
        with (
            patch.object(query, "read_catalyst_radar", AsyncMock(return_value=current)),
            patch.object(
                radar, "_recent_news_candidates", AsyncMock(return_value=[_candidate("r2", 11)])
            ),
            patch.object(radar, "_save_success", AsyncMock()) as save_success,
            patch.object(radar, "_save_failure", AsyncMock()) as save_failure,
        ):
            result = await curator.curate()
        save_success.assert_not_awaited()
        save_failure.assert_awaited_once()
        self.assertEqual(
            str(save_failure.await_args.kwargs["exc"]), "Malformed catalyst radar item."
        )
        self.assertEqual(result.last_commit_seq, 10)
        self.assertEqual(result.error, "Catalyst radar failed (ValueError).")

    async def test_save_failure_only_updates_the_error_column(self):
        conn = AsyncMock()
        await radar._save_failure(conn, exc=ValueError("raw upstream body"))
        stmt = conn.execute.await_args.args[0]
        compiled = stmt.compile(dialect=pg.dialect())
        sql = str(compiled)
        self.assertEqual(set(compiled.params), {"id", "last_error"})
        self.assertIn("ON CONFLICT (id) DO UPDATE SET last_error", sql)
        self.assertEqual(compiled.params["last_error"], "Catalyst radar failed (ValueError).")
        for column in ("active_themes", "fresh_catalysts", "rendered_prompt"):
            self.assertNotIn(column, sql)
        self.assertNotIn("raw upstream body", compiled.params.values())


class NewsRadarToolTests(unittest.IsolatedAsyncioTestCase):
    def test_taxonomy_and_pilot_registration(self):
        registry = catalog_tool_registry(use_wiki=True)
        self.assertEqual(classify_issues(registry, builtin_skill_registry()), [])
        spec = registry.get("data_market_news_radar")
        self.assertIsNotNone(spec)
        self.assertEqual(spec.display_name, "data.market.news_radar")
        self.assertIn("data.market.news_radar", DEFAULT_PILOT_TOOLS)

    def test_turkish_folding_ranks_istanbul_isparta_sisecam_and_gida(self):
        rows = [
            {
                "id": "1",
                "title": "İSTANBUL sanayi uretimi",
                "summary": "",
                "excerpt": "",
                "published_at": "2026-12-02T09:00:00+00:00",
            },
            {
                "id": "2",
                "title": "ISPARTA gıda dağıtımı",
                "summary": "",
                "excerpt": "",
                "published_at": "2026-12-02T08:00:00+00:00",
            },
            {
                "id": "3",
                "title": "ŞİŞECAM yatirim karari",
                "summary": "",
                "excerpt": "",
                "published_at": "2026-12-02T07:00:00+00:00",
            },
            {
                "id": "4",
                "title": "GIDA enflasyonu",
                "summary": "",
                "excerpt": "",
                "published_at": "2026-12-02T06:00:00+00:00",
            },
            {
                "id": "5",
                "title": "Unrelated market story",
                "summary": "",
                "excerpt": "",
                "published_at": "2026-12-02T05:00:00+00:00",
            },
        ]
        cases = {
            "istanbul": ["1"],
            "ISPARTA": ["2"],
            "şişecam": ["3"],
            "gıda": ["2", "4"],
            "DAĞITIM": ["2"],
        }
        for text, expected in cases.items():
            with self.subTest(query=text):
                ranked = query._rank_news(rows, text, 10)
                self.assertEqual([row["id"] for row in ranked], expected)

    async def test_search_stored_news_collapses_revisions_by_article(self):
        rows = [
            {
                "event_id": "event-1",
                "id": "revision-2",
                "title": "Updated article",
                "summary": "Updated.",
                "excerpt": "Newer revision.",
                "url": "https://www.example.com/article",
                "revision_key": "rev-2",
                "published_at": NOW,
            },
            {
                "event_id": "event-1",
                "id": "revision-1",
                "title": "Original article",
                "summary": "Original.",
                "excerpt": "Older revision.",
                "url": "https://www.example.com/article",
                "revision_key": "rev-1",
                "published_at": NOW - timedelta(hours=1),
            },
            {
                "event_id": "event-1",
                "id": "another-article",
                "title": "Another article",
                "summary": "Another wire story.",
                "excerpt": "Separate coverage.",
                "url": "https://www.example.com/another",
                "revision_key": "rev-3",
                "published_at": NOW - timedelta(hours=2),
            },
        ]
        conn = Mock(execute=AsyncMock(return_value=_NewsRows(rows)))
        articles = await query.search_stored_news(
            conn, query=None, canonical_key=None, days=60, limit=10
        )
        self.assertEqual([article["id"] for article in articles], ["revision-2", "another-article"])
        self.assertEqual(articles[0]["revision_key"], "rev-2")

    async def test_tool_filters_by_symbol_and_pins_each_article_revision(self):
        payload = {
            "active_themes": [_theme("theme", revision_id="original")],
            "fresh_catalysts": [],
            "curated_at": "2026-12-02T09:30:00+00:00",
            "articles": [
                {
                    "id": "revision-1",
                    "title": "Article",
                    "published_at": "2026-12-02T09:00:00+00:00",
                    "source": "example.com",
                    "excerpt": "Excerpt",
                    "url": "https://www.example.com/article",
                    "revision_key": "rev-key",
                }
            ],
            "source_revisions": [
                {
                    "id": "original",
                    "title": "Original article",
                    "url": "https://www.example.com/article",
                    "revision_key": "original-key",
                },
            ],
        }

        class Port:
            def __init__(self):
                self.calls = []

            async def search_news_radar(self, **kwargs):
                self.calls.append(kwargs)
                return payload

        port = Port()
        request = wiki_tool.NewsRadarRequest(query="policy", symbol="THYAO.IS", days=7, limit=5)
        with (
            patch.object(wiki_tool, "current_wiki_port", return_value=port),
            patch.object(wiki_tool, "cite_source", side_effect=[1, 2]) as cite,
        ):
            result = await wiki_tool._news_radar(request)
        self.assertEqual(
            port.calls,
            [{"query": "policy", "symbol": "THYAO.IS", "days": 7, "limit": 5}],
        )
        self.assertEqual(result.output.articles[0]["citation"], 1)
        self.assertEqual(result.output.source_revisions[0]["citation"], 2)
        cite.assert_any_call(
            "https://www.example.com/article",
            "Article",
            "Article",
            revision_tag="rev-key",
            wiki_source_revision_id="revision-1",
        )
        cite.assert_any_call(
            "https://www.example.com/article",
            "Original article",
            "Original article",
            revision_tag="original-key",
            wiki_source_revision_id="original",
        )


class RadarEngineTests(unittest.IsolatedAsyncioTestCase):
    def _request(self, allowed_tools: tuple[str, ...]) -> EngineRunRequest:
        return EngineRunRequest(
            workspace_id="00000000-0000-0000-0000-000000000001",
            session_id="00000000-0000-0000-0000-000000000002",
            run_id="00000000-0000-0000-0000-000000000003",
            question="Research the banks.",
            mode="auto",
            history=[],
            prior_evidence=[],
            next_evidence_num=1,
            prior_sources=[],
            decision_checkpoint=None,
            model_profile="gpt",
            reader_profile=None,
            enable_istfin=False,
            allowed_tools=allowed_tools,
            per_run_timeout_s=5,
            per_run_tool_limit=5,
            provider_credentials={},
            requested_by="00000000-0000-0000-0000-000000000004",
        )

    async def _execute(self, request: EngineRunRequest, *, prompt: str):
        profile = ModelProfile(name="gpt", model="gpt-4o")
        research = AsyncMock(return_value={"text": "Report.", "termination": "answer"})
        engine = HostedResearchEngine(worker_db=_FakeEngine())
        active_themes = []
        if prompt:
            active_themes = [{**_theme("radar"), "title": prompt}]
        with (
            patch("trading_r1.saas.engine.get_profile", return_value=profile),
            patch("trading_r1.saas.engine.run_research", research),
            patch("trading_r1.saas.engine.utc_now", return_value=NOW),
            patch(
                "trading_r1.saas.engine.wiki_query.read_catalyst_radar",
                AsyncMock(
                    return_value={
                        "active_themes": active_themes,
                        "fresh_catalysts": [],
                        "rendered_prompt": prompt,
                    }
                ),
            ) as read_radar,
        ):
            await engine.execute(request, lambda *_: None)
        return research.await_args.kwargs["turn_guidance"], read_radar

    async def test_rendered_prompt_enters_turn_guidance_when_allowed(self):
        guidance, read_radar = await self._execute(
            self._request(("data.market.news_radar",)), prompt="RADAR PROMPT"
        )
        read_radar.assert_awaited_once()
        self.assertIn("RADAR PROMPT", guidance)
        self.assertIn("Catalyst radar as of", guidance)

    async def test_empty_prompt_and_disallowed_tool_are_omitted(self):
        guidance, _ = await self._execute(self._request(("data.market.news_radar",)), prompt="")
        self.assertEqual(guidance, "")
        guidance, read_radar = await self._execute(
            self._request(("web.search",)), prompt="RADAR PROMPT"
        )
        read_radar.assert_not_awaited()
        self.assertEqual(guidance, "")


class RadarJobTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_curation_raises_so_dbos_retries(self):
        registered = {}

        def register(**options):
            def decorate(function):
                registered[options["name"]] = function
                return function

            return decorate

        failure = radar.RadarResult(error="Catalyst radar failed (ValueError).")
        with (
            patch.object(jobs.DBOS, "step", side_effect=register),
            patch.object(jobs.DBOS, "workflow", side_effect=register),
            patch.object(jobs, "_run_catalyst_radar", AsyncMock(return_value=failure)),
        ):
            _, _, workflow = jobs.register_crawl_workflows(
                HostedConfig(database_url="postgresql://test")
            )
            with self.assertRaisesRegex(RuntimeError, "Catalyst radar failed"):
                await asyncio.to_thread(workflow, None, None)


class RadarConfigTests(unittest.TestCase):
    def test_hosted_defaults_cover_the_six_feed_urls_and_radar_settings(self):
        cfg = HostedConfig.from_env({})
        self.assertEqual(cfg.wiki_news_feeds, DEFAULT_WIKI_NEWS_FEEDS)
        self.assertEqual(len(cfg.wiki_news_feeds), 6)
        self.assertIn("https://www.bloomberght.com/rss", cfg.wiki_news_feeds)
        self.assertIn("https://www.aa.com.tr/tr/rss/default?cat=ekonomi", cfg.wiki_news_feeds)
        self.assertIn("https://oilprice.com/rss/main", cfg.wiki_news_feeds)
        self.assertIn("https://www.cnbce.com/rss", cfg.wiki_news_feeds)
        self.assertEqual(cfg.wiki_radar_cron, "30 9,18 * * 1-5")
        self.assertIsNone(cfg.wiki_radar_model_profile)
