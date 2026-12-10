"""L3A workflow: a coordinator that delegates to specialist agents, then a verifier.

    coordinator ──task_assigned──▶ order / payment / shipment / refund / policy agents
                ◀──────handoff──── (each agent returns its evidence refs)
                ──task_assigned──▶ verifier ──verification_completed──▶ output

The coordinator holds no tool access. A specialist may call only its own MCP tools
(agents.TOOL_SCOPES). The verdict comes from evidence (rules.py); the claim text only decides
which evidence to look at first. If a source stays unreachable the gateway raises
GatewayError and the CLI records the ``insufficient_evidence`` fallback for that case.
"""

from __future__ import annotations

from typing import Any

from . import rules
from .agents import TOOL_SCOPES, Agent, Ledger
from .fallback import insufficient_evidence_output
from .resilience import ResilientGateway
from .trace import TraceWriter

MAX_INCONCLUSIVE_CONFIDENCE = 0.5
MONEY_TOLERANCE = 0.005


class Case:
    """Per-case coordinator state: the agent team, the evidence ledger and the trace helpers."""

    def __init__(self, case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter):
        self.case = case
        self.case_id: str = case["case_id"]
        self.trace = trace
        self.ledger = Ledger()
        self.team = {
            name: Agent(name, self.case_id, gateway, trace, self.ledger) for name in TOOL_SCOPES
        }

    def assign(self, agent: str, decision_code: str, refs: list[str] | None = None) -> Agent | None:
        self.trace.emit(
            case_id=self.case_id, event_type="task_assigned", actor="coordinator",
            target=agent, decision_code=decision_code, evidence_refs=refs or None,
        )
        return self.team.get(agent)

    async def order_and_items(self, order_id: str) -> dict[str, Any]:
        agent = self.assign("order-agent", "LOOKUP_ITEMS")
        assert agent is not None
        items = await agent.fetch("get_order_items", order_id=order_id)
        agent.handoff("ITEMS_FOUND" if rules.is_found(items) else "ITEMS_NOT_FOUND",
                      [rules.ref_of(items)])
        return items

    async def payments(self, order_id: str) -> dict[str, Any]:
        agent = self.assign("payment-agent", "CHECK_PAYMENTS")
        assert agent is not None
        payments = await agent.fetch("get_payments", order_id=order_id)
        count = len(rules.data_of(payments).get("payments") or [])
        agent.handoff(f"PAYMENTS_{count}", [rules.ref_of(payments)])
        return payments

    async def policy(self, topic: str, decision_code: str) -> dict[str, Any]:
        agent = self.assign("policy-agent", f"LOOKUP_POLICY_{topic.upper()}")
        assert agent is not None
        policy = await agent.fetch("get_policy", topic=topic)
        agent.policy_decided(decision_code, rules.ref_of(policy))
        agent.handoff(f"POLICY_{topic.upper()}", [rules.ref_of(policy)])
        return policy

    async def shipment(self, order_id: str) -> dict[str, Any]:
        agent = self.assign("shipment-agent", "CHECK_SHIPMENT")
        assert agent is not None
        shipment = await agent.fetch("get_shipment", order_id=order_id)
        agent.handoff("SHIPMENT_FOUND" if rules.is_found(shipment) else "SHIPMENT_NOT_FOUND",
                      [rules.ref_of(shipment)])
        return shipment

    async def refunds(self, order_id: str) -> dict[str, Any]:
        agent = self.assign("refund-agent", "CHECK_REFUNDS")
        assert agent is not None
        refunds = await agent.fetch("get_refunds", order_id=order_id)
        count = len(rules.data_of(refunds).get("refunds") or [])
        agent.handoff(f"REFUNDS_{count}", [rules.ref_of(refunds)])
        return refunds


async def _paid_but_not_fulfilled(
    case: Case, order_ev: dict[str, Any], order_id: str, issue: str
) -> rules.Finding:
    """Canceled or unavailable order: a refund already in flight changes the verdict."""
    refunds = await case.refunds(order_id)
    if rules.data_of(refunds).get("refunds"):
        policy = await case.policy("refund_sla", "APPLY_REFUND_SLA")
        return rules.refund_state(order_ev, refunds, policy, case.case.get("received_at"))
    items = await case.order_and_items(order_id) if issue == "unavailable_order_paid" else None
    payments = await case.payments(order_id)
    policy = await case.policy("refund", "APPLY_REFUND_POLICY")
    return rules.paid_but_not_fulfilled(issue, order_ev, payments, policy, items)


async def _payment_path(case: Case, order_ev: dict[str, Any], order_id: str) -> rules.Finding:
    items = await case.order_and_items(order_id)
    payments = await case.payments(order_id)
    policy = await case.policy("payments", "APPLY_PAYMENT_POLICY")
    return rules.payment_dispute(order_ev, items, payments, policy)


async def _delivery_path(
    case: Case, order_ev: dict[str, Any], order_id: str, intent: str
) -> rules.Finding:
    shipment = await case.shipment(order_id)
    policy = await case.policy("late_delivery", "APPLY_LATE_DELIVERY_POLICY")
    items = None
    if rules.is_found(shipment) and rules.is_delivered_late(shipment):
        items = await case.order_and_items(order_id)  # only needed to find who handed over late
    source = None
    if rules.is_found(shipment) and rules.delivery_conflicts(order_ev, shipment):
        source = await case.policy("data_sources", "RESOLVE_SOURCE_CONFLICT")
    return rules.delivery_dispute(order_ev, shipment, items, policy, source, intent)


async def _investigate(case: Case) -> rules.Finding:
    message = str(case.case.get("customer_message", ""))
    intent = rules.intent_of(message)
    order_ids = case.case.get("referenced_order_ids") or []
    if not order_ids:
        return rules.Finding(
            issue="insufficient_evidence", status="needs_investigation",
            confidence=rules.INCONCLUSIVE, causes=["NO_ORDER_REFERENCED"],
            parties=[("unknown", None)], actions=["ESCALATE_TO_MANUAL_REVIEW"], cite=[],
        )
    order_id = str(order_ids[0])

    order_agent = case.assign("order-agent", "LOOKUP_ORDER")
    assert order_agent is not None
    order_ev = await order_agent.fetch("get_order", order_id=order_id)
    if not rules.is_found(order_ev):
        order_agent.handoff("ORDER_NOT_FOUND", [rules.ref_of(order_ev)])
        return rules.order_not_found(order_ev, order_id, intent)
    status = str(rules.data_of(order_ev).get("order_status") or "").lower()
    order_agent.handoff(f"ORDER_{status.upper() or 'UNKNOWN'}", [rules.ref_of(order_ev)])

    if status == "canceled":
        return await _paid_but_not_fulfilled(case, order_ev, order_id, "canceled_order_paid")
    if status == "unavailable":
        return await _paid_but_not_fulfilled(case, order_ev, order_id, "unavailable_order_paid")
    if status != "delivered":
        return rules.order_state_unsupported(order_ev, order_id, intent)

    if intent in ("late", "non_delivery"):
        return await _delivery_path(case, order_ev, order_id, intent)
    if intent == "payment":
        return await _payment_path(case, order_ev, order_id)
    # The wording did not say where to look: check the money first, then the delivery.
    finding = await _payment_path(case, order_ev, order_id)
    if finding.issue == "unsupported_claim":
        finding = await _delivery_path(case, order_ev, order_id, intent)
    return finding


def verify_output(case: Case, output: dict[str, Any]) -> list[str]:
    """Invariants the final answer must satisfy. Returns the codes of the broken ones."""
    problems: list[str] = []
    assessment = output["assessment"]
    money = output["financial_resolution"]
    lines_total = round(sum(line["amount_brl"] for line in money["refund_lines"]), 2)
    if abs(lines_total - money["recommended_refund_brl"]) > MONEY_TOLERANCE:
        problems.append("REFUND_LINES_DO_NOT_SUM")
    if not 0 <= assessment["confidence"] <= 1:
        problems.append("CONFIDENCE_OUT_OF_RANGE")
    if assessment["case_status"] == "no_action" and money["recommended_refund_brl"] > 0:
        problems.append("NO_ACTION_WITH_REFUND")
    if assessment["case_status"] == "action_required" and not output["resolution_actions"]:
        problems.append("ACTION_REQUIRED_WITHOUT_ACTION")
    if assessment["primary_issue"] == "insufficient_evidence" and (
        assessment["confidence"] > MAX_INCONCLUSIVE_CONFIDENCE
        or money["recommended_refund_brl"] > 0
    ):
        problems.append("INCONCLUSIVE_BUT_CONFIDENT_OR_PAID")
    if any(ref not in case.ledger.refs for ref in output["evidence_refs"]):
        problems.append("EVIDENCE_REF_NOT_FROM_THIS_CASE")
    if assessment["primary_issue"] != "insufficient_evidence" and not output["evidence_refs"]:
        problems.append("CONCLUSION_WITHOUT_EVIDENCE")

    known = case.ledger.known_values | set(case.case.get("referenced_order_ids") or [])
    entities = output["affected_entities"]
    named = [value for group in entities.values() for value in group]
    named += [line["entity_id"] for line in money["refund_lines"] if line["entity_id"]]
    if any(value not in known for value in named):
        problems.append("ENTITY_NOT_IN_EVIDENCE")
    for party in output["root_cause_analysis"]["responsible_parties"]:
        if party["party_type"] == "seller" and party["party_id"] not in entities["seller_ids"]:
            problems.append("SELLER_PARTY_NOT_IN_ENTITIES")
        if party["party_type"] != "seller" and party["party_type"] != "logistics_provider" and (
            party["party_id"] is not None
        ):
            problems.append("PARTY_ID_WITHOUT_SOURCE")
    for conflict in output["data_conflicts"]:
        if conflict["selected_source"] not in (None, *conflict["sources"]):
            problems.append("CONFLICT_SOURCE_NOT_LISTED")
    return list(dict.fromkeys(problems))


async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    state = Case(case, gateway, trace)
    finding = await _investigate(state)
    output = rules.to_output(state.case_id, finding)

    cited = output["evidence_refs"][:20]
    state.assign("verifier", "VERIFY_DRAFT", cited)
    problems = verify_output(state, output)
    if problems:
        # Downgrade instead of patching: keep only refs that really belong to this case.
        valid = [ref for ref in output["evidence_refs"] if ref in state.ledger.refs]
        output = insufficient_evidence_output(
            state.case_id, reason=problems[0], evidence_refs=valid
        )
    trace.emit(
        case_id=state.case_id, event_type="verification_completed", actor="verifier",
        decision_code="PASS" if not problems else f"DOWNGRADED_{problems[0]}"[:80],
        evidence_refs=output["evidence_refs"][:20] or None,
        attributes={"problems": len(problems), "primary_issue": output["assessment"][
            "primary_issue"]},
    )
    return output
