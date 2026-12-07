# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""The agent: a model profile, a tool registry and the settings a run needs.

`Agent.run` sets a run up (its evidence, its per-run tools, its system prompt, its state) and
drives the stages in `loop.Run` under one hard timeout. Every exit funnels through
:meth:`Agent._build_result` into one trajectory dict.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Callable
from typing import Any

from trading_r1.contract import events
from trading_r1.providers import ModelProfile, provider_for
from trading_r1.providers.base import tool_arguments
from trading_r1.providers.usage import Usage, metered
from trading_r1.runtime.council import (
    CouncilError,
    CouncilSpec,
    FollowUpOutcome,
    VerificationPassResult,
    parse_follow_up_outcomes,
    run_council,
)
from trading_r1.runtime.dispatch import dispatch_json_args
from trading_r1.runtime.elicitation import WaitForAnswers
from trading_r1.runtime.evidence import EvidenceStore
from trading_r1.runtime.loop import Run, _record_event, _ui_tool_result
from trading_r1.runtime.memory import MemoryStore
from trading_r1.runtime.model_call import ModelCaller, Purpose
from trading_r1.runtime.modes import MODES, ModeSpec
from trading_r1.runtime.prompts import build_system_prompt
from trading_r1.runtime.ranking_gate import evaluate_ranking_gate
from trading_r1.runtime.run_state import (
    EventCallback,
    RunContext,
    RunPolicy,
    RunState,
    Termination,
    last_text,
    replace_last_text,
)
from trading_r1.runtime.session import recorder
from trading_r1.runtime.skill_registry import SkillRegistry, SkillSessionState
from trading_r1.runtime.tool_registry import ToolRegistry, ToolSessionState
from trading_r1.state.runtime_config import RuntimeConfig, load_runtime_config

_LOG = logging.getLogger(__name__)
_COUNCIL_FALLBACK_NOTE = (
    "\n\n> Note: Council review did not complete; returning the unreviewed analyst draft."
)
_COUNCIL_NO_EVIDENCE_NOTE = (
    "\n\n> Note: Council review was skipped because no evidence records were available."
)
_COUNCIL_VERIFY_SYSTEM = (
    "You are running targeted follow-up diligence checks requested by council reviewers before "
    "final synthesis. Use your tools ONLY to fetch the specific missing filings, footnotes, "
    "disclosures, or company dossiers listed below. Prefer `data_market_istfin_filing_passage` "
    "(when available) to open a company's primary KAP financial-report PDF attachment for a "
    "specific accounting period and footnote topic directly. A bare search listing or rereading "
    "an old record does not resolve a missing filing check; open the primary filing or dossier. "
    "When finished, report one status line per numbered check using this exact format:\n"
    "CHECK 1: resolved | evidence=e42 | passage=<verbatim filing excerpt, 8 to 320 characters>\n"
    "CHECK 2: unresolved | evidence=none | passage=<brief reason check 2 remains open>"
)
# State-changing, interactive, or finalization tools must not run during council verification.
_VERIFIER_BLOCKED_TOOLS = frozenset(
    {"remember", "forget", "ask_user", "update_plan", "compose_citations"}
)

# Binds a run's own state into its registry: the catalog plus the per-run tools (evidence
# readback, the meta-tools, ask_user, memory). Supplied by the wiring, so the runtime does not
# import the tools.
Bind = Callable[[ToolRegistry, RunContext], ToolRegistry]


def wrap_up_offset(limits: Any) -> float:
    """Seconds from the start of a run to its wrap-up: the timeout less the wrap-up reserve,
    which is at most half the budget (a short budget still gets research time)."""
    return limits.run_timeout_s - min(limits.wrap_up_reserve_s, limits.run_timeout_s / 2)


def _listed(args: dict[str, Any], key: str) -> list[str]:
    """The names a call's argument lists; a call the dispatcher refused may hold anything."""
    value = args.get(key)
    return [n for n in value if isinstance(n, str)] if isinstance(value, list) else []


def loaded_earlier(
    history: list[dict[str, Any]] | None, skills: SkillRegistry | None = None
) -> list[str]:
    """The tools the calls in ``history`` loaded or used: what ``load_tool`` named, what a loaded
    skill needs, and each tool called. Their schemas are not in the history, so a later turn
    offers them again. What compaction summarized away is loaded again when wanted."""
    names: list[str] = []
    for message in history or []:
        for call in message.get("tool_calls") or []:
            name, args = call["function"]["name"], tool_arguments(call["function"]["arguments"])
            if name == "load_tool":
                names += _listed(args, "tools")
            elif name == "load_skill" and skills is not None:
                for skill in _listed(args, "skills"):
                    if (found := skills.get(skill)) is not None:
                        names += found.requires_tools
            else:
                names.append(name)
    return names


class Agent:
    """A finance deep-research orchestrator over a model profile + tool registry."""

    def __init__(
        self,
        *,
        profile: ModelProfile,
        registry: ToolRegistry,
        config: RuntimeConfig | None = None,
        client: Any | None = None,
        bind: Bind | None = None,
        finalize: Callable[[str], tuple[str, dict[str, Any]]] | None = None,
        skill_registry: SkillRegistry | None = None,
        stream_tokens: bool = False,
        grounding_review: bool = False,
        mode: ModeSpec | None = None,
        elicit_timeout_s: float = 0.0,
        wait_for_answers: WaitForAnswers | None = None,
        memory: MemoryStore | None = None,
        evidence: EvidenceStore | None = None,
        policy: RunPolicy = RunPolicy.INTERACTIVE,
        delivery: str = "",
        council: CouncilSpec | None = None,
        citations_snapshot: Callable[[], list[dict[str, Any]]] | None = None,
    ) -> None:
        self.profile = profile
        self.registry = registry
        self.config = config or load_runtime_config()
        self.client = client
        self.provider = provider_for(profile, client)
        self.caller = ModelCaller(self.provider, profile, self.config)
        self._bind = bind
        self.skill_registry = skill_registry
        # When True, model calls stream and their content deltas are surfaced as ``token``
        # events (the report fills live). Off by default, so a non-streaming request issues one
        # non-streaming call.
        self.stream_tokens = stream_tokens
        # Optional post-processor applied to the turn's last text at the single exit (research
        # wiring passes citation post-processing). Keeps the loop itself citation-agnostic.
        self._finalize = finalize
        # When True, after the draft the backbone makes one pass over its own
        # report, re-reading it against the sources already in context and revising any
        # specific claim it can't ground.
        self.grounding_review = grounding_review
        # The execution mode: a declarative profile (guidance prose + which domain packs the
        # catalog foregrounds). Defaults to auto (full toolkit).
        self._mode = mode or MODES["auto"]
        # How long the `ask_user` tool blocks for an answer before auto-resolving to the
        # recommended option. >0 only for an interactive run (a streaming client that can
        # reply); 0 (default) = non-interactive: questions resolve to defaults immediately.
        self._elicit_timeout_s = elicit_timeout_s
        self._wait_for_answers = wait_for_answers
        # The user's notes, on a session turn (None elsewhere, so other runs stay reproducible).
        self._memory = memory
        self._policy = policy
        self._delivery = delivery
        self._council = council
        self._citations_snapshot = citations_snapshot
        # The evidence store this agent records into: the session's (a run without one gets its
        # own).
        self.evidence = evidence if evidence is not None else EvidenceStore()

    async def run(
        self,
        question: str,
        *,
        on_event: EventCallback | None = None,
        history: list[dict[str, Any]] | None = None,
        reference_data: str = "",
        attachments: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Run the loop to completion and return the trajectory dict.

        ``history`` is prior-turn messages (system already stripped) threaded before the new
        question, for multi-turn sessions. ``reference_data`` is untrusted context for
        this turn only, not part of the question saved in conversation history."""
        emit = on_event or (lambda _k, _d: None)
        session_state = ToolSessionState(evidence=self.evidence, run=uuid.uuid4().hex[:8])
        if (bound := recorder.current()) is not None:
            bound.run = session_state.run
        # tools an earlier turn loaded stay callable
        session_state.load(loaded_earlier(history, self.skill_registry), self.registry)
        limits = self.config.limits
        loop = asyncio.get_running_loop()
        wrap_up_at = loop.time() + wrap_up_offset(limits)
        wait_for_answers = self._wait_for_answers

        async def ask_questions(questions: list[dict[str, Any]]) -> list[dict[str, Any]]:
            remaining = min(self._elicit_timeout_s, wrap_up_at - loop.time())
            if wait_for_answers is None or remaining <= 0:
                return []
            return await wait_for_answers(questions, remaining)

        context = RunContext(
            session_state,
            SkillSessionState(),
            emit,
            elicit_timeout_s=self._elicit_timeout_s,
            memory=self._memory,
            policy=self._policy,
            ask_questions=ask_questions if wait_for_answers is not None else None,
        )
        registry = self._bind(self.registry, context) if self._bind else self.registry
        system_prompt = build_system_prompt(
            registry,
            skill_registry=self.skill_registry,
            mode=self._mode,
            memory=(
                self._memory.block(editable=self._policy is not RunPolicy.SCHEDULED)
                if self._memory
                else ""
            ),
            policy=self._policy,
            delivery=self._delivery,
        )
        att_list = list(attachments) if attachments else []
        prompt_text = f"{question}\n\n{reference_data}" if reference_data else question
        user_content: Any = (
            [{"type": "text", "text": prompt_text}, *att_list] if att_list else prompt_text
        )
        user_message = {
            "role": "user",
            "content": user_content,
        }
        state = RunState(
            messages=[{"role": "system", "content": system_prompt}, *(history or []), user_message],
            wrap_up_at=wrap_up_at,
            evidence_from=len(self.evidence),
            turn_from=1 + len(history or []),
        )
        started = time.monotonic()

        # One hard ceiling over the whole run (model calls, their retries/backoff, tool
        # execution, and the grounding review) via a single structured-timeout scope. On
        # expiry the in-flight await is cancelled; the state (updated in place) still carries
        # an accurate round count and any drafted answer.
        with metered() as usage:
            try:
                async with asyncio.timeout(limits.run_timeout_s):
                    await Run(self, state, registry, session_state, emit).drive()
            except TimeoutError:
                # the optional passes after an answer may run out of time; the answer stands
                if state.termination is not Termination.COMPLETED:
                    state.termination = Termination.TIMEOUT

            if (
                self._council is not None
                and state.termination.completed
                and (draft := last_text(state.messages[state.turn_from :]))
            ):
                await self._run_council(question, draft, state, registry, session_state, emit)

        # A run that hit a budget (time or steps) having written nothing says why, and what to try
        # (usually a smaller model not converging). It is the outcome, not something it said.
        if (
            state.termination in (Termination.TIMEOUT, Termination.MAX_ROUNDS)
            and not state.error
            and not last_text(state.messages[state.turn_from :])
        ):
            budget = "time budget" if state.termination is Termination.TIMEOUT else "step budget"
            state.error = (
                f"Stopped before answering: the run hit its {budget}. This can happen when a "
                "smaller/local backbone doesn't converge on a complex, multi-part question; try a "
                "narrower question or a more capable backbone."
            )

        user_message["content"] = (
            [{"type": "text", "text": question}, *att_list] if att_list else question
        )
        return self._build_result(
            question, state, elapsed_s=round(time.monotonic() - started, 3), usage=usage, emit=emit
        )

    async def _verify_council_gaps(
        self,
        question: str,
        checks: tuple[str, ...],
        state: RunState,
        registry: ToolRegistry,
        session_state: ToolSessionState,
        emit: EventCallback,
    ) -> VerificationPassResult:
        """Run one bounded, read-only tool-calling pass on the chairman profile to close material
        diligence gaps flagged by council reviewers. Respects both ``max_verify_tool_calls`` and
        the remaining per-run ``limits.max_tool_calls`` budget, and validates each check outcome
        against substantive retrieved evidence."""
        assert self._council is not None
        spec = self._council
        run_limit = self.config.limits.max_tool_calls
        remaining_run_calls = (
            max(0, run_limit - len(state.tool_log)) if run_limit is not None else None
        )
        max_calls = (
            min(spec.config.max_verify_tool_calls, remaining_run_calls)
            if remaining_run_calls is not None
            else spec.config.max_verify_tool_calls
        )
        if max_calls <= 0:
            return VerificationPassResult(
                summary="",
                evidence_ids=(),
                outcomes=tuple(FollowUpOutcome(check=c, status="unresolved") for c in checks),
            )

        before_ev = len(self.evidence)
        # Make primary KAP filing retrieval directly callable during verification when registered.
        session_state.load(["data_market_istfin_filing_passage"], registry)
        caller = ModelCaller(provider_for(spec.chairman, self.client), spec.chairman, self.config)
        existing_ids = ", ".join(r.id for r in self.evidence.all()) or "(none)"
        checklist = "\n".join(f"{idx}. {item}" for idx, item in enumerate(checks, start=1))
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": _COUNCIL_VERIFY_SYSTEM},
            {
                "role": "user",
                "content": (
                    f"Question: {question.strip()}\n\n"
                    f"Already collected evidence IDs: {existing_ids}\n\n"
                    f"Requested follow-up checks:\n{checklist}\n\n"
                    "Fetch only the missing primary records needed to resolve these checks."
                ),
            },
        ]
        calls_used = 0
        read_ids: list[str] = []
        summary = ""
        for step in range(spec.config.max_verify_rounds + 1):
            last = step == spec.config.max_verify_rounds or calls_used >= max_calls
            if last and step > 0:
                messages.append(
                    {
                        "role": "user",
                        "content": "Summarize the verified findings concisely now. No more tools.",
                    }
                )
            schemas = (
                None
                if last
                else [
                    s
                    for s in session_state.visible_schemas(registry)
                    if s.get("function", {}).get("name") not in _VERIFIER_BLOCKED_TOOLS
                ]
            )
            turn = await caller.turn(messages, schemas, purpose=Purpose.OPTIONAL)
            if turn is None:
                break
            messages.append(turn.to_message())
            if not turn.tool_calls or last:
                summary = (turn.content or "").strip()
                break
            allowed = max(0, max_calls - calls_used)
            for tc in turn.tool_calls[:allowed]:
                if tc.name in _VERIFIER_BLOCKED_TOOLS:
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": (
                                f"Error: tool {tc.name!r} is not allowed during council "
                                "verification."
                            ),
                        }
                    )
                    continue
                calls_used += 1
                args = tool_arguments(tc.arguments)
                round_no = state.rounds + step + 1
                events.send(
                    emit, events.ToolCall(name=tc.name, call_id=tc.id, args=args, round=round_no)
                )
                started = time.monotonic()
                result = await dispatch_json_args(
                    tc.name,
                    tc.arguments,
                    registry=registry,
                    session_state=session_state,
                    call_id=tc.id,
                    emit=emit,
                )
                events.send(
                    emit,
                    events.ToolResult(
                        name=tc.name,
                        call_id=tc.id,
                        ok=result.ok,
                        elapsed_s=round(time.monotonic() - started, 2),
                        round=round_no,
                        result=_ui_tool_result(result),
                    ),
                )
                if (rec_ev := _record_event(tc.name, args, result)) is not None:
                    events.send(emit, events.DataRecord(call_id=tc.id, **rec_ev))
                if result.ok and result.name == "evidence" and (eid := result.args.get("id")):
                    eid_str = str(eid)
                    if eid_str not in read_ids:
                        read_ids.append(eid_str)
                messages.append(result.to_message(tc.id))
                state.tool_log.append(result.to_log())
            for tc in turn.tool_calls[allowed:]:
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": "Error: council verification tool limit reached.",
                    }
                )
        new_ids = [r.id for r in self.evidence.all()[before_ev:]]
        touched_ids = tuple(dict.fromkeys([*new_ids, *read_ids]))
        outcomes = parse_follow_up_outcomes(
            checks,
            summary,
            allowed_evidence_ids=set(touched_ids),
            records={r.id: r for r in self.evidence.all() if r.id in touched_ids},
        )
        return VerificationPassResult(
            summary=summary if touched_ids else "",
            evidence_ids=touched_ids,
            outcomes=outcomes,
        )

    async def _run_council(
        self,
        question: str,
        draft: str,
        state: RunState,
        registry: ToolRegistry,
        session_state: ToolSessionState,
        emit: EventCallback,
    ) -> None:
        """Run the post-research shared-evidence council under its own timeout budget.
        On timeout or council failure, keep the unreviewed draft with an explicit note."""
        assert self._council is not None
        base_records = list(self.evidence.all()[state.evidence_from :] or self.evidence.all())
        if not base_records:
            state.council_error = "Council review skipped: no evidence records available."
            state.council_trace = {
                "status": "skipped",
                "error": state.council_error,
                "follow_up_checks": [],
                "verified_evidence_ids": [],
            }
            flagged = draft + _COUNCIL_NO_EVIDENCE_NOTE
            replace_last_text(state.messages, state.turn_from, flagged)
            if state.ranking_contract is None:
                events.send(emit, events.LastMessage(content=flagged))
            return
        base_ids = {r.id for r in base_records}

        def _merged_records():
            extra = [r for r in self.evidence.all() if r.id not in base_ids]
            return [*base_records, *extra]

        citations_fn = self._citations_snapshot or (lambda: [])
        citations = citations_fn()
        try:
            result = await run_council(
                question,
                draft,
                base_records,
                citations,
                spec=self._council,
                config=self.config,
                client=self.client,
                on_event=emit,
                ranking_guidance=evaluate_ranking_gate(
                    state.ranking_contract, self.evidence
                ).report_guidance()
                if state.ranking_contract is not None
                else "",
                verify_gaps=lambda checks: self._verify_council_gaps(
                    question, checks, state, registry, session_state, emit
                ),
                records_snapshot=_merged_records,
                citations_snapshot=citations_fn,
            )
        except asyncio.CancelledError:
            raise
        except (CouncilError, TimeoutError, Exception) as exc:  # noqa: BLE001
            detail = (
                "Council review timed out."
                if isinstance(exc, TimeoutError)
                else str(exc) or type(exc).__name__
            )
            _LOG.warning("Council pass failed; returning unreviewed draft (%s)", detail)
            state.council_error = detail
            state.council_trace = {
                "status": "failed",
                "error": detail,
                "follow_up_checks": [],
                "verified_evidence_ids": [],
            }
            flagged = draft + _COUNCIL_FALLBACK_NOTE
            replace_last_text(state.messages, state.turn_from, flagged)
            if state.ranking_contract is None:
                events.send(emit, events.LastMessage(content=flagged))
            return

        state.council_used = True
        state.council_models = list(result.reviewer_models)
        state.council_chairman = result.chairman_model
        state.council_trace = {
            "status": "completed",
            "reviewer_models": list(result.reviewer_models),
            "chairman_model": result.chairman_model,
            "failed_reviewers": list(result.failed_reviewers),
            "follow_up_checks": list(result.follow_up_checks),
            "follow_up_outcomes": [o.to_dict() for o in result.follow_up_outcomes],
            "verification_status": result.verification_status,
            "verified_evidence_ids": list(result.verified_evidence_ids),
            "reviews": [{"label": label, "critique": body} for label, body in result.reviews],
        }
        replace_last_text(state.messages, state.turn_from, result.text)
        if state.ranking_contract is None:
            events.send(emit, events.LastMessage(content=result.text))

    def _build_result(
        self,
        question: str,
        state: RunState,
        *,
        elapsed_s: float,
        usage: Usage,
        emit: EventCallback,
    ) -> dict[str, Any]:
        """The single exit point: assemble the trajectory, applying the finalize hook
        (citation post-processing) when present."""
        text = last_text(state.messages[state.turn_from :])
        ranking_gate: dict[str, Any] | None = None
        if state.ranking_contract is not None and text:
            gate_result = evaluate_ranking_gate(state.ranking_contract, self.evidence)
            ranking_gate = gate_result.to_dict()
            note = next(
                (
                    n
                    for n in (_COUNCIL_NO_EVIDENCE_NOTE, _COUNCIL_FALLBACK_NOTE)
                    if state.council_error and text.endswith(n)
                ),
                "",
            )
            text = gate_result.enforce_report(text.removesuffix(note), question) + note
            replace_last_text(state.messages, state.turn_from, text)
        citation_stats: dict[str, Any] = {}
        if self._finalize is not None and text:
            text, citation_stats = self._finalize(text)
        if ranking_gate is not None:
            events.send(emit, events.LastMessage(content=text))
        events.send(emit, events.Done(termination=state.termination.value))
        return {
            "question": question,
            "text": text,
            "termination": state.termination.value,
            "error": state.error,
            "rounds": state.rounds,
            "messages": state.messages,
            "tool_log": state.tool_log,
            "citation_stats": citation_stats,
            "grounding_reviewed": state.grounding_reviewed,
            "verified": state.verified,
            "council_used": state.council_used,
            "council_models": state.council_models,
            "council_chairman": state.council_chairman,
            "council_error": state.council_error,
            "council_trace": state.council_trace,
            "ranking_gate": ranking_gate,
            "elapsed_s": elapsed_s,
            "model": self.profile.model,
            # tokens per profile over every call the run made (backbone, reader, review)
            "usage": usage,
            # the evidence this run recorded: what a session appends
            "evidence": self.evidence.to_list(since=state.evidence_from),
        }
