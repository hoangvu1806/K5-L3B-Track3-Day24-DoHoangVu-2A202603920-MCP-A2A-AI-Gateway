"""case-review MCP Apps server, exercised through an in-process MCP client."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from mcp import Client

from advanced.case_review.server import REVIEW_URI, build_server
from advanced.case_review.store import UNLINKED

CASE = "L3A_TEST_001"
LINKED, ORPHAN = "ev_TEST_linked_0001", "ev_TEST_orphan_0002"


def _output(case_id: str, refs: list[str]) -> dict[str, Any]:
    return {
        "schema_version": "day24-l3a-output-v2",
        "case_id": case_id,
        "assessment": {"primary_issue": "duplicate_charge", "case_status": "action_required",
                       "confidence": 0.95},
        "affected_entities": {"order_ids": ["o1"], "item_ids": [], "seller_ids": [],
                              "payment_references": ["pay2"], "shipment_ids": []},
        "root_cause_analysis": {
            "ranked_causes": [{"cause_code": "DUPLICATE_CAPTURE", "rank": 1}],
            "responsible_parties": [{"party_type": "payment_provider", "party_id": None}],
        },
        "evidence_refs": refs,
        "data_conflicts": [],
        "financial_resolution": {
            "currency": "BRL", "recommended_refund_brl": 12.5,
            "refund_lines": [{"reason_code": "REFUND_DUPLICATE_CAPTURE", "amount_brl": 12.5,
                              "entity_id": "pay2"}],
        },
        "resolution_actions": ["REFUND_DUPLICATE_CAPTURE"],
    }


def _event(case_id: str, event_type: str, actor: str, **extra: Any) -> dict[str, Any]:
    return {"schema_version": "day24-trace-event-v1", "event_id": "evt_x", "case_id": case_id,
            "event_type": event_type, "occurred_at": "2026-12-10T10:00:00Z", "actor": actor,
            **extra}


@pytest.fixture()
def root(tmp_path: Path) -> Path:
    (tmp_path / "outputs").mkdir()
    (tmp_path / "traces").mkdir()
    (tmp_path / "outputs" / f"{CASE}.json").write_text(
        json.dumps(_output(CASE, [LINKED, ORPHAN])), encoding="utf-8")
    (tmp_path / "outputs" / "L3A_TEST_002.json").write_text(
        json.dumps(_output("L3A_TEST_002", [])), encoding="utf-8")
    events = [
        _event(CASE, "case_received", "coordinator"),
        _event(CASE, "task_assigned", "coordinator", target="payment-agent",
               decision_code="CHECK_PAYMENTS"),
        _event(CASE, "tool_result_consumed", "payment-agent", tool_name="get_payments",
               evidence_refs=[LINKED]),
        _event(CASE, "handoff", "payment-agent", target="coordinator", decision_code="PAYMENTS_2",
               evidence_refs=[LINKED]),
        # ORPHAN is cited by the output and mentioned by the verifier, but never consumed.
        _event(CASE, "verification_completed", "verifier", decision_code="PASS",
               evidence_refs=[LINKED, ORPHAN]),
        _event("L3A_TEST_002", "case_received", "coordinator"),
    ]
    (tmp_path / "traces" / "trace.jsonl").write_text(
        "".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    return tmp_path


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def test_tools_carry_ui_meta(root: Path) -> None:
    async def go() -> dict[str, Any]:
        async with Client(build_server(root)) as client:
            return {tool.name: tool.meta for tool in (await client.list_tools()).tools}

    meta = run(go())
    assert meta["review_case"]["ui"]["resourceUri"] == REVIEW_URI
    assert meta["flag_case"]["ui"]["resourceUri"] == REVIEW_URI
    assert meta["flag_case"]["ui"]["visibility"] == ["app"]
    assert {"list_cases", "list_flagged"} <= set(meta)


def test_resource_is_self_contained_mcp_app_html(root: Path) -> None:
    async def go() -> Any:
        async with Client(build_server(root)) as client:
            return (await client.read_resource(REVIEW_URI)).contents[0]

    content = run(go())
    assert content.mime_type == "text/html;profile=mcp-app"
    html = content.text
    assert html.lstrip().lower().startswith("<!doctype html>")
    assert "ui/initialize" in html and "ui/notifications/size-changed" in html
    assert "event.source !== window.parent" in html
    assert "innerHTML" not in html
    assert "<script src" not in html.lower() and "https://" not in html


def test_review_case_detects_unlinked_evidence(root: Path) -> None:
    async def go() -> Any:
        async with Client(build_server(root)) as client:
            return await client.call_tool("review_case", {"case_id": CASE})

    result = run(go())
    assert not result.is_error
    data = result.structured_content
    assert data["assessment"]["primary_issue"] == "duplicate_charge"
    assert data["refund_lines"][0]["amount_brl"] == 12.5
    assert [e["event_type"] for e in data["timeline"]][:2] == ["case_received", "task_assigned"]
    assert {"actor", "event_type", "decision_code", "occurred_at"} <= set(data["timeline"][1])
    by_ref = {e["evidence_ref"]: e for e in data["evidence"]}
    assert by_ref[LINKED]["consumed_by"] == ["payment-agent"]
    assert by_ref[ORPHAN]["consumed_by"] == [UNLINKED] and not by_ref[ORPHAN]["linked"]
    assert data["unlinked_refs"] == [ORPHAN]
    assert "UNLINKED_EVIDENCE" in data["review_hints"]
    # Hosts without MCP Apps still get meaningful text.
    assert "1 unlinked" in result.content[0].text


@pytest.mark.parametrize("bad", ["../secrets", "..\\secrets", "l3a_test_001", "A", "",
                                 "L3A_TEST_001/../../x", "C:/Windows"])
def test_bad_case_id_is_rejected(root: Path, bad: str) -> None:
    async def go() -> Any:
        async with Client(build_server(root)) as client:
            return await client.call_tool("review_case", {"case_id": bad})

    result = run(go())
    assert result.is_error
    assert "invalid case_id" in result.content[0].text


def test_flag_case_is_idempotent_and_never_touches_outputs(root: Path) -> None:
    before = {p.name: p.read_bytes() for p in (root / "outputs").iterdir()}

    async def go() -> list[Any]:
        async with Client(build_server(root)) as client:
            args = {"case_id": CASE, "reason_code": "WRONG_REFUND_AMOUNT"}
            first = await client.call_tool("flag_case", args)
            second = await client.call_tool("flag_case", args)
            other = await client.call_tool(
                "flag_case", {"case_id": CASE, "reason_code": "NEEDS_HUMAN_REVIEW"})
            bad = await client.call_tool("flag_case", {"case_id": CASE, "reason_code": "oops"})
            flagged = await client.call_tool("list_flagged", {})
            cases = await client.call_tool("list_cases", {})
            return [first, second, other, bad, flagged, cases]

    first, second, other, bad, flagged, cases = run(go())
    assert first.structured_content["created"] is True
    assert second.structured_content["created"] is False
    assert other.structured_content["created"] is True
    assert bad.is_error
    lines = (root / "review" / "flags.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert flagged.structured_content["count"] == 2
    listed = {c["case_id"]: c["flagged"] for c in cases.structured_content["cases"]}
    assert listed == {CASE: True, "L3A_TEST_002": False}
    assert {p.name: p.read_bytes() for p in (root / "outputs").iterdir()} == before
