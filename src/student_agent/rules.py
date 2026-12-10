"""Business rules: turn evidence into a ``Finding``. Pure functions, no network, no I/O.

Every rule reads only evidence that the specialist agents received through MCP, plus the
claim text for choosing *where to look first*. The customer's words are never used as a fact.
Money is handled in integer cents so sums compare exactly.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from . import OUTPUT_SCHEMA_VERSION

CONFIDENT = 0.95
RESOLVED_CONFLICT = 0.9
INCONCLUSIVE = 0.3
ONE_CENT = 1


def cents(value: Any) -> int:
    return int(round(float(value) * 100))


def money(value: int) -> float:
    return round(value / 100, 2)


def parse_ts(value: Any) -> datetime | None:
    """Parse '2018-07-15 10:45:15' or '2018-07-21T10:32:58Z' into a naive datetime."""
    if not value or not isinstance(value, str):
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)


def data_of(evidence: dict[str, Any]) -> dict[str, Any]:
    return evidence["data"]


def is_found(evidence: dict[str, Any]) -> bool:
    return bool(data_of(evidence).get("found", True))


def ref_of(evidence: dict[str, Any]) -> str:
    return str(evidence["evidence_ref"])


@dataclass
class Finding:
    issue: str
    status: str  # action_required | no_action | needs_investigation
    confidence: float
    causes: list[str]
    parties: list[tuple[str, str | None]]
    actions: list[str]
    cite: list[str]
    lines: list[tuple[str, int, str | None]] = field(default_factory=list)  # reason, cents, entity
    order_ids: list[str] = field(default_factory=list)
    item_ids: list[str] = field(default_factory=list)
    seller_ids: list[str] = field(default_factory=list)
    payment_refs: list[str] = field(default_factory=list)
    shipment_ids: list[str] = field(default_factory=list)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    claim: tuple[str, str] | None = None  # (claim_id, verdict)
    policy_code: str | None = None


def intent_of(message: str) -> str:
    """Which evidence to look at first. Only a hint: the evidence decides the verdict."""
    text = message.lower()
    if "never received" in text:
        return "non_delivery"
    if "refund" in text and ("haven't received" in text or "where is the refund" in text):
        return "refund_status"
    if "unavailable" in text or "out of stock" in text:
        return "unavailable"
    if "cancel" in text:
        return "canceled"
    if "late" in text or "promised date" in text:
        return "late"
    if any(word in text for word in ("charge", "payment", "amount taken")):
        return "payment"
    return "unknown"


def _unique(values: list[str]) -> list[str]:
    return list(dict.fromkeys(values))


def _items_of(items_ev: dict[str, Any] | None) -> list[dict[str, Any]]:
    if items_ev is None or not is_found(items_ev):
        return []
    return list(data_of(items_ev).get("items") or [])


def _inconclusive(order_id: str, cause: str, cite: list[str], claim_id: str) -> Finding:
    return Finding(
        issue="insufficient_evidence", status="needs_investigation", confidence=INCONCLUSIVE,
        causes=[cause], parties=[("unknown", None)], actions=["ESCALATE_TO_MANUAL_REVIEW"],
        cite=cite, order_ids=[order_id], claim=(claim_id, "insufficient_evidence"),
    )


def order_not_found(order_ev: dict[str, Any], order_id: str, intent: str) -> Finding:
    """The source says the order does not exist: that absence is itself the evidence."""
    finding = _inconclusive(order_id, "ORDER_NOT_FOUND", [ref_of(order_ev)], intent)
    finding.order_ids = []  # we cannot affirm an order that the source does not have
    return finding


def order_state_unsupported(order_ev: dict[str, Any], order_id: str, intent: str) -> Finding:
    status = str(data_of(order_ev).get("order_status") or "UNKNOWN").upper()
    return _inconclusive(order_id, f"ORDER_STATUS_{status}"[:80], [ref_of(order_ev)], intent)


# --- canceled / unavailable orders that were paid ---------------------------------------


def paid_but_not_fulfilled(
    issue: str,
    order_ev: dict[str, Any],
    payments_ev: dict[str, Any],
    policy_ev: dict[str, Any],
    items_ev: dict[str, Any] | None,
) -> Finding:
    """canceled_order_paid / unavailable_order_paid: refund everything that was captured."""
    order_id = str(data_of(order_ev)["order_id"])
    cite = [ref_of(order_ev)] + ([ref_of(items_ev)] if items_ev else [])
    cite += [ref_of(payments_ev), ref_of(policy_ev)]
    payments = data_of(payments_ev).get("payments") or [] if is_found(payments_ev) else []
    captured = [p for p in payments if p.get("status") == "captured"]
    total = sum(cents(p["payment_value"]) for p in captured)
    if total <= 0:
        return _inconclusive(order_id, "NO_CAPTURED_PAYMENT", cite, issue)
    policy = data_of(policy_ev)
    entity = order_id if policy.get("refund_line_entity", "order_id") == "order_id" else None
    items = _items_of(items_ev)
    sellers = _unique([str(i["seller_id"]) for i in items if i.get("seller_id")])
    if issue == "unavailable_order_paid" and sellers:
        parties: list[tuple[str, str | None]] = [("seller", s) for s in sellers[:5]]
    else:
        parties = [("platform", None)]
    cause = "ORDER_CANCELED_AFTER_PAYMENT" if issue == "canceled_order_paid" else (
        "ITEM_UNAVAILABLE_AFTER_PAYMENT")
    return Finding(
        issue=issue, status="action_required", confidence=CONFIDENT, causes=[cause],
        parties=parties, actions=["ISSUE_FULL_REFUND"], cite=cite,
        lines=[("REFUND_FULL_CAPTURED_AMOUNT", total, entity)],
        order_ids=[order_id], item_ids=[str(i["item_id"]) for i in items],
        seller_ids=sellers, payment_refs=[str(p["payment_reference"]) for p in captured],
        claim=(issue, "supported"), policy_code="REFUND_FULL_CAPTURED",
    )


# --- refunds already in flight ----------------------------------------------------------


def refund_state(
    order_ev: dict[str, Any],
    refunds_ev: dict[str, Any],
    policy_ev: dict[str, Any],
    received_at: str | None,
) -> Finding:
    order_id = str(data_of(order_ev)["order_id"])
    cite = [ref_of(refunds_ev), ref_of(policy_ev)]
    refunds = list(data_of(refunds_ev).get("refunds") or [])
    failed = [r for r in refunds if r.get("status") == "failed"]
    pending = [r for r in refunds if r.get("status") in ("pending", "processing")]
    done = [r for r in refunds if r.get("status") in ("completed", "succeeded", "refunded")]
    refund_payments = _unique([str(r["payment_reference"]) for r in refunds
                               if r.get("payment_reference")])
    base = {"cite": cite, "order_ids": [order_id], "payment_refs": refund_payments}

    if failed:
        reason = str(failed[0].get("failure_reason") or "unknown").upper()
        return Finding(
            issue="refund_failed", status="action_required", confidence=CONFIDENT,
            causes=[f"REFUND_FAILED_{reason}"[:80]], parties=[("payment_provider", None)],
            actions=["REISSUE_REFUND"],
            lines=[("REISSUE_FAILED_REFUND", cents(r["amount"]), str(r["refund_id"]))
                   for r in failed],
            claim=("refund_failed", "supported"), policy_code="REISSUE_FAILED_REFUND", **base,
        )
    if pending:
        days = data_of(policy_ev).get("processing_days")
        requested = parse_ts(pending[0].get("requested_at"))
        deadline = (requested + timedelta(days=int(days))) if requested and days else (
            parse_ts(pending[0].get("expected_by")))
        now = parse_ts(received_at)
        within = deadline is None or now is None or now <= deadline
        return Finding(
            issue="refund_pending",
            status="no_action" if within else "needs_investigation",
            confidence=CONFIDENT if within else 0.6,
            causes=["REFUND_PENDING_WITHIN_SLA" if within else "REFUND_PENDING_PAST_SLA"],
            parties=[("platform", None)],
            actions=["INFORM_CUSTOMER_EXPECTED_DATE"] if within else ["ESCALATE_TO_MANUAL_REVIEW"],
            claim=("refund_pending", "supported"), policy_code="NO_NEW_REFUND_INFORM_CUSTOMER",
            **base,
        )
    if done:
        return Finding(
            issue="unsupported_claim", status="no_action", confidence=RESOLVED_CONFLICT,
            causes=["REFUND_ALREADY_COMPLETED"], parties=[("customer", None)],
            actions=["INFORM_CUSTOMER_REFUND_COMPLETED"],
            claim=("refund_status", "unsupported"), policy_code="REFUND_ALREADY_DONE", **base,
        )
    return _inconclusive(order_id, "REFUND_STATE_UNKNOWN", cite, "refund_status")


# --- payment disputes -------------------------------------------------------------------


def payment_dispute(
    order_ev: dict[str, Any],
    items_ev: dict[str, Any],
    payments_ev: dict[str, Any],
    policy_ev: dict[str, Any],
) -> Finding:
    """duplicate_charge / payment_mismatch / valid_split_payment / unsupported_claim."""
    order_id = str(data_of(order_ev)["order_id"])
    cite = [ref_of(payments_ev), ref_of(items_ev), ref_of(policy_ev)]
    items = _items_of(items_ev)
    payments = data_of(payments_ev).get("payments") or [] if is_found(payments_ev) else []
    captured = [p for p in payments if p.get("status") == "captured"]
    if not items or not captured:
        return _inconclusive(order_id, "PAYMENT_OR_ITEM_DATA_MISSING", cite, "payment")

    due = sum(cents(i["price"]) + cents(i["freight_value"]) for i in items)
    total = sum(cents(p["payment_value"]) for p in captured)
    seen: set[tuple[str, int]] = set()
    duplicates: list[dict[str, Any]] = []
    for payment in captured:
        key = (str(payment["authorization_id"]), cents(payment["payment_value"]))
        if key in seen:
            duplicates.append(payment)
        seen.add(key)

    common: dict[str, Any] = {
        "cite": cite, "order_ids": [order_id], "item_ids": [str(i["item_id"]) for i in items],
        "seller_ids": _unique([str(i["seller_id"]) for i in items if i.get("seller_id")]),
        "payment_refs": [str(p["payment_reference"]) for p in captured],
    }
    if duplicates:
        lines = [("REFUND_DUPLICATE_CAPTURE", cents(p["payment_value"]),
                  str(p["payment_reference"])) for p in duplicates]
        leftover = total - sum(amount for _, amount, _ in lines) - due
        if leftover > ONE_CENT:  # still charged too much once the duplicate is removed
            lines.append(("REFUND_OVERCHARGE", leftover, str(captured[-1]["payment_reference"])))
        return Finding(
            issue="duplicate_charge", status="action_required", confidence=CONFIDENT,
            causes=["DUPLICATE_CAPTURE_SAME_AUTHORIZATION"], parties=[("payment_provider", None)],
            actions=["REFUND_DUPLICATE_CAPTURE"], lines=lines,
            claim=("duplicate_charge", "supported"), policy_code="REFUND_DUPLICATE_CAPTURE",
            **common,
        )
    if total > due + ONE_CENT:
        return Finding(
            issue="payment_mismatch", status="action_required", confidence=CONFIDENT,
            causes=["CAPTURED_ABOVE_ITEMS_PLUS_FREIGHT"], parties=[("payment_provider", None)],
            actions=["REFUND_OVERCHARGE"],
            lines=[("REFUND_OVERCHARGE", total - due, str(captured[-1]["payment_reference"]))],
            claim=("payment_mismatch", "supported"), policy_code="REFUND_OVERCHARGE", **common,
        )
    if abs(total - due) <= ONE_CENT and len(captured) > 1:
        return Finding(
            issue="valid_split_payment", status="no_action", confidence=RESOLVED_CONFLICT,
            causes=["SPLIT_PAYMENT_SUMS_TO_TOTAL"], parties=[("customer", None)],
            actions=["EXPLAIN_SPLIT_PAYMENT_TO_CUSTOMER"],
            claim=("multiple_charges", "unsupported"), policy_code="SPLIT_PAYMENT_VALID", **common,
        )
    return Finding(
        issue="unsupported_claim", status="no_action", confidence=RESOLVED_CONFLICT,
        causes=["CAPTURE_MATCHES_ORDER_TOTAL"], parties=[("customer", None)],
        actions=["INFORM_CUSTOMER_CLAIM_NOT_SUPPORTED"],
        claim=("payment", "unsupported"), policy_code="PAYMENT_MATCHES_ORDER", **common,
    )


# --- delivery disputes ------------------------------------------------------------------

CONFLICT_FIELDS = (
    ("delivered_at", "order_delivered_customer_date", "delivered_at"),
    ("handed_to_carrier_at", "order_delivered_carrier_date", "handed_to_carrier_at"),
    ("estimated_delivery_date", "order_estimated_delivery_date", "estimated_delivery_date"),
)


def delivery_conflicts(order_ev: dict[str, Any], shipment_ev: dict[str, Any]) -> list[str]:
    """Names of the fields on which the order record and the carrier tracking disagree."""
    order, shipment = data_of(order_ev), data_of(shipment_ev)
    differing = []
    for name, order_key, shipment_key in CONFLICT_FIELDS:
        left, right = parse_ts(order.get(order_key)), parse_ts(shipment.get(shipment_key))
        if left is not None and right is not None and left != right:
            differing.append(name)
    return differing


def is_delivered_late(shipment_ev: dict[str, Any]) -> bool | None:
    """Calendar-day rule of the late_delivery policy; None when the dates are not there."""
    shipment = data_of(shipment_ev)
    delivered = parse_ts(shipment.get("delivered_at"))
    estimated = parse_ts(shipment.get("estimated_delivery_date"))
    if delivered is None or estimated is None:
        return None
    return delivered.date() > estimated.date()


def delivery_dispute(
    order_ev: dict[str, Any],
    shipment_ev: dict[str, Any],
    items_ev: dict[str, Any] | None,
    policy_ev: dict[str, Any],
    source_ev: dict[str, Any] | None,
    intent: str,
) -> Finding:
    """late_delivery_seller / late_delivery_logistics / unsupported_claim (on-time delivery)."""
    order_id = str(data_of(order_ev)["order_id"])
    claim_id = "non_delivery" if intent == "non_delivery" else "late_delivery"
    cite = [ref_of(order_ev), ref_of(shipment_ev)]
    if items_ev is not None:
        cite.insert(1, ref_of(items_ev))
    cite.append(ref_of(policy_ev))
    shipment = data_of(shipment_ev)
    if not is_found(shipment_ev) or shipment.get("status") != "delivered":
        return _inconclusive(order_id, "SHIPMENT_NOT_CONFIRMED_DELIVERED", cite, claim_id)

    conflicts: list[dict[str, Any]] = []
    differing = delivery_conflicts(order_ev, shipment_ev)
    if differing and source_ev is not None:
        cite.append(ref_of(source_ev))
        authority = str(data_of(source_ev).get("delivery_date", "")).lower()
        selected = "shipment" if "shipment" in authority or "carrier" in authority else None
        conflicts = [
            {"field": name, "sources": ["order", "shipment"], "selected_source": selected,
             "resolution_code": "CARRIER_TRACKING_AUTHORITATIVE" if selected
             else "AUTHORITY_UNKNOWN"}
            for name in differing
        ][:5]
    confidence = RESOLVED_CONFLICT if conflicts else CONFIDENT
    entities: dict[str, Any] = {
        "cite": cite, "order_ids": [order_id], "conflicts": conflicts,
        "shipment_ids": [str(shipment["shipment_id"])] if shipment.get("shipment_id") else [],
    }

    late = is_delivered_late(shipment_ev)
    if late is None:
        return _inconclusive(order_id, "DELIVERY_DATES_MISSING", cite, claim_id)
    if not late:
        return Finding(
            issue="unsupported_claim", status="no_action", confidence=confidence,
            causes=["DELIVERED_ON_TIME_PER_CARRIER"], parties=[("customer", None)],
            actions=["INFORM_CUSTOMER_CLAIM_NOT_SUPPORTED"], claim=(claim_id, "unsupported"),
            policy_code="DELIVERED_NOT_LATE", **entities,
        )

    items = _items_of(items_ev)
    if not items:
        return _inconclusive(order_id, "ITEM_DATA_MISSING", cite, claim_id)
    limits = [parse_ts(i["shipping_limit_date"]) for i in items if i.get("shipping_limit_date")]
    handed = parse_ts(shipment.get("handed_to_carrier_at"))
    if not limits or handed is None:
        return _inconclusive(order_id, "HANDOFF_DATA_MISSING", cite, claim_id)
    freight = sum(cents(i["freight_value"]) for i in items)
    sellers = _unique([str(i["seller_id"]) for i in items if i.get("seller_id")])
    entities["item_ids"] = [str(i["item_id"]) for i in items]
    entities["seller_ids"] = sellers
    seller_fault = handed > max(limits)
    if seller_fault:
        issue, cause = "late_delivery_seller", "SELLER_HANDED_TO_CARRIER_LATE"
        parties: list[tuple[str, str | None]] = [("seller", s) for s in sellers[:5]]
        actions = ["REFUND_SHIPPING_FEE", "NOTIFY_SELLER_LATE_HANDOFF"]
    else:
        issue, cause = "late_delivery_logistics", "CARRIER_DELIVERED_AFTER_ESTIMATE"
        carrier = shipment.get("carrier_id")
        parties = [("logistics_provider", str(carrier) if carrier else None)]
        actions = ["REFUND_SHIPPING_FEE", "ESCALATE_TO_CARRIER"]
    return Finding(
        issue=issue, status="action_required", confidence=confidence, causes=[cause],
        parties=parties, actions=actions,
        lines=[("REFUND_FREIGHT_LATE_DELIVERY", freight, order_id)],
        claim=(claim_id, "supported"), policy_code="REFUND_FREIGHT", **entities,
    )


# --- output ------------------------------------------------------------------------------


def to_output(case_id: str, finding: Finding) -> dict[str, Any]:
    total = sum(amount for _, amount, _ in finding.lines)
    output: dict[str, Any] = {
        "schema_version": OUTPUT_SCHEMA_VERSION,
        "case_id": case_id,
        "assessment": {
            "primary_issue": finding.issue,
            "case_status": finding.status,
            "confidence": round(finding.confidence, 2),
        },
        "affected_entities": {
            "order_ids": _unique(finding.order_ids),
            "item_ids": _unique(finding.item_ids),
            "seller_ids": _unique(finding.seller_ids),
            "payment_references": _unique(finding.payment_refs),
            "shipment_ids": _unique(finding.shipment_ids),
        },
        "root_cause_analysis": {
            "ranked_causes": [{"cause_code": code, "rank": rank}
                              for rank, code in enumerate(finding.causes[:5], start=1)],
            "responsible_parties": [{"party_type": kind, "party_id": party}
                                    for kind, party in finding.parties[:5]],
        },
        "evidence_refs": _unique(finding.cite)[:30],
        "data_conflicts": finding.conflicts[:5],
        "financial_resolution": {
            "currency": "BRL",
            "recommended_refund_brl": money(total),
            "refund_lines": [{"reason_code": reason, "amount_brl": money(amount),
                              "entity_id": entity} for reason, amount, entity in finding.lines],
        },
        "resolution_actions": _unique(finding.actions)[:8],
    }
    if finding.claim is not None:
        claim_id, verdict = finding.claim
        output["claim_assessments"] = [{
            "claim_id": claim_id, "verdict": verdict,
            "confidence": round(finding.confidence, 2),
            "evidence_refs": _unique(finding.cite)[:30],
        }]
    return output
