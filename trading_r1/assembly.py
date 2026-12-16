# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Assembly: wire built-in tools, per-run meta-tools, and bundled skills into one registry."""

from __future__ import annotations

from collections.abc import Collection
from pathlib import Path
from typing import Any

from trading_r1.providers import ModelProfile, get_profile
from trading_r1.runtime.agent import Bind
from trading_r1.runtime.elicitation import AskQuestions
from trading_r1.runtime.run_state import EventCallback, RunContext, RunPolicy
from trading_r1.runtime.skill_registry import SkillRegistry, SkillSessionState, load_skill_registry
from trading_r1.runtime.tool_registry import ToolRegistry, ToolSessionState
from trading_r1.state.runtime_config import RuntimeConfig
from trading_r1.tools.compute import COMPUTE_SPECS
from trading_r1.tools.compute.arithmetic import SPEC as CALC_SPEC
from trading_r1.tools.core.plan import SPEC as PLAN_SPEC
from trading_r1.tools.data.macro import MACRO_DATA_SPECS
from trading_r1.tools.data.market import MARKET_DATA_SPECS
from trading_r1.tools.data.market.istfin import ISTFIN_SPECS
from trading_r1.tools.data.market.wiki import WIKI_SPECS
from trading_r1.tools.web import FetchCache, build_research_registry
from trading_r1.tools.web.search_engines import SearchEngine
from trading_r1.tools.web.visit_fetch import Fetcher

_SKILLS_ROOT = Path(__file__).resolve().parent / "skills"


def _tool_allowed(spec: Any, allowed_tools: Collection[str] | None) -> bool:
    return allowed_tools is None or spec.display_name in allowed_tools or spec.name in allowed_tools


def build_tool_registry(
    cache: FetchCache,
    reader_profile: ModelProfile,
    *,
    engine: SearchEngine | None = None,
    fetcher: Fetcher | None = None,
    client: Any | None = None,
    config: RuntimeConfig | None = None,
    use_istfin: bool = False,
    use_wiki: bool = False,
    allowed_tools: Collection[str] | None = None,
) -> ToolRegistry:
    """Core research tools plus deferred market, macro, and compute tools."""
    research = build_research_registry(
        cache, reader_profile, engine=engine, fetcher=fetcher, client=client, config=config
    )
    if allowed_tools is None:
        registry = research
    else:
        registry = ToolRegistry()
        for spec in (*research.core_tools(), *research.deferred_tools()):
            if _tool_allowed(spec, allowed_tools):
                registry.register(spec)
    extra = [CALC_SPEC, PLAN_SPEC]
    if use_istfin:
        extra.extend(ISTFIN_SPECS)
    if use_wiki:
        extra.extend(WIKI_SPECS)
    extra.extend((*MARKET_DATA_SPECS, *MACRO_DATA_SPECS, *COMPUTE_SPECS))
    for spec in extra:
        if _tool_allowed(spec, allowed_tools):
            registry.register(spec)
    return registry


def catalog_tool_registry(*, use_istfin: bool = False, use_wiki: bool = False) -> ToolRegistry:
    """A tool catalog with a fresh cache and default cloud reader, no run state."""
    return build_tool_registry(
        FetchCache(),
        get_profile("gpt-reader", env={}),
        use_istfin=use_istfin,
        use_wiki=use_wiki,
    )


def build_run_registry(
    base: ToolRegistry,
    skill_registry: SkillRegistry | None,
    session_state: ToolSessionState,
    skill_state: SkillSessionState,
    emit: EventCallback,
    *,
    policy: RunPolicy = RunPolicy.HOSTED,
    ask_questions: AskQuestions | None = None,
    allowed_tools: Collection[str] | None = None,
) -> ToolRegistry:
    """Clone ``base`` and attach per-run tools bound to this run's state."""
    from trading_r1.tools.compute.modeling.sensitivity import build_sensitivity_spec
    from trading_r1.tools.core import (
        build_ask_user_spec,
        build_discovery_spec,
        build_evidence_spec,
        build_load_skill_spec,
        build_load_tool_spec,
    )

    del emit, policy
    registry = base.clone()
    registry.register(build_evidence_spec(session_state.evidence))
    discovery_spec = build_discovery_spec(session_state.evidence)
    if _tool_allowed(discovery_spec, allowed_tools):
        registry.register(discovery_spec)
    if any(s.result_kind == "compute" for s in registry.deferred_tools()):
        sens_spec = build_sensitivity_spec(session_state, registry)
        if _tool_allowed(sens_spec, allowed_tools):
            registry.register(sens_spec)
    if registry.deferred_tools():
        registry.register(build_load_tool_spec(session_state, registry))
    if skill_registry and skill_registry.all():
        registry.register(
            build_load_skill_spec(skill_state, session_state, skill_registry, registry)
        )
    if ask_questions is not None:
        registry.register(build_ask_user_spec(ask_questions))
    return registry


def run_binder(
    skill_registry: SkillRegistry | None,
    *,
    allowed_tools: Collection[str] | None = None,
) -> Bind:
    """Build the binder that attaches per-run tools into an ``Agent`` registry."""

    def bind(base: ToolRegistry, run: RunContext) -> ToolRegistry:
        return build_run_registry(
            base,
            skill_registry,
            run.session_state,
            run.skill_state,
            run.emit,
            policy=run.policy,
            ask_questions=run.ask_questions,
            allowed_tools=allowed_tools,
        )

    return bind


def builtin_skill_registry() -> SkillRegistry:
    """Load the bundled first-party skills strictly."""
    return load_skill_registry(_SKILLS_ROOT)
