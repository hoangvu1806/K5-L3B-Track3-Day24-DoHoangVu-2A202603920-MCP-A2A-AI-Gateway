"""AG-UI backend: ``POST /agent`` takes a RunAgentInput and answers with an SSE event stream.

A message (or ``forwardedProps.case_id``) naming a case starts an investigation with the
unchanged ``workflow.solve_case``; any other message is a follow-up question answered from the
output of the last investigation in the same ``threadId``.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Any

from ag_ui.core import (
    BaseEvent,
    RunAgentInput,
    RunErrorEvent,
    RunFinishedEvent,
    RunStartedEvent,
    StateDeltaEvent,
    StateSnapshotEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
)
from ag_ui.encoder import EventEncoder

from student_agent.contracts import Contracts
from student_agent.fallback import emit_fallback_trace, insufficient_evidence_output
from student_agent.resilience import GatewayError, ResilientGateway, RetryPolicy
from student_agent.trace import TraceWriter
from student_agent.workflow import solve_case

from . import chat
from .observe import AttemptProbe, EventSink, ObservingGateway, ObservingTrace, new_id

CASE_IN_TEXT = re.compile(r"\b[A-Z][A-Z0-9]*_[A-Z0-9_]+\b")
SourceFactory = Callable[[], AbstractAsyncContextManager[Any]]


def _last_user_text(run_input: RunAgentInput) -> str:
    for message in reversed(run_input.messages or []):
        if getattr(message, "role", None) == "user":
            content = getattr(message, "content", "")
            if isinstance(content, str):
                return content
            return " ".join(getattr(part, "text", "") for part in content or [])
    return ""


def _leaves(exc: BaseException) -> list[BaseException]:
    """The MCP client's task group wraps errors in exception groups: report the real ones."""
    if isinstance(exc, BaseExceptionGroup):
        return [leaf for inner in exc.exceptions for leaf in _leaves(inner)]
    return [exc]


def _text_message(text: str, chunk: int = 48) -> list[BaseEvent]:
    message_id = new_id("msg")
    events: list[BaseEvent] = [TextMessageStartEvent(message_id=message_id, role="assistant")]
    events += [TextMessageContentEvent(message_id=message_id, delta=text[i:i + chunk])
               for i in range(0, len(text), chunk)]
    events.append(TextMessageEndEvent(message_id=message_id))
    return events


class AgentService:
    def __init__(
        self,
        *,
        cases: dict[str, dict[str, Any]],
        source_factory: SourceFactory,
        trace_path: Path,
        contracts: Contracts,
        solver: Callable[..., Any] = solve_case,
        retry_policy: RetryPolicy | None = None,
        sleep: Callable[[float], Any] = asyncio.sleep,
    ) -> None:
        self.cases = cases
        self.source_factory = source_factory
        self.trace_path = trace_path
        self.contracts = contracts
        self.solver = solver
        self.retry_policy = retry_policy
        self.sleep = sleep
        self.threads: dict[str, dict[str, Any]] = {}  # threadId -> last investigation output

    async def run(self, run_input: RunAgentInput) -> AsyncIterator[BaseEvent]:
        thread_id, run_id = run_input.thread_id, run_input.run_id
        yield RunStartedEvent(thread_id=thread_id, run_id=run_id)
        props = run_input.forwarded_props if isinstance(run_input.forwarded_props, dict) else {}
        text = _last_user_text(run_input)
        case_id = props.get("case_id") or self._case_in(text)
        try:
            if case_id:
                async for event in self._investigate(thread_id, str(case_id)):
                    yield event
            else:
                for event in self._answer(thread_id, text, run_input.state):
                    yield event
        except Exception as exc:  # any failure ends the stream cleanly, never hangs it
            message = "; ".join(f"{type(leaf).__name__}: {leaf}" for leaf in _leaves(exc))
            yield RunErrorEvent(message=message, code="AGENT_ERROR")
            return
        yield RunFinishedEvent(thread_id=thread_id, run_id=run_id)

    def _case_in(self, text: str) -> str | None:
        """A known case id in the message; else anything shaped like one (reported as unknown)."""
        tokens = CASE_IN_TEXT.findall(text)
        known = next((t for t in tokens if t in self.cases), None)
        return known or next((t for t in tokens if any(ch.isdigit() for ch in t)), None)

    # --- follow-up chat ------------------------------------------------------------------
    def _answer(self, thread_id: str, question: str, state: Any) -> list[BaseEvent]:
        output = self.threads.get(thread_id)
        if output is None and isinstance(state, dict) and isinstance(state.get("output"), dict):
            output = state["output"]
        return _text_message(chat.answer(question, output))

    # --- investigation -------------------------------------------------------------------
    async def _investigate(self, thread_id: str, case_id: str) -> AsyncIterator[BaseEvent]:
        case = self.cases.get(case_id)
        if case is None:
            raise ValueError(f"unknown case {case_id!r}")
        yield StateSnapshotEvent(snapshot={
            "status": "running", "case_id": case_id, "timeline": [], "output": None,
            "stats": None,
        })
        sink = EventSink()
        task = asyncio.create_task(self._solve(case, sink))
        try:
            while (event := await sink.queue.get()) is not None:
                yield event
            output, stats = await task  # re-raises the solver's error, if any
        except Exception:
            yield StateDeltaEvent(delta=[{"op": "replace", "path": "/status", "value": "error"}])
            raise
        finally:
            if not task.done():  # the client went away: stop the investigation
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task

        self.threads[thread_id] = output
        yield StateDeltaEvent(delta=[
            {"op": "replace", "path": "/output", "value": output},
            {"op": "replace", "path": "/stats", "value": stats},
            {"op": "replace", "path": "/status", "value": "done"},
        ])
        for event in _text_message(chat.summary(output)):
            yield event

    async def _solve(self, case: dict[str, Any], sink: EventSink) -> tuple[dict[str, Any], Any]:
        case_id = case["case_id"]
        trace = ObservingTrace(TraceWriter(self.trace_path, self.contracts), sink)
        try:
            async with self.source_factory() as raw:
                resilient = ResilientGateway(AttemptProbe(raw, sink), self.retry_policy,
                                             sleep=self.sleep)
                gateway = ObservingGateway(resilient, sink)
                trace.emit(case_id=case_id, event_type="case_received", actor="coordinator")
                try:
                    output = await self.solver(case, gateway, trace)
                except GatewayError as exc:
                    # Same policy as `day24 run`: an unreachable source is reported, not guessed.
                    output = insufficient_evidence_output(case_id, reason=f"TOOL_{exc.kind}")
                    emit_fallback_trace(trace, case_id, f"TOOL_{exc.kind}")
                self.contracts.validate_output(output, f"output of {case_id}")
                if output.get("case_id") != case_id:
                    raise ValueError("solver returned a mismatched case_id")
                trace.emit(case_id=case_id, event_type="case_finalized", actor="coordinator")
                stats = resilient.stats.as_dict()
            return output, stats
        finally:
            trace.close_open_steps()
            sink.close()


def build_app(service: AgentService, *, index_html: Path | None = None) -> Any:
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import FileResponse, JSONResponse, StreamingResponse
    from starlette.routing import Route

    page = index_html or Path(__file__).with_name("index.html")
    encoder = EventEncoder()

    async def index(_: Request) -> FileResponse:
        return FileResponse(page, media_type="text/html; charset=utf-8")

    async def cases(_: Request) -> JSONResponse:
        return JSONResponse({"case_ids": sorted(service.cases)})

    async def agent(request: Request) -> StreamingResponse:
        run_input = RunAgentInput.model_validate(await request.json())

        async def stream() -> AsyncIterator[str]:
            async for event in service.run(run_input):
                yield encoder.encode(event)

        return StreamingResponse(stream(), media_type=encoder.get_content_type(),
                                 headers={"Cache-Control": "no-cache"})

    return Starlette(routes=[
        Route("/", index),
        Route("/api/cases", cases),
        Route("/agent", agent, methods=["POST"]),
    ])
