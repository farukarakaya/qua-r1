# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""One research run as bounded ReAct stages over :class:`RunState`."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any

from trading_r1.contract import events
from trading_r1.providers.base import AssistantTurn, ToolCall, tool_arguments
from trading_r1.providers.usage import TokenBudgetExceeded
from trading_r1.runtime.arg_coercion import coerce_args
from trading_r1.runtime.chaining import embed_references, referenced_ids
from trading_r1.runtime.checkpoint import DecisionCheckpoint, DecisionNotes
from trading_r1.runtime.dispatch import DispatchResult, dispatch_json_args
from trading_r1.runtime.model_call import CONTEXT_FULL, ContextFull, Purpose, Trimmed, WrapUpDue
from trading_r1.runtime.prompts import VERIFY_PROMPT, WRAP_UP_PROMPT
from trading_r1.runtime.redact import failure_text
from trading_r1.runtime.run_state import EventCallback, RunState, Termination, harness_note
from trading_r1.runtime.sources import active_source_lines
from trading_r1.runtime.tool_registry import ToolRegistry, ToolSessionState

if TYPE_CHECKING:
    from trading_r1.runtime.agent import Agent

_LOG = logging.getLogger(__name__)

_EVIDENCE_LOOP_NUDGE_AT = 4
_EVIDENCE_LOOP_NOTE = (
    "You have called `evidence` in several consecutive rounds without other tool calls. "
    "Stop reloading old records one by one: use figures already gathered or reference them "
    "with `prev:<id>.<path>` in `calc`, then continue remaining research or write the report."
)
_VERIFY_FINAL_PROMPT = (
    "Tools are unavailable in this step. Finish verification now using the evidence "
    "already gathered: return only VERIFIED_UNCHANGED, only INSUFFICIENT_EVIDENCE, "
    "or the complete corrected report preserving the original format and section headings."
)
_SUBJECT_ARGS = ("symbol", "symbols", "series", "category", "query", "date")
_TOOL_BARRIERS = {
    "load_tool",
    "load_skill",
    "update_plan",
    "ask_user",
    "core_record_discovery",
    "evidence",
    "compose_citations",
}


def _rewritten(turn: AssistantTurn, content: str) -> dict[str, Any]:
    """The turn's assistant message with rewritten text, keeping its native state."""
    message = turn.to_message()
    message["content"] = content
    return message


def _record_event(name: str, args: dict[str, Any], result: DispatchResult) -> dict | None:
    if not (result.ok and result.evidence_id and result.result_kind == "data"):
        return None
    meta = result.meta
    subject = meta.get("subject") or next((args[k] for k in _SUBJECT_ARGS if args.get(k)), None)
    if isinstance(subject, list):
        subject = ", ".join(map(str, subject))
    return {
        "id": result.evidence_id,
        "tool": name.removeprefix("data_"),
        "subject": str(subject) if subject is not None else None,
        "view": meta.get("view") or args.get("view") or args.get("statement"),
        "as_of": meta.get("as_of"),
        "source": meta.get("source"),
    }


class Run:
    """The stages of one run over its state."""

    def __init__(
        self,
        agent: Agent,
        state: RunState,
        registry: ToolRegistry,
        session_state: ToolSessionState,
        emit: EventCallback,
    ) -> None:
        self.agent = agent
        self.cfg = agent.config
        self.state = state
        self.registry = registry
        self.session_state = session_state
        self.emit = emit
        self._consecutive_evidence_rounds = 0

    def _tool_limit_reached(self) -> bool:
        limit = self.cfg.limits.max_tool_calls
        return limit is not None and len(self.state.tool_log) >= limit

    def model_messages(self) -> list[dict[str, Any]]:
        if self.state.checkpoint is None:
            return self.state.messages
        return self.state.checkpoint.project(
            self.state.messages, current_run=self.session_state.run
        )

    def send(self, event: events.Event) -> None:
        events.send(self.emit, event)

    async def drive(self) -> None:
        """Drive the ReAct loop until answer, budget wrap-up, or terminal failure."""
        state = self.state
        limits = self.cfg.limits
        while True:
            if state.rounds and (
                state.rounds >= limits.max_rounds
                or self._tool_limit_reached()
                or asyncio.get_running_loop().time() >= state.wrap_up_at
            ):
                await self.wrap_up()
                return
            state.rounds += 1
            turn = await self.model_step()
            if turn is None:
                return
            state.messages.append(turn.to_message())
            if turn.tool_calls:
                await self.tool_step(turn)
                continue
            state.termination = Termination.of_finish(turn.finish_reason)
            return

    def _on_trim(self, trimmed: Trimmed) -> None:
        self.send(
            events.Compaction(
                stage="end",
                how="trim",
                tokens_before=trimmed.tokens_before,
                tokens_after=trimmed.tokens_after,
            )
        )

    async def model_step(self) -> AssistantTurn | None:
        state = self.state
        try:
            turn = await self.agent.caller.turn(
                self.model_messages(),
                self.session_state.visible_schemas(self.registry),
                deadline=state.wrap_up_at,
                on_trim=self._on_trim,
            )
        except WrapUpDue:
            await self.wrap_up()
            return None
        except ContextFull:
            state.termination = Termination.CONTEXT_FULL
            state.error = CONTEXT_FULL
            self.send(events.RunError(error=CONTEXT_FULL))
            return None
        except TokenBudgetExceeded:
            raise
        except Exception as exc:  # noqa: BLE001
            state.termination = Termination.ERROR
            state.error = failure_text(exc)
            self.send(events.RunError(error=state.error))
            return None
        if turn is None:
            state.termination = Termination.ERROR
            failure = self.agent.caller.last_failure
            state.error = failure
            self.send(events.RunError(error=failure or "model call failed after recovery"))
            return None
        return turn

    async def tool_step(self, turn: AssistantTurn) -> None:
        """Dispatch independent calls together and append results in model order."""
        state = self.state
        max_calls = self.cfg.limits.max_tool_calls
        allowed = (
            len(turn.tool_calls) if max_calls is None else max(0, max_calls - len(state.tool_log))
        )
        work = turn.tool_calls[:allowed]
        concurrency = self.cfg.limits.tool_concurrency
        parallel = concurrency > 1 and not any(self._has_unresolved_refs(tc) for tc in work)
        slots = asyncio.Semaphore(concurrency)
        notes: DecisionNotes | None = None
        checkpoint_call_id = ""

        def append_result(tc: ToolCall, result: DispatchResult) -> None:
            nonlocal notes, checkpoint_call_id
            message = result.to_message(tc.id)
            if result.ok and result.name == "update_plan":
                decision = getattr(result.validated_args, "decision", None)
                if isinstance(decision, DecisionNotes):
                    notes = decision
                    checkpoint_call_id = tc.id
            if result.ok and result.name == "evidence" and (id_ := result.args.get("id")):
                path = result.args.get("path")
                message["_pointer"] = f"[Evidence read: {id_}{'.' + path if path else ''}]"
            state.messages.append(message)
            state.tool_log.append(result.to_log())

        async def execute_bounded(tc: ToolCall) -> DispatchResult:
            async with slots:
                return await self._execute(tc)

        batch: list[ToolCall] = []

        async def flush() -> None:
            if not batch:
                return
            tasks: list[asyncio.Task[DispatchResult]] = []
            try:
                async with asyncio.TaskGroup() as group:
                    tasks = [group.create_task(execute_bounded(tc)) for tc in batch]
            finally:
                for tc, task in zip(batch, tasks, strict=True):
                    if not task.cancelled() and task.exception() is None:
                        append_result(tc, task.result())
                batch.clear()

        for tc in work:
            spec = self.registry.get(tc.name)
            if not parallel or (spec is not None and spec.name in _TOOL_BARRIERS):
                await flush()
                append_result(tc, await self._execute(tc))
            else:
                batch.append(tc)
        await flush()
        for tc in turn.tool_calls[allowed:]:
            state.messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": "Error: per-run tool call limit reached.",
                }
            )
            state.tool_log.append(
                {"name": tc.name, "args": {}, "ok": False, "error": "tool_limit_reached"}
            )
        if notes is not None:
            state.checkpoint = DecisionCheckpoint.commit(
                notes,
                self.session_state.evidence,
                run=self.session_state.run,
                round_=state.rounds,
                call_id=checkpoint_call_id,
            )
        if work and all(tc.name == "evidence" for tc in work):
            self._consecutive_evidence_rounds += 1
            if self._consecutive_evidence_rounds == _EVIDENCE_LOOP_NUDGE_AT or (
                self._consecutive_evidence_rounds > _EVIDENCE_LOOP_NUDGE_AT
                and (self._consecutive_evidence_rounds - _EVIDENCE_LOOP_NUDGE_AT) % 3 == 0
            ):
                state.messages.append(harness_note(_EVIDENCE_LOOP_NOTE))
        else:
            self._consecutive_evidence_rounds = 0

    def _has_unresolved_refs(self, tc: ToolCall) -> bool:
        spec = self.registry.get(tc.name)
        if spec is None:
            return False
        args = coerce_args(tool_arguments(tc.arguments), spec.args)
        if spec.inline_refs:
            args, _ = embed_references(args, *spec.inline_refs)
        return any(self.session_state.evidence.get(id_) is None for id_ in referenced_ids(args))

    async def _execute(self, tc: ToolCall) -> DispatchResult:
        round_no = self.state.rounds
        args = tool_arguments(tc.arguments)
        self.send(events.ToolCall(name=tc.name, call_id=tc.id, args=args, round=round_no))
        started = time.monotonic()
        result = await dispatch_json_args(
            tc.name,
            tc.arguments,
            registry=self.registry,
            session_state=self.session_state,
            call_id=tc.id,
            emit=self.emit,
        )
        self.send(
            events.ToolResult(
                name=tc.name,
                call_id=tc.id,
                ok=result.ok,
                elapsed_s=round(time.monotonic() - started, 2),
                round=round_no,
            )
        )
        if (record := _record_event(tc.name, args, result)) is not None:
            self.send(events.DataRecord(call_id=tc.id, **record))
        return result

    async def verify_answer(self, guidance: str = "") -> None:
        """Review either kind of completed report within the remaining run deadline."""
        state = self.state
        if not state.termination.completed:
            state.verification = f"skipped_{state.termination.value}"
            return
        draft = state.messages[-1].get("content", "").strip()
        if not draft:
            state.verification = "empty_draft"
            return
        if not any(t.get("evidence") for t in state.tool_log):
            state.verification = "no_evidence"
            return
        state.original_draft = draft
        checked = await self.verify(draft, guidance=guidance)
        if checked is None:
            if state.verification == "disabled":
                state.verification = "empty_reply"
        elif checked == "INSUFFICIENT_EVIDENCE":
            state.verification = "insufficient_evidence"
        else:
            state.verification = "unchanged" if checked == draft else "revised"

    async def verify(self, draft: str, *, guidance: str = "") -> str | None:
        """Check report numbers against recorded evidence and recompute derived values."""
        state = self.state
        self.send(events.Phase(label="verify"))
        before = list(state.messages)
        report: str | None = None
        report_turn: AssistantTurn | None = None
        prompt = f"{VERIFY_PROMPT}\n\n{guidance}" if guidance else VERIFY_PROMPT
        try:
            for step in range(self.cfg.verify.max_rounds + 1):
                last = step == self.cfg.verify.max_rounds or self._tool_limit_reached()
                if step == 0:
                    content = f"{prompt}\n\n{_VERIFY_FINAL_PROMPT}" if last else prompt
                    state.messages.append({"role": "user", "content": content})
                elif last:
                    state.messages.append({"role": "user", "content": _VERIFY_FINAL_PROMPT})
                try:
                    turn = await self.agent.caller.turn(
                        self.model_messages(),
                        None if last else self.session_state.visible_schemas(self.registry),
                        purpose=Purpose.OPTIONAL,
                        escalate_length=True,
                    )
                except Exception as exc:
                    state.verification = f"error_{type(exc).__name__}"
                    break
                if turn is None:
                    state.verification = self.agent.caller.last_failure or "no_reply"
                    break
                if turn.finish_reason not in ("stop", "tool_calls"):
                    state.verification = f"finish_{turn.finish_reason}"
                    break
                state.messages.append(turn.to_message())
                if turn.tool_calls:
                    if last:
                        state.verification = "unexpected_tool_call"
                        break
                    await self.tool_step(turn)
                    continue
                if turn.finish_reason != "stop":
                    state.verification = "missing_tool_call"
                    break
                report = turn.content.strip() or None
                if report == "VERIFIED_UNCHANGED":
                    return draft
                if report == "INSUFFICIENT_EVIDENCE":
                    return report
                if report:
                    report_turn = turn
                break
        finally:
            state.messages[:] = (
                [*before[:-1], _rewritten(report_turn, report)]
                if report and report_turn is not None
                else before
            )
        return report

    async def wrap_up(self) -> None:
        """Write a final no-tools report when the run reaches its budget or deadline."""
        state = self.state
        at = (
            Termination.MAX_ROUNDS
            if state.rounds >= self.cfg.limits.max_rounds or self._tool_limit_reached()
            else Termination.TIMEOUT
        )
        self.send(events.Phase(label="report"))
        wrap_text = WRAP_UP_PROMPT
        if source_lines := active_source_lines():
            wrap_text += "\n\nNumbered sources available for [N] citations:\n" + "\n".join(
                source_lines
            )
        prompt = harness_note(wrap_text)
        try:
            response = await self.agent.caller.turn(
                [*self.model_messages(), prompt], None, purpose=Purpose.FINAL, keep_recent=0
            )
        except TokenBudgetExceeded:
            raise
        except Exception:  # noqa: BLE001
            _LOG.warning("wrap-up call failed; the run ends at its %s", at.value, exc_info=True)
            state.termination = at
            return
        report = response.content.strip() if response else ""
        if not report:
            _LOG.warning("wrap-up returned no content; the run ends at its %s", at.value)
            state.termination = at
            state.error = self.agent.caller.last_failure
            return
        state.messages += [prompt, _rewritten(response, report)]
        state.termination = Termination.BUDGET_REPORT
