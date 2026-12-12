"""AG-UI stream of the real workflow.solve_case against the mock Evidence Gateway, in-process."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from ag_ui.core import RunAgentInput
from ag_ui.encoder import EventEncoder
from mcp import Client

from advanced.agui.app import AgentService, build_app
from evidence_mock.server import EvidenceService, build_server
from evidence_mock.world import WORLD_VERSION, World
from student_agent.contracts import Contracts
from student_agent.mcp_gateway import EvidenceGateway
from student_agent.resilience import RetryPolicy

ROOT = Path(__file__).resolve().parents[2]
CONTRACTS = Contracts(ROOT / "contracts" / "schemas")
WORKFLOW_EVENTS = {"case_received", "task_assigned", "handoff", "verification_completed",
                   "case_finalized"}

CASE = {
    "case_id": "CASE_A",
    "channel": "email",
    "received_at": "2018-01-10T10:00:00Z",
    "customer_id": "c1",
    "referenced_order_ids": ["o1"],
    "customer_message": "My order o1 was canceled but I was still charged R$ 12.00. Refund me.",
}


def world() -> dict[str, Any]:
    return {
        "world_version": WORLD_VERSION,
        "orders": {"o1": {"order_id": "o1", "customer_id": "c1", "order_status": "canceled"}},
        "items": {"o1": [{"item_id": "o1#1", "product_id": "p1", "seller_id": "s1",
                          "price": 10.0, "freight_value": 2.0}]},
        "payments": {"o1": [{"payment_reference": "pay1", "payment_value": 12.0,
                             "status": "captured"}]},
        "shipments": {},
        "refunds": {},
        "sellers": {"s1": {"seller_id": "s1"}},
        "customers": {"c1": {"customer_id": "c1"}},
        "products": {"p1": {"product_id": "p1"}},
        "policies": {"refund": {"canceled_or_unavailable_after_payment": "refund_full",
                                "refund_line_entity": "order_id"}},
        "case_scopes": {"CASE_A": {"order_ids": ["o1"]}},
    }


async def no_sleep(_: float) -> None:
    return None


def make_service(tmp_path: Path, *, fault_rate: float = 0.0, seed: int | None = None,
                 solver: Any = None) -> AgentService:
    evidence = EvidenceService(World(world()), tmp_path / "audit.jsonl",
                               fault_rate=fault_rate, seed=seed)

    @contextlib.asynccontextmanager
    async def source() -> AsyncIterator[EvidenceGateway]:
        async with Client(build_server(evidence)) as client:
            yield EvidenceGateway(client.session, CONTRACTS)

    kwargs: dict[str, Any] = {}
    if solver is not None:
        kwargs["solver"] = solver
    return AgentService(cases={"CASE_A": CASE}, source_factory=source,
                        trace_path=tmp_path / "traces" / "agui-trace.jsonl", contracts=CONTRACTS,
                        retry_policy=RetryPolicy(max_attempts=5), sleep=no_sleep, **kwargs)


def run_input(text: str, thread: str = "t1", run: str = "r1", **props: Any) -> RunAgentInput:
    return RunAgentInput.model_validate({
        "threadId": thread, "runId": run, "state": {}, "tools": [], "context": [],
        "forwardedProps": props,
        "messages": [{"id": f"m_{run}", "role": "user", "content": text}],
    })


def collect(service: AgentService, data: RunAgentInput) -> list[dict[str, Any]]:
    """Events as the browser sees them: encoded to SSE, then parsed back."""
    encoder = EventEncoder()

    async def go() -> list[dict[str, Any]]:
        out = []
        async for event in service.run(data):
            frame = encoder.encode(event)
            assert frame.startswith("data: ") and frame.endswith("\n\n")
            out.append(json.loads(frame[len("data: "):]))
        return out

    return asyncio.run(go())


def apply_patch(doc: Any, ops: list[dict[str, Any]]) -> Any:
    for op in ops:
        parts = [p.replace("~1", "/").replace("~0", "~") for p in op["path"].split("/")[1:]]
        parent = doc
        for key in parts[:-1]:
            parent = parent[int(key)] if isinstance(parent, list) else parent[key]
        last = parts[-1]
        if op["op"] == "add" and isinstance(parent, list):
            parent.append(op["value"]) if last == "-" else parent.insert(int(last), op["value"])
        elif op["op"] in ("add", "replace"):
            parent[last] = op["value"]
        else:
            raise AssertionError(f"unexpected op {op['op']}")
    return doc


def check_ordering(events: list[dict[str, Any]]) -> None:
    types = [e["type"] for e in events]
    assert types[0] == "RUN_STARTED"
    assert types[-1] in ("RUN_FINISHED", "RUN_ERROR")
    assert types.count("RUN_FINISHED") + types.count("RUN_ERROR") == 1

    open_text: set[str] = set()
    tool_seen: dict[str, list[str]] = {}
    open_steps: list[str] = []
    for e in events[1:-1]:
        kind = e["type"]
        if kind == "TEXT_MESSAGE_START":
            assert e["messageId"] not in open_text
            open_text.add(e["messageId"])
        elif kind == "TEXT_MESSAGE_CONTENT":
            assert e["messageId"] in open_text and e["delta"]
        elif kind == "TEXT_MESSAGE_END":
            open_text.remove(e["messageId"])
        elif kind.startswith("TOOL_CALL_"):
            phase = kind.removeprefix("TOOL_CALL_")
            seen = tool_seen.setdefault(e["toolCallId"], [])
            expected = ["START", "ARGS", "END", "RESULT"][len(seen)]
            assert phase == expected, f"{e['toolCallId']}: {phase} after {seen}"
            seen.append(phase)
        elif kind == "STEP_STARTED":
            open_steps.append(e["stepName"])
        elif kind == "STEP_FINISHED":
            assert e["stepName"] in open_steps
            open_steps.remove(e["stepName"])
    assert not open_text, "every TEXT_MESSAGE_START needs an END"
    assert all(seen == ["START", "ARGS", "END", "RESULT"] for seen in tool_seen.values())
    assert not open_steps, f"steps never finished: {open_steps}"


def test_investigation_stream_follows_ordering_rules(tmp_path: Path) -> None:
    events = collect(make_service(tmp_path), run_input("Điều tra CASE_A"))
    check_ordering(events)
    types = [e["type"] for e in events]
    assert types[-1] == "RUN_FINISHED"
    assert {"STEP_STARTED", "STEP_FINISHED", "TOOL_CALL_RESULT", "STATE_DELTA"} <= set(types)
    # Tool results carry a summary only, never the evidence data.
    for result in (e for e in events if e["type"] == "TOOL_CALL_RESULT"):
        summary = json.loads(result["content"])
        assert set(summary) <= {"tool_name", "evidence_ref", "domain", "found", "attempts",
                                "error_kind"}
    # The demo trace goes to its own file, not the graded traces/trace.jsonl.
    assert (tmp_path / "traces" / "agui-trace.jsonl").is_file()
    assert not (tmp_path / "traces" / "trace.jsonl").exists()


def test_snapshot_plus_deltas_rebuild_final_state(tmp_path: Path) -> None:
    events = collect(make_service(tmp_path), run_input("go", case_id="CASE_A"))
    state: Any = None
    for e in events:
        if e["type"] == "STATE_SNAPSHOT":
            state = copy.deepcopy(e["snapshot"])
        elif e["type"] == "STATE_DELTA":
            state = apply_patch(state, e["delta"])
    assert state["status"] == "done"
    assert state["output"]["case_id"] == "CASE_A"
    assert state["output"]["assessment"]["primary_issue"] == "canceled_order_paid"
    assert state["output"]["financial_resolution"]["recommended_refund_brl"] == 12.0
    seen = {t["event_type"] for t in state["timeline"] if t["kind"] == "trace"}
    assert seen >= WORKFLOW_EVENTS


def test_follow_up_question_uses_output_of_same_thread(tmp_path: Path) -> None:
    service = make_service(tmp_path)
    collect(service, run_input("Điều tra CASE_A", thread="T", run="r1"))

    def reply(question: str, thread: str) -> str:
        events = collect(service, run_input(question, thread=thread, run="r2"))
        check_ordering(events)
        assert [e["type"] for e in events][-1] == "RUN_FINISHED"
        assert not any(e["type"].startswith("TOOL_CALL") for e in events)  # no new MCP calls
        return "".join(e["delta"] for e in events if e["type"] == "TEXT_MESSAGE_CONTENT")

    assert "12.0 BRL" in reply("Hoàn bao nhiêu?", "T")
    assert "platform" in reply("Ai chịu trách nhiệm?", "T")
    refs = service.threads["T"]["evidence_refs"]
    assert refs and all(ref in reply("Bằng chứng nào?", "T") for ref in refs)
    assert "chưa có kết quả" in reply("Hoàn bao nhiêu?", "OTHER_THREAD")


@pytest.mark.parametrize("error", [NotImplementedError("solve_case is not implemented"),
                                   RuntimeError("boom")])
def test_solver_error_ends_with_run_error(tmp_path: Path, error: Exception) -> None:
    async def broken(case: dict[str, Any], gateway: Any, trace: Any) -> dict[str, Any]:
        trace.emit(case_id=case["case_id"], event_type="task_assigned", actor="coordinator",
                   target="order-agent", decision_code="LOOKUP_ORDER")
        await gateway.call("get_order", case_id=case["case_id"], order_id="o1")
        raise error

    events = collect(make_service(tmp_path, solver=broken), run_input("Điều tra CASE_A"))
    check_ordering(events)
    assert events[-1]["type"] == "RUN_ERROR"
    assert type(error).__name__ in events[-1]["message"]


def test_unknown_case_is_a_run_error(tmp_path: Path) -> None:
    events = collect(make_service(tmp_path), run_input("x", case_id="NOPE_404"))
    assert [e["type"] for e in events] == ["RUN_STARTED", "RUN_ERROR"]


def test_retries_are_visible_and_run_still_completes(tmp_path: Path) -> None:
    # 40 % injected 503s, 5 attempts per call: retries are certain, a total failure is not.
    events = collect(make_service(tmp_path, fault_rate=0.4, seed=7), run_input("CASE_A"))
    check_ordering(events)
    assert events[-1]["type"] == "RUN_FINISHED"
    results = [json.loads(e["content"]) for e in events if e["type"] == "TOOL_CALL_RESULT"]
    assert any(r["attempts"] > 1 for r in results)
    failed = [op["value"] for e in events if e["type"] == "STATE_DELTA" for op in e["delta"]
              if op["path"] == "/timeline/-" and op["value"]["kind"] == "attempt_failed"]
    assert failed and all(f["error_kind"] == "transient" for f in failed)
    stats = next(op["value"] for e in events if e["type"] == "STATE_DELTA" for op in e["delta"]
                 if op["path"] == "/stats")
    assert stats["retries"] == len(failed)


def test_http_endpoint_streams_sse(tmp_path: Path) -> None:
    from starlette.testclient import TestClient

    app = build_app(make_service(tmp_path))
    body = run_input("CASE_A").model_dump(mode="json", by_alias=True, exclude_none=True)
    with TestClient(app) as client:
        assert client.get("/api/cases").json() == {"case_ids": ["CASE_A"]}
        assert "AG-UI" in client.get("/").text
        response = client.post("/agent", json=body)
    assert response.headers["content-type"].startswith("text/event-stream")
    frames = [json.loads(chunk[len("data: "):]) for chunk in response.text.split("\n\n") if chunk]
    check_ordering(frames)
    assert frames[-1]["type"] == "RUN_FINISHED"
