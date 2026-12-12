"""The ``case-review`` MCP server (MCP Apps extension ``io.modelcontextprotocol/ui``).

Tools:
- ``review_case(case_id)``  model + app, renders ``ui://case-review/review.html``
- ``flag_case(case_id, reason_code)``  app only (``_meta.ui.visibility = ["app"]``)
- ``list_cases()`` / ``list_flagged()``  for the model

Separate from the Evidence Gateway on purpose: it reads ``outputs/`` and ``traces/`` only, never
creates or touches an ``ev_...`` ref, and its only write is ``review/flags.jsonl``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from mcp.server.apps import Apps
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult, TextContent

from .store import CaseStore

REVIEW_URI = "ui://case-review/review.html"
HTML_PATH = Path(__file__).with_name("review.html")


def _text(value: str) -> list[TextContent]:
    return [TextContent(type="text", text=value)]


def review_text(review: dict[str, Any]) -> str:
    """Plain-text version of the review, for hosts that do not render MCP Apps."""
    a = review["assessment"]
    lines = [
        f"{review['case_id']}: {a['primary_issue']} / {a['case_status']} "
        f"(confidence {a['confidence']}), refund {review['recommended_refund_brl']} "
        f"{review['currency']}",
        "responsible: " + ", ".join(
            p["party_type"] + (f" {p['party_id']}" if p.get("party_id") else "")
            for p in review["responsible_parties"]
        ),
        f"timeline: {len(review['timeline'])} trace events; "
        f"evidence: {len(review['evidence'])} refs, {len(review['unlinked_refs'])} unlinked",
    ]
    if review["data_conflicts"]:
        lines.append("data conflicts: " + ", ".join(
            f"{c['field']} -> {c.get('selected_source')}" for c in review["data_conflicts"]))
    if review["review_hints"]:
        lines.append("review hints: " + ", ".join(review["review_hints"]))
    return "\n".join(lines)


def build_server(root: Path, *, flags_path: Path | None = None) -> MCPServer:
    store = CaseStore(root, flags_path)
    apps = Apps()

    @apps.tool(
        resource_uri=REVIEW_URI,
        name="review_case",
        title="Review case",
        description="Show the agent's verdict for one case: assessment, refund lines, "
        "responsible parties, data conflicts, the trace timeline and which agent consumed "
        "each cited evidence_ref. Read-only.",
    )
    def review_case(case_id: str) -> CallToolResult:
        try:
            review = store.review(case_id)
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        return CallToolResult(content=_text(review_text(review)), structured_content=review)

    @apps.tool(
        resource_uri=REVIEW_URI,
        visibility=["app"],
        name="flag_case",
        title="Flag case",
        description="Mark a case for human follow-up. Writes review/flags.jsonl only; "
        "idempotent per (case_id, reason_code).",
    )
    def flag_case(case_id: str, reason_code: str) -> CallToolResult:
        try:
            record, created = store.flag(case_id, reason_code)
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        verb = "flagged" if created else "already flagged"
        return CallToolResult(
            content=_text(f"{case_id} {verb} as {reason_code}"),
            structured_content={**record, "created": created},
        )

    apps.add_html_resource(
        REVIEW_URI,
        HTML_PATH.read_text(encoding="utf-8"),
        name="case-review",
        title="Case review",
        description="Human review screen for one investigated case.",
        prefers_border=True,
    )

    server = MCPServer(
        "case-review",
        instructions="Review the multi-agent investigation results before submission. "
        "Call list_cases to see cases, review_case to open one for the human reviewer.",
        extensions=[apps],
    )

    @server.tool(description="All investigated cases with verdict, confidence and refund.")
    def list_cases() -> dict[str, Any]:
        flagged = {f["case_id"] for f in store.flags()}
        cases = [{**store.summary(cid), "flagged": cid in flagged} for cid in store.case_ids()]
        return {"count": len(cases), "cases": cases}

    @server.tool(description="Cases a human reviewer has flagged, with reason codes.")
    def list_flagged() -> dict[str, Any]:
        flags = store.flags()
        return {"count": len(flags), "flags": flags}

    return server
