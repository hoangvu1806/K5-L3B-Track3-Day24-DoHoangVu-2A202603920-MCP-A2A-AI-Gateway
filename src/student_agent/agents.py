"""Specialist agents: each one may call only the MCP tools of its own domain.

An agent never talks to the server directly. It goes through the shared ResilientGateway,
and every evidence it uses is written to the trace (``tool_result_consumed``) and recorded in
the per-case ledger, which the verifier later uses to prove that a cited ref is real.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .resilience import ResilientGateway
from .trace import TraceWriter

TOOL_SCOPES: dict[str, frozenset[str]] = {
    "order-agent": frozenset({"get_order", "get_order_items"}),
    "payment-agent": frozenset({"get_payments"}),
    "shipment-agent": frozenset({"get_shipment"}),
    "refund-agent": frozenset({"get_refunds"}),
    "policy-agent": frozenset({"get_policy"}),
}


class ScopeError(RuntimeError):
    """An agent tried a tool outside its domain: a bug in the workflow, never retried."""


def _collect_strings(value: Any, sink: set[str]) -> None:
    if isinstance(value, str):
        sink.add(value)
    elif isinstance(value, dict):
        for inner in value.values():
            _collect_strings(inner, sink)
    elif isinstance(value, list):
        for inner in value:
            _collect_strings(inner, sink)


@dataclass
class Ledger:
    """Everything the gateway returned for ONE case; evidence is never shared across cases."""

    refs: dict[str, str] = field(default_factory=dict)  # evidence_ref -> domain
    known_values: set[str] = field(default_factory=set)  # every string seen inside evidence data

    def add(self, evidence: dict[str, Any]) -> None:
        self.refs[evidence["evidence_ref"]] = evidence["domain"]
        _collect_strings(evidence.get("data"), self.known_values)


class Agent:
    def __init__(
        self, name: str, case_id: str, gateway: ResilientGateway, trace: TraceWriter,
        ledger: Ledger,
    ) -> None:
        self.name = name
        self.case_id = case_id
        self._gateway = gateway
        self._trace = trace
        self._ledger = ledger

    async def fetch(self, tool: str, **arguments: str) -> dict[str, Any]:
        if tool not in TOOL_SCOPES[self.name]:
            raise ScopeError(f"{self.name} is not allowed to call {tool}")
        evidence = await self._gateway.call(tool, case_id=self.case_id, **arguments)
        self._ledger.add(evidence)
        data = evidence.get("data")
        found = data.get("found", True) if isinstance(data, dict) else True
        self._trace.emit(
            case_id=self.case_id, event_type="tool_result_consumed", actor=self.name,
            tool_name=tool, evidence_refs=[evidence["evidence_ref"]],
            attributes={"found": bool(found)},
        )
        return evidence

    def handoff(self, decision_code: str, refs: list[str] | None = None) -> None:
        self._trace.emit(
            case_id=self.case_id, event_type="handoff", actor=self.name,
            target="coordinator", decision_code=decision_code, evidence_refs=refs or None,
        )

    def policy_decided(self, decision_code: str, ref: str) -> None:
        self._trace.emit(
            case_id=self.case_id, event_type="policy_decided", actor=self.name,
            decision_code=decision_code, evidence_refs=[ref],
        )
