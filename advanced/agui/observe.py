"""Observers that turn the unchanged ``solve_case`` into a stream of AG-UI events.

    solve_case ──▶ ObservingGateway ──▶ ResilientGateway ──▶ AttemptProbe ──▶ MCP Evidence Gateway
        │               TOOL_CALL_*                              retry entries in the timeline
        └────▶ ObservingTrace ──▶ TraceWriter (traces/agui-trace.jsonl)
                    STATE_DELTA add /timeline/-, STEP_STARTED / STEP_FINISHED

Only summaries leave the backend: a tool result carries ``evidence_ref``, ``domain``, ``found``
and the attempt count, never the evidence data itself.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import secrets
from typing import Any

from ag_ui.core import (
    BaseEvent,
    StateDeltaEvent,
    StepFinishedEvent,
    StepStartedEvent,
    ToolCallArgsEvent,
    ToolCallEndEvent,
    ToolCallResultEvent,
    ToolCallStartEvent,
)

from student_agent.resilience import GatewayError, ResilientGateway, ToolOutcome, classify
from student_agent.trace import TraceWriter

# The AG-UI tool call that is currently running in this task (set by ObservingGateway, read by
# AttemptProbe two layers further down, so retries are attributed to the right call).
_current_call: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "agui_current_call", default=None
)


def new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_urlsafe(9)}"


class EventSink:
    """Queue between the solver task and the SSE generator."""

    def __init__(self) -> None:
        self.queue: asyncio.Queue[BaseEvent | None] = asyncio.Queue()

    def put(self, event: BaseEvent) -> None:
        self.queue.put_nowait(event)

    def timeline(self, entry: dict[str, Any]) -> None:
        self.put(StateDeltaEvent(delta=[{"op": "add", "path": "/timeline/-", "value": entry}]))

    def close(self) -> None:
        self.queue.put_nowait(None)


class AttemptProbe:
    """Wraps the raw MCP source *under* the retry layer, so it sees every attempt, failed or not."""

    def __init__(self, inner: Any, sink: EventSink) -> None:
        self._inner = inner
        self._sink = sink

    async def list_tools(self) -> list[str]:
        return await self._inner.list_tools()

    async def call(self, tool_name: str, *, case_id: str, **arguments: str) -> dict[str, Any]:
        current = _current_call.get()
        if current is not None:
            current["attempts"] += 1
        try:
            return await self._inner.call(tool_name, case_id=case_id, **arguments)
        except Exception as exc:
            kind = classify(exc)
            self._sink.timeline({
                "kind": "attempt_failed",
                "tool_call_id": current["id"] if current else None,
                "tool_name": tool_name,
                "attempt": current["attempts"] if current else None,
                "error_kind": str(kind) if kind else type(exc).__name__,
            })
            raise


class ObservingGateway:
    """Same interface as ResilientGateway; each logical call becomes TOOL_CALL_START..RESULT."""

    def __init__(self, inner: ResilientGateway, sink: EventSink) -> None:
        self._inner = inner
        self._sink = sink

    @property
    def stats(self) -> Any:
        return self._inner.stats

    async def list_tools(self) -> list[str]:
        return await self._inner.list_tools()

    def forget_case(self, case_id: str) -> None:
        self._inner.forget_case(case_id)

    async def call(self, tool_name: str, *, case_id: str, **arguments: str) -> dict[str, Any]:
        call = {"id": new_id("tc"), "attempts": 0}
        sink = self._sink
        sink.put(ToolCallStartEvent(tool_call_id=call["id"], tool_call_name=tool_name))
        sink.put(ToolCallArgsEvent(tool_call_id=call["id"],
                                   delta=json.dumps({"case_id": case_id, **arguments})))
        sink.put(ToolCallEndEvent(tool_call_id=call["id"]))
        token = _current_call.set(call)
        summary: dict[str, Any] = {"tool_name": tool_name}
        try:
            evidence = await self._inner.call(tool_name, case_id=case_id, **arguments)
            data = evidence.get("data")
            summary.update(
                evidence_ref=evidence["evidence_ref"],
                domain=evidence["domain"],
                found=bool(data.get("found", True)) if isinstance(data, dict) else True,
            )
            return evidence
        except GatewayError as exc:
            summary["error_kind"] = str(exc.kind)
            raise
        except BaseException as exc:
            summary["error_kind"] = type(exc).__name__
            raise
        finally:
            _current_call.reset(token)
            summary["attempts"] = call["attempts"]  # 0 = answered from the idempotency cache
            sink.put(ToolCallResultEvent(message_id=new_id("msg"), tool_call_id=call["id"],
                                         role="tool", content=json.dumps(summary)))

    async def try_call(self, tool_name: str, *, case_id: str, **arguments: str) -> ToolOutcome:
        try:
            evidence = await self.call(tool_name, case_id=case_id, **arguments)
        except GatewayError as exc:
            return ToolOutcome(False, None, exc.kind, str(exc), exc.idempotency_key)
        return ToolOutcome(True, evidence, None, None, "")


class ObservingTrace:
    """Writes the trace as usual, then mirrors it as timeline deltas and AG-UI steps."""

    def __init__(self, inner: TraceWriter, sink: EventSink) -> None:
        self._inner = inner
        self._sink = sink
        self._open: dict[str, str] = {}  # agent -> step name currently running

    def emit(self, **kwargs: Any) -> dict[str, Any]:
        event = self._inner.emit(**kwargs)
        entry = {"kind": "trace", **{key: event[key] for key in (
            "event_type", "actor", "occurred_at") if key in event}}
        for key in ("target", "decision_code", "tool_name", "evidence_refs"):
            if key in event:
                entry[key] = event[key]
        self._sink.timeline(entry)

        kind, actor, target = event["event_type"], event["actor"], event.get("target")
        if kind == "task_assigned" and target:
            self._finish(target)
            name = f"{target}: {event.get('decision_code') or 'TASK'}"
            self._open[target] = name
            self._sink.put(StepStartedEvent(step_name=name))
        elif kind in ("handoff", "verification_completed"):
            self._finish(actor)
        return event

    def _finish(self, agent: str) -> None:
        name = self._open.pop(agent, None)
        if name is not None:
            self._sink.put(StepFinishedEvent(step_name=name))

    def close_open_steps(self) -> None:
        """A step left open by an error is still closed, so every STEP_STARTED has its pair."""
        for agent in list(self._open):
            self._finish(agent)
