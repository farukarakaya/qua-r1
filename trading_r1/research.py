# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Research entry point: assemble the harness and run one turn.

``run_research`` is the "ask a question, get a cited report" helper; ``run_logged`` runs it as
a turn of a session and records it in the session log. The full surface (web + market data +
compute tools + bundled skills) is available every run (two-tier disclosure); the mode picks
the prompt variant, not the toolset.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Awaitable, Callable, Collection
from pathlib import Path
from typing import Any

from trading_r1.assembly import build_tool_registry, default_skill_registry, run_binder
from trading_r1.providers import ModelProfile, get_profile, provider_for
from trading_r1.providers.client import conversation_scope
from trading_r1.providers.discovery import with_context_window
from trading_r1.providers.health import ensure_local_ready
from trading_r1.runtime.agent import Agent
from trading_r1.runtime.elicitation import WaitForAnswers
from trading_r1.runtime.evidence import EvidenceStore
from trading_r1.runtime.memory import MemoryStore
from trading_r1.runtime.model_call import ModelCaller
from trading_r1.runtime.modes import get_mode, resolve_mode
from trading_r1.runtime.run_state import RunContext, RunPolicy, Termination
from trading_r1.runtime.session import recorder
from trading_r1.runtime.session.store import SessionStore, TurnRecorder
from trading_r1.runtime.skill_registry import SkillRegistry
from trading_r1.runtime.sources import source_scope
from trading_r1.runtime.tool_registry import ToolRegistry
from trading_r1.state.runtime_config import RuntimeConfig, load_runtime_config
from trading_r1.tools.core.bist_governance import GovernanceReviewer
from trading_r1.tools.data.market.bist_screen import screen_capture_scope
from trading_r1.tools.web import FetchCache, citation_finalizer
from trading_r1.tools.web.cache import Citation


def _checkout_revision(root: Path) -> tuple[str, bool | None]:
    """Read the source checkout's HEAD and dirty state without searching parent repos."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}

    def git(*args: str) -> bytes:
        return subprocess.check_output(
            ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", str(root), *args],
            env=env,
            stderr=subprocess.DEVNULL,
            timeout=2,
        )

    try:
        if not (root / ".git").exists():  # linked worktrees have a file here
            return "unknown", None
        # A package installed directly in an unrelated Git root is not tracked at its HEAD.
        top, sha, _ = os.fsdecode(
            git(
                "rev-parse",
                "--show-toplevel",
                "--revs-only",
                "HEAD^{commit}",
                "HEAD:trading_r1/research.py",
                "--",
            )
        ).splitlines()
        if Path(top) != root:
            return "unknown", None
    except (OSError, subprocess.SubprocessError, ValueError):
        return "unknown", None
    try:
        dirty = bool(git("status", "--porcelain=v1", "--untracked-files=normal"))
    except (OSError, subprocess.SubprocessError):
        dirty = None
    return sha, dirty


# Capture once when the backend imports this module, not when each turn begins.
_GIT_SHA, _GIT_DIRTY = _checkout_revision(Path(__file__).resolve().parent.parent)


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
    stream_tokens: bool = False,
    elicit_timeout_s: float = 0.0,
    wait_for_answers: WaitForAnswers | None = None,
    memory: MemoryStore | None = None,
    evidence: EvidenceStore | None = None,
    policy: RunPolicy = RunPolicy.INTERACTIVE,
    delivery: str = "",
    sources: list[dict[str, Any]] | None = None,
    document_context: str = "",
    turn_guidance: str = "",
    use_istfin: bool = False,
    use_wiki: bool = False,
    allowed_tools: Collection[str] | None = None,
    skill_registry: SkillRegistry | None = None,
    engine: Any | None = None,
    fetcher: Any | None = None,
    allow_istfin_unattended: bool = False,
    attachments: list[dict[str, Any]] | None = None,
    conversation_id: str | None = None,
    use_bist_governance: bool = False,
) -> dict[str, Any]:
    """Run a deep-research trajectory end-to-end and return it (with citations).

    ``profile`` is the orchestrator (the caller chooses it; none is auto-selected);
    ``reader_profile`` is the cheaper/faster model `visit` uses. ``memory`` is the
    user's notes; ``evidence`` is the session's evidence store (a run without one starts its
    own). ``conversation_id`` binds the session header for the whole run, including readiness
    and context discovery; without it the run gets its own ID or keeps an outer session's.
    """
    # Mode selects the prompt variant only: every mode has the same tool registry, so
    # switching mode mid-session never strands history that references a tool.
    mode_spec = get_mode(mode)

    # Pair the reader with the backbone (cloud backbones read with a cloud reader, so a run
    # never depends on the local reader being served). Explicit override wins; otherwise the
    # backbone must *declare* its reader, resolved strictly (no default), so a misconfigured
    # profile fails here.
    if reader_profile is None:
        if not profile.reader_profile:
            raise ValueError(f"profile {profile.name!r} declares no reader_profile")
        reader_profile = get_profile(profile.reader_profile)
    with conversation_scope(conversation_id):
        # A dead local backend (a dropped tunnel) fails here in seconds, not after the retry
        # budget. An injected client owns its transport, so the profile's URL isn't what it
        # would reach.
        if client is None:
            await ensure_local_ready(profile, reader_profile)
        config = config or load_runtime_config()
        profile = await with_context_window(profile)  # ask the server for its window, if it says
        cache = FetchCache()
        # a conversation's numbers last
        cache.seed([Citation(**source) for source in sources or []])
        skills = skill_registry if skill_registry is not None else default_skill_registry()
        if policy is not RunPolicy.INTERACTIVE:
            document_context = ""
        reviewer: GovernanceReviewer | None = None
        bind_tools = run_binder(skills)
        finalize_citations = citation_finalizer(cache)

        def bind(base: ToolRegistry, run: RunContext) -> ToolRegistry:
            nonlocal reviewer
            registry = bind_tools(base, run)
            if use_bist_governance:
                review_config = config.model_copy(
                    update={
                        "generation": config.generation.model_copy(
                            update={"max_tokens": min(8192, config.generation.max_tokens)}
                        ),
                    }
                )
                reviewer = GovernanceReviewer(
                    registry,
                    run,
                    ModelCaller(provider_for(profile, client), profile, review_config),
                )
                registry.register(reviewer.spec())
            return registry

        def finalize(text: str) -> tuple[str, dict[str, Any]]:
            if reviewer is not None and (note := reviewer.report_note()):
                text += f"\n\n{note}"
            return finalize_citations(text)

        async def wrap_up_context() -> str:
            return await reviewer.wrap_up_context() if reviewer is not None else ""

        agent = Agent(
            profile=profile,
            registry=build_tool_registry(
                cache,
                reader_profile,
                engine=engine,
                fetcher=fetcher,
                client=client,
                config=config,
                use_documents=bool(document_context),
                use_istfin=use_istfin
                and (policy is RunPolicy.INTERACTIVE or allow_istfin_unattended),
                use_wiki=use_wiki,
                allowed_tools=allowed_tools,
            ),
            config=config,
            client=client,
            finalize=finalize,
            wrap_up_context=wrap_up_context if use_bist_governance else None,
            bind=bind,
            skill_registry=skills,
            stream_tokens=stream_tokens,
            # One backbone pass over the draft, when the user turned it on: the model rereads
            # its report against the sources it read and grounds any claim it can't support.
            grounding_review=config.grounding.enabled,
            mode=mode_spec,
            elicit_timeout_s=elicit_timeout_s,
            wait_for_answers=wait_for_answers,
            memory=memory,
            evidence=evidence,
            policy=policy,
            delivery=delivery,
        )
        with source_scope(cache), screen_capture_scope():
            try:
                traj = await agent.run(
                    question,
                    on_event=on_event,
                    history=history,
                    reference_data="\n\n".join(filter(None, (turn_guidance, document_context))),
                    attachments=attachments,
                )
            finally:
                if reviewer is not None:
                    await reviewer.close()
    traj["citations"] = [c.to_dict() for c in cache.citations]
    return traj


async def run_logged(
    store: SessionStore,
    session_id: str,
    question: str,
    *,
    profile: ModelProfile,
    mode: str | None = None,
    run_start: dict[str, Any] | None = None,
    on_event: Callable[[str, dict[str, Any]], None] | None = None,
    run: Callable[..., Awaitable[dict[str, Any]]] | None = None,
    **run_kw: Any,
) -> dict[str, Any]:
    """Run one turn of session ``session_id`` and record it in the session log
    (``runtime/session/store.py``). The turn
    starts from the context and evidence the session's earlier turns left; ``run_start`` is the
    first event logged (what a client's replay folds from). A failure or cancellation is
    logged as the turn's end, then re-raised. ``run`` replaces :func:`run_research` (a test
    seam)."""
    import asyncio

    from trading_r1 import __version__

    config = {
        "profile": profile.name,
        "model": profile.model,
        "mode": resolve_mode(mode),
        "version": __version__,
        "git_sha": _GIT_SHA,
        "git_dirty": _GIT_DIRTY,
    }

    def start() -> tuple[list[dict[str, Any]], list[dict[str, Any]] | None, TurnRecorder]:
        # the log is read whole: off the event loop, which keeps serving other requests
        return (
            store.evidence(session_id),
            store.sources(session_id),
            store.history(session_id),
            store.begin(session_id, question, config),
        )

    records, sources, history, rec = await asyncio.to_thread(start)
    evidence = EvidenceStore.from_list(records)
    rec("run_start", {"question": question, "mode": config["mode"], **(run_start or {})})

    def sink(kind: str, data: dict[str, Any]) -> None:
        rec(kind, data)
        if on_event is not None:
            on_event(kind, data)

    stop_logging = evidence.observe(rec.record_evidence)  # each record is logged as it is made
    try:
        with conversation_scope(session_id), recorder.bind(rec):
            # every model and tool call of the run is recorded
            traj = await (run or run_research)(
                question,
                profile=profile,
                mode=mode,
                history=history,
                evidence=evidence,
                on_event=sink,
                sources=sources,
                **run_kw,
            )
    except BaseException as exc:  # recorded, then re-raised: the log keeps every turn
        cancelled = isinstance(exc, asyncio.CancelledError)
        if not cancelled:
            rec("error", {"error": recorder.redact(f"{type(exc).__name__}: {exc}")})
        rec.end(None, termination=Termination.CANCELLED if cancelled else Termination.ERROR)
        raise
    finally:
        stop_logging()
    rec.end(traj)
    return traj
