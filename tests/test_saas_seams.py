# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import os
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, call, patch
from uuid import uuid4

from sqlalchemy.exc import SQLAlchemyError

from trading_r1.assembly import (
    build_run_registry,
    build_tool_registry,
    builtin_skill_registry,
    catalog_tool_registry,
    run_binder,
)
from trading_r1.contract.spec import Output, Provenance, Result, ToolSpec
from trading_r1.providers import ModelProfile
from trading_r1.providers.base import AssistantTurn, ToolCall
from trading_r1.providers.profiles import _layers, default_backbone_choice
from trading_r1.report import render_html, snapshot_from_turn
from trading_r1.research import run_research
from trading_r1.runtime.agent import Agent
from trading_r1.runtime.auto_compact import _failures, compact_before_turn
from trading_r1.runtime.elicitation import resolve
from trading_r1.runtime.run_state import RunPolicy, Termination
from trading_r1.runtime.session import recorder
from trading_r1.runtime.session.store import SessionStore
from trading_r1.runtime.skill_registry import SkillSessionState
from trading_r1.runtime.tool_registry import ToolRegistry, ToolSessionState
from trading_r1.saas.config import HostedConfig
from trading_r1.saas.worker import _wait_for_answers
from trading_r1.state import credentials
from trading_r1.state import runtime_config as rc_mod
from trading_r1.state.runtime_config import LimitsConfig, ReaderConfig, RuntimeConfig
from trading_r1.tools.data import bist
from trading_r1.tools.data.reuse import REUSE, Reuse, current_reuse, reuse_scope
from trading_r1.tools.web.cache import FetchCache
from trading_r1.tools.web.search_engines import StubEngine
from trading_r1.tools.web.visit_fetch import FetchedPage
from trading_r1.tools.web.visit_reader import read_page


class _FakeProvider:
    name = "fake"

    def __init__(self, turns: list[AssistantTurn]) -> None:
        self._turns = list(turns)
        self.calls: list[dict] = []

    async def generate(self, messages, *, tools=None, max_tokens=1024, on_delta=None):
        self.calls.append({"messages": list(messages), "tools": tools})
        return self._turns.pop(0)

    async def complete(self, messages, *, max_tokens=1024, response_schema=None):
        raise NotImplementedError


class SaasSeamsTests(unittest.IsolatedAsyncioTestCase):
    def test_credentials_and_config_scopes_isolate_env_and_files(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            (Path(home) / "providers.json").write_text('{"default": "gpt"}')
            (Path(home) / "settings.json").write_text('{"backbone": "gpt"}')
            with patch.dict(
                os.environ,
                {
                    "TR1_HOME": home,
                    "OPENAI_API_KEY": "sk-env-secret-1234567890",
                    "ISTFIN_API_KEY": "env-istfin-123456",
                },
                clear=True,
            ):
                credentials.set_value("EVDS_API_KEY", "store-evds-123456")
                self.assertIn("OPENAI_API_KEY", credentials.overlay())
                self.assertIn("EVDS_API_KEY", credentials.overlay())

                with credentials.scoped({"ISTFIN_API_KEY": "scoped-istfin-secret"}):
                    self.assertTrue(credentials.is_scoped())
                    self.assertEqual(
                        credentials.overlay(), {"ISTFIN_API_KEY": "scoped-istfin-secret"}
                    )
                    self.assertEqual(_layers(None), [])
                    self.assertEqual(
                        default_backbone_choice(env={"OPENAI_API_KEY": "k"}),
                        ("gpt", "supplied"),
                    )
                    self.assertEqual(recorder.secrets(), {"scoped-istfin-secret"})

                self.assertFalse(credentials.is_scoped())

                custom = RuntimeConfig(limits=LimitsConfig(max_tool_calls=7))
                with rc_mod.scoped(custom):
                    self.assertIs(rc_mod.runtime_config(), custom)
                    self.assertIs(rc_mod.load_runtime_config(), custom)
                    self.assertEqual(rc_mod.runtime_config().limits.max_tool_calls, 7)

    async def test_visit_reader_uses_explicit_config_budget(self) -> None:
        seen: list[str] = []

        class _FakeCompletions:
            async def create(self, **kwargs):
                seen.append(kwargs["messages"][1]["content"])
                msg = types.SimpleNamespace(
                    content='{"accessible": true, "summary": "ok", "evidence": "ev"}'
                )
                return types.SimpleNamespace(
                    choices=[types.SimpleNamespace(message=msg, finish_reason="stop")],
                    usage=None,
                )

        completions = _FakeCompletions()
        fake_client = types.SimpleNamespace(chat=types.SimpleNamespace(completions=completions))
        profile = ModelProfile(name="gpt-reader", model="gpt-4o-mini", role="reader")
        cfg = RuntimeConfig(reader=ReaderConfig(char_budget=15))
        with rc_mod.scoped(RuntimeConfig(reader=ReaderConfig(char_budget=999))):
            out = await read_page(
                profile,
                "ABCDEFGHIJKLMNOPQRSTUVWXYZ",
                goal=None,
                client=fake_client,
                config=cfg,
            )
        self.assertTrue(out["accessible"])
        self.assertIn("ABCDEFGHIJKLMNO", seen[0])
        self.assertNotIn("P", seen[0])

    def test_reuse_scope_isolates_and_disables_cache(self) -> None:
        self.addCleanup(REUSE.clear)
        REUSE.clear()
        REUSE.put(("k", "https://x", "/a", ""), {"v": 1}, 60)
        with reuse_scope():
            self.assertIsNone(current_reuse().get(("k", "https://x", "/a", "")))
            current_reuse().put(("k", "https://x", "/b", ""), {"v": 2}, 60)
            self.assertIsNone(current_reuse().get(("k", "https://x", "/b", "")))
        with reuse_scope(Reuse(max_entries=4)):
            current_reuse().put(("k", "https://x", "/c", ""), {"v": 3}, 60)
            self.assertEqual(current_reuse().get(("k", "https://x", "/c", "")), {"v": 3})
        self.assertIsNone(REUSE.get(("k", "https://x", "/c", "")))

    async def test_bist_context_propagation_and_screen_cache_bypass(self) -> None:
        with credentials.scoped({"EVDS_API_KEY": "tenant-evds"}):
            got = await bist.run("XIST:THYAO", "test", lambda _bp: credentials.overlay())
        self.assertEqual(got, {"EVDS_API_KEY": "tenant-evds"})

        cache_calls: list[str] = []

        class _FakeProvider:
            PAGE_URL = "https://page"
            SCREENER_URL = "https://screen"

            def _init_session(self):
                return None

            def _get_headers(self):
                return {}

            def _cache_get(self, key):
                cache_calls.append(f"get:{key}")
                return {"THYAO": ("Turk Hava Yollari", 100.0)}

            def _cache_set(self, key, val, ttl):
                cache_calls.append(f"set:{key}")

            def _post(self, url, json=None, headers=None):
                crit = json["criterias"][0][0]
                return types.SimpleNamespace(
                    json=lambda: {
                        "d": f'[{{"Hisse": "THYAO - Turk Hava Yollari", "{crit}": 10.0}}]'
                    }
                )

        fake_mod = types.ModuleType("borsapy._providers.isyatirim_screener")
        fake_mod.get_screener_provider = lambda: _FakeProvider()
        fake_bp = types.SimpleNamespace()
        with (
            patch.dict("sys.modules", {"borsapy._providers.isyatirim_screener": fake_mod}),
            bist.disable_screen_cache(),
        ):
            rows, _ = bist._screen_stocks(fake_bp, None, None, None, {"pe"})
        self.assertEqual(len(rows), 1)
        self.assertEqual(cache_calls, [])

    async def test_auto_compact_failure_key_isolates_tenants(self) -> None:
        self.addCleanup(_failures.clear)
        _failures.clear()
        with tempfile.TemporaryDirectory() as d:
            store = SessionStore(d)
            rec = store.begin("shared-id", "q1", {"model": "m"})
            rec.end(
                {
                    "termination": "answer",
                    "messages": [
                        {"role": "user", "content": "q1"},
                        {"role": "assistant", "content": "word " * 300},
                    ],
                }
            )
            profile = ModelProfile(name="p", model="m", context_window=200)
            cfg = RuntimeConfig()
            with patch(
                "trading_r1.runtime.auto_compact.summarize_history",
                side_effect=[
                    ([], {"compacted": False}),
                    ([], {"compacted": False}),
                    ([{"role": "assistant", "content": "sum"}], {"compacted": True}),
                ],
            ) as mock_sum:
                for _ in range(3):
                    await compact_before_turn(
                        store,
                        "shared-id",
                        "q2",
                        profile=profile,
                        config=cfg,
                        emit=lambda *_: None,
                        failure_key="ws1:shared-id",
                    )
                self.assertEqual(mock_sum.call_count, 2)
                await compact_before_turn(
                    store,
                    "shared-id",
                    "q2",
                    profile=profile,
                    config=cfg,
                    emit=lambda *_: None,
                    failure_key="ws2:shared-id",
                )
                self.assertEqual(mock_sum.call_count, 3)

    async def test_assembly_allowed_tools_and_unattended_istfin(self) -> None:
        reader = ModelProfile(name="gpt-reader", model="gpt-4o-mini", role="reader")
        reg = build_tool_registry(
            FetchCache(),
            reader,
            use_istfin=True,
            allowed_tools={"web.search", "core.calc", "data.market.istfin_news"},
        )
        self.assertEqual(reg.names(), ["calc", "data_market_istfin_news", "search"])

        seen_prompts: list[str] = []
        seen_tools: list[list[str]] = []

        class _CaptureProvider:
            name = "fake"

            async def generate(self, messages, *, tools=None, max_tokens=1024, on_delta=None):
                seen_prompts.append(messages[0]["content"])
                seen_tools.append([t["function"]["name"] for t in (tools or [])])
                return AssistantTurn(content="Done.", tool_calls=[], finish_reason="stop")

        profile = ModelProfile(name="gpt", model="gpt-4o", reader_profile="gpt-reader")
        with patch("trading_r1.runtime.agent.provider_for", return_value=_CaptureProvider()):
            await run_research(
                "Check THYAO",
                profile=profile,
                reader_profile=reader,
                client=object(),
                policy=RunPolicy.UNATTENDED,
                use_istfin=True,
                allow_istfin_unattended=True,
                allowed_tools={"web.search", "core.calc", "data.market.istfin_news"},
                skill_registry=builtin_skill_registry(),
                engine=StubEngine(default=[]),
                fetcher=lambda u: FetchedPage(url=u, text="", ok=False, error="skip"),
            )
            await run_research(
                "Check THYAO",
                profile=profile,
                reader_profile=reader,
                client=object(),
                policy=RunPolicy.UNATTENDED,
                use_istfin=True,
                allow_istfin_unattended=False,
                allowed_tools={"web.search", "core.calc", "data.market.istfin_news"},
                skill_registry=builtin_skill_registry(),
                engine=StubEngine(default=[]),
                fetcher=lambda u: FetchedPage(url=u, text="", ok=False, error="skip"),
            )
        self.assertIn("data.market.istfin_news", seen_prompts[0])
        self.assertNotIn("data.market.istfin_news", seen_prompts[1])
        self.assertNotIn("ask_user", seen_tools[0])
        self.assertNotIn("remember", seen_tools[0])

    def test_hosted_defaults_include_terminal_data_and_compute(self) -> None:
        hosted = build_tool_registry(
            FetchCache(),
            ModelProfile(name="reader", model="mock"),
            use_wiki=True,
            allowed_tools=HostedConfig().allowed_tools,
        )
        local_names = set(catalog_tool_registry().names())
        hosted_names = set(hosted.names())
        self.assertEqual(local_names - hosted_names, set())
        self.assertEqual(
            hosted_names - local_names,
            {"data_market_bist_dossier", "data_market_bist_deep_dive", "data_market_news_radar"},
        )
        run_registry = build_run_registry(
            hosted,
            builtin_skill_registry(),
            ToolSessionState(),
            SkillSessionState(),
            lambda *_: None,
            policy=RunPolicy.HOSTED,
            ask_questions=AsyncMock(return_value=[]),
        )
        self.assertIn("ask_user", run_registry.names())
        for name in ("compute_portfolio_backtest", "data_market_bist_corporate_actions"):
            self.assertIn(name, run_registry.names())

    async def test_hosted_clarification_respects_wrap_up_deadline(self) -> None:
        ask = ToolCall(
            id="ask",
            name="ask_user",
            arguments=(
                '{"questions": [{"header": "Currency", "question": "Which currency?", '
                '"options": [{"label": "USD"}, {"label": "TRY"}]}]}'
            ),
        )
        profile = ModelProfile(name="gpt", model="gpt-4o", context_window=128_000)
        cfg = RuntimeConfig(limits=LimitsConfig(run_timeout_s=20, wrap_up_reserve_s=10))
        started = int(asyncio.get_running_loop().time())
        for elapsed in (3, 10):
            with self.subTest(elapsed=elapsed):
                provider = _FakeProvider(
                    [
                        AssistantTurn(content="", tool_calls=[ask], finish_reason="tool_calls"),
                        AssistantTurn(content="Done.", tool_calls=[], finish_reason="stop"),
                    ]
                )
                wait_for_answers = AsyncMock(return_value=[])
                clock = Mock()
                clock.time.side_effect = [started, started + elapsed]
                with (
                    patch("trading_r1.runtime.agent.provider_for", return_value=provider),
                    patch("trading_r1.runtime.agent.asyncio", wraps=asyncio) as agent_asyncio,
                ):
                    agent_asyncio.get_running_loop.return_value = clock
                    trajectory = await Agent(
                        profile=profile,
                        registry=ToolRegistry(),
                        config=cfg,
                        client=object(),
                        bind=run_binder(None),
                        policy=RunPolicy.HOSTED,
                        elicit_timeout_s=30,
                        wait_for_answers=wait_for_answers,
                    ).run("Review the portfolio")
                if elapsed == 3:
                    wait_for_answers.assert_awaited_once()
                    self.assertEqual(wait_for_answers.await_args.args[1], 7)
                else:
                    wait_for_answers.assert_not_called()
                tool_message = next(m for m in trajectory["messages"] if m["role"] == "tool")
                self.assertIn("No answer was provided", tool_message["content"])

    async def test_worker_clarification_poll_error_and_cleared_request(self) -> None:
        workspace_id, run_id, request_id = uuid4(), uuid4(), uuid4()
        row = types.SimpleNamespace(status="running", cancel_requested_at=None, clarification=None)
        open_row = types.SimpleNamespace(**vars(row))
        open_row.clarification = {"request_id": request_id.hex}
        initial = Mock(one_or_none=lambda: row)
        cleanup = Mock(one_or_none=lambda: open_row)
        for poll_error in (True, False):
            with self.subTest(poll_error=poll_error):
                conn = AsyncMock()
                if poll_error:
                    conn.execute.side_effect = [
                        initial,
                        None,
                        SQLAlchemyError("private database detail"),
                        cleanup,
                        None,
                    ]
                else:
                    conn.execute.side_effect = [initial, None, initial]
                with (
                    patch("trading_r1.saas.worker.uuid4", return_value=request_id),
                    patch("trading_r1.saas.worker.workspace_tx") as tx,
                    patch("trading_r1.saas.worker._append_events") as append_events,
                    patch("trading_r1.saas.worker._LOG.warning") as warning,
                ):
                    tx.return_value.__aenter__.return_value = conn
                    answers = await _wait_for_answers(Mock(), workspace_id, run_id, 0, [], 30)
                self.assertEqual(answers, [])
                event = call(
                    conn,
                    workspace_id=workspace_id,
                    run_id=run_id,
                    items=[("clarification_changed", {})],
                )
                if poll_error:
                    statement = conn.execute.await_args.args[0]
                    self.assertTrue(statement.is_update)
                    self.assertIsNone(statement.compile().params["clarification"])
                    self.assertEqual(append_events.await_args_list, [event, event])
                    warning.assert_called_once()
                    self.assertNotIn("private database detail", str(warning.call_args))
                else:
                    self.assertEqual(conn.execute.await_count, 3)
                    self.assertEqual(append_events.await_args_list, [event])
                    warning.assert_not_called()

    async def test_terminal_clarification_can_reply_and_has_its_original_fallback(self) -> None:
        def emit(kind, data):
            self.assertEqual(kind, "ask_user")
            question = data["questions"][0]
            resolve(
                data["request_id"],
                [{"id": question["id"], "question": question["question"], "answer": "TRY"}],
            )

        for timeout, expected in ((1.0, "TRY"), (0.0, "USD")):
            with self.subTest(timeout=timeout):
                tools = build_run_registry(
                    ToolRegistry(),
                    None,
                    ToolSessionState(),
                    SkillSessionState(),
                    emit,
                    elicit_timeout_s=timeout,
                )
                ask = tools.get("ask_user")
                args = ask.request_schema.model_validate(
                    {
                        "questions": [
                            {
                                "header": "Currency",
                                "question": "Which currency?",
                                "options": [{"label": "USD"}, {"label": "TRY"}],
                            }
                        ]
                    }
                )
                result = await ask.handler(args)
                self.assertEqual(
                    result.payload["answers"],
                    [
                        {
                            "question": "Which currency?",
                            "answer": expected,
                        }
                    ],
                )

    async def test_loop_enforces_max_tool_calls_and_pairs_tool_messages(self) -> None:
        class _EchoOut(Output):
            val: str

        class _EchoIn(Output):
            val: str

        reg = ToolRegistry()
        dispatched: list[str] = []

        async def _handler(req: _EchoIn) -> Result:
            dispatched.append(req.val)
            return Result(_EchoOut(val=req.val), Provenance(source="unit"))

        reg.register(
            ToolSpec(
                name="echo",
                display_name="core.echo",
                result_kind="data",
                tier="core",
                description="Echo the provided test value cleanly for loop limit tests.",
                request_schema=_EchoIn,
                handler=_handler,
                output=_EchoOut,
            )
        )
        provider = _FakeProvider(
            [
                AssistantTurn(
                    content="",
                    tool_calls=[
                        ToolCall(id="c1", name="echo", arguments='{"val": "a"}'),
                        ToolCall(id="c2", name="echo", arguments='{"val": "b"}'),
                        ToolCall(id="c3", name="echo", arguments='{"val": "c"}'),
                    ],
                    finish_reason="tool_calls",
                ),
                AssistantTurn(content="Capped summary.", tool_calls=[], finish_reason="stop"),
            ]
        )
        profile = ModelProfile(name="gpt", model="gpt-4o", context_window=128_000)
        cfg = RuntimeConfig(limits=LimitsConfig(max_tool_calls=2))
        with patch("trading_r1.runtime.agent.provider_for", return_value=provider):
            traj = await Agent(profile=profile, registry=reg, config=cfg, client=object()).run("hi")
        self.assertEqual(dispatched, ["a", "b"])
        self.assertEqual(traj["termination"], Termination.BUDGET_REPORT.value)
        self.assertEqual(traj["text"], "Capped summary.")
        tool_msgs = [m for m in traj["messages"] if m.get("role") == "tool"]
        self.assertEqual([m["tool_call_id"] for m in tool_msgs], ["c1", "c2", "c3"])
        self.assertIn("tool call limit", tool_msgs[2]["content"])

    def test_snapshot_from_turn_and_render_html_qua_brand(self) -> None:
        snap = snapshot_from_turn(
            question="Analyze THYAO",
            trajectory={
                "text": "Strong growth [1].\n\n## References\n\n- [1] [KAP](https://www.kap.org.tr/tr/Bildirim/1)\n",
                "termination": "answer",
                "model": "gpt-4o",
                "tool_log": [
                    {
                        "name": "data_market_bist",
                        "args": {"symbol": "XIST:THYAO"},
                        "ok": True,
                        "evidence": "e1",
                    }
                ],
                "citations": [
                    {
                        "index": 1,
                        "url": "https://www.kap.org.tr/tr/Bildirim/1",
                        "title": "KAP",
                        "record": "e1",
                    }
                ],
            },
            evidence=[
                {
                    "id": "e1",
                    "tool": "data_market_bist",
                    "args": {"symbol": "XIST:THYAO"},
                    "provenance": {"source": "KAP", "as_of": "2026-10-30"},
                }
            ],
            mode="auto",
            created="2026-11-26T10:00:00Z",
        )
        self.assertEqual(len(snap.data), 1)
        self.assertEqual(snap.data[0].label, "#1")
        qua_html = render_html(snap, brand="qua")
        tr_html = render_html(snap, brand="trading-r1")
        self.assertIn('<p class="brand-qua">Qua</p>', qua_html)
        self.assertNotIn("Tauric Research", qua_html)
        self.assertIn("Tauric Research", tr_html)
