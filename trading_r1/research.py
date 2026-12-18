# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Research entrypoint: assemble the harness and run one hosted research turn."""

from __future__ import annotations

from collections.abc import Callable, Collection
from typing import Any

from trading_r1.assembly import build_tool_registry, builtin_skill_registry, run_binder
from trading_r1.providers import ModelProfile, get_profile
from trading_r1.providers.client import conversation_scope
from trading_r1.runtime.agent import Agent
from trading_r1.runtime.checkpoint import DecisionCheckpoint
from trading_r1.runtime.elicitation import WaitForAnswers
from trading_r1.runtime.evidence import EvidenceStore
from trading_r1.runtime.modes import get_mode
from trading_r1.runtime.run_state import RunPolicy
from trading_r1.runtime.skill_registry import SkillRegistry
from trading_r1.runtime.sources import source_scope
from trading_r1.state.runtime_config import RuntimeConfig, load_runtime_config
from trading_r1.tools.data.market.bist_screen import screen_capture_scope
from trading_r1.tools.web import FetchCache, citation_finalizer
from trading_r1.tools.web.cache import Citation


async def run_research(
    question: str,
    *,
    profile: ModelProfile,
    reader_profile: ModelProfile | None = None,
    history: list[dict[str, Any]] | None = None,
    mode: str | None = None,
    client: Any | None = None,
    config: RuntimeConfig | None = None,
    on_event: Callable[[str, dict[str, Any]], None] | None = None,
    elicit_timeout_s: float = 0.0,
    wait_for_answers: WaitForAnswers | None = None,
    evidence: EvidenceStore | None = None,
    policy: RunPolicy = RunPolicy.HOSTED,
    sources: list[dict[str, Any]] | None = None,
    turn_guidance: str = "",
    verify_guidance: str = "",
    use_kap: bool = True,
    use_wiki: bool = False,
    allowed_tools: Collection[str] | None = None,
    skill_registry: SkillRegistry | None = None,
    engine: Any | None = None,
    fetcher: Any | None = None,
    attachments: list[dict[str, Any]] | None = None,
    conversation_id: str | None = None,
    checkpoint: DecisionCheckpoint | None = None,
) -> dict[str, Any]:
    """Run one research trajectory end-to-end and return it with citations and checkpoint."""
    mode_spec = get_mode(mode)
    if reader_profile is None:
        if not profile.reader_profile:
            raise ValueError(f"profile {profile.name!r} declares no reader_profile")
        reader_profile = get_profile(profile.reader_profile)
    with conversation_scope(conversation_id):
        config = config or load_runtime_config()
        cache = FetchCache()
        cache.seed([Citation(**source) for source in sources or []])
        skills = skill_registry if skill_registry is not None else builtin_skill_registry()
        agent = Agent(
            profile=profile,
            registry=build_tool_registry(
                cache,
                reader_profile,
                engine=engine,
                fetcher=fetcher,
                client=client,
                config=config,
                use_kap=use_kap,
                use_wiki=use_wiki,
                allowed_tools=allowed_tools,
            ),
            config=config,
            client=client,
            finalize=citation_finalizer(cache),
            bind=run_binder(skills, allowed_tools=allowed_tools),
            skill_registry=skills,
            mode=mode_spec,
            elicit_timeout_s=elicit_timeout_s,
            wait_for_answers=wait_for_answers,
            evidence=evidence,
            policy=policy,
            checkpoint=checkpoint,
        )
        with source_scope(cache), screen_capture_scope():
            traj = await agent.run(
                question,
                on_event=on_event,
                history=history,
                reference_data=turn_guidance,
                verify_guidance=verify_guidance,
                attachments=attachments,
            )
    traj["citations"] = [c.to_dict() for c in cache.citations]
    return traj
