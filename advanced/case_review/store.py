"""Read-only view of ``outputs/`` and ``traces/`` plus an append-only flag log.

The review server never calls the Evidence Gateway and never writes ``outputs/``: it only shows
what the workflow already produced, and records a reviewer's flags in ``review/flags.jsonl``.
"""

from __future__ import annotations

import json
import re
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from student_agent.cases import CASE_ID_PATTERN

REASON_CODE_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{2,79}$")
UNLINKED = "không liên kết"

# When a human should look before money moves (discussion question 2).
LOW_CONFIDENCE = 0.8
LARGE_REFUND_BRL = 100.0


def check_case_id(case_id: Any) -> str:
    """Reject anything that is not a plain case id, before it touches the file system."""
    if not isinstance(case_id, str) or not CASE_ID_PATTERN.fullmatch(case_id):
        raise ValueError("invalid case_id: expected something like L3A_MOCK_001")
    return case_id


def check_reason_code(reason_code: Any) -> str:
    if not isinstance(reason_code, str) or not REASON_CODE_PATTERN.fullmatch(reason_code):
        raise ValueError("invalid reason_code: expected ^[A-Z][A-Z0-9_]{2,79}$")
    return reason_code


def _now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


class CaseStore:
    def __init__(self, root: Path, flags_path: Path | None = None) -> None:
        self.root = root.resolve()
        self.outputs_dir = self.root / "outputs"
        self.trace_path = self.root / "traces" / "trace.jsonl"
        self.flags_path = flags_path or self.root / "review" / "flags.jsonl"
        self._lock = threading.Lock()

    # --- reading -------------------------------------------------------------------------
    def _output_path(self, case_id: str) -> Path:
        path = (self.outputs_dir / f"{check_case_id(case_id)}.json").resolve()
        if path.parent != self.outputs_dir.resolve():  # defence in depth after the regex
            raise ValueError("invalid case_id")
        return path

    def case_ids(self) -> list[str]:
        if not self.outputs_dir.is_dir():
            return []
        return sorted(
            path.stem for path in self.outputs_dir.glob("*.json")
            if CASE_ID_PATTERN.fullmatch(path.stem)
        )

    def output(self, case_id: str) -> dict[str, Any]:
        path = self._output_path(case_id)
        if not path.is_file():
            raise ValueError(f"no output for {case_id}: run `day24 run` first")
        return json.loads(path.read_text(encoding="utf-8"))

    def trace(self, case_id: str) -> list[dict[str, Any]]:
        check_case_id(case_id)
        if not self.trace_path.is_file():
            return []
        events = []
        with self.trace_path.open(encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    event = json.loads(line)
                    if event.get("case_id") == case_id:
                        events.append(event)
        return events

    # --- review --------------------------------------------------------------------------
    def review(self, case_id: str) -> dict[str, Any]:
        output = self.output(case_id)
        events = self.trace(case_id)

        timeline = [
            {
                "seq": index,
                "occurred_at": event.get("occurred_at"),
                "actor": event.get("actor"),
                "event_type": event.get("event_type"),
                "target": event.get("target"),
                "decision_code": event.get("decision_code"),
                "tool_name": event.get("tool_name"),
                "evidence_refs": event.get("evidence_refs") or [],
            }
            for index, event in enumerate(events, start=1)
        ]

        consumed: dict[str, dict[str, list[str]]] = {}
        for event in events:
            if event.get("event_type") != "tool_result_consumed":
                continue
            for ref in event.get("evidence_refs") or []:
                entry = consumed.setdefault(ref, {"agents": [], "tools": []})
                if event.get("actor") not in entry["agents"]:
                    entry["agents"].append(event.get("actor"))
                if event.get("tool_name") and event["tool_name"] not in entry["tools"]:
                    entry["tools"].append(event["tool_name"])

        evidence = []
        for ref in output.get("evidence_refs") or []:
            link = consumed.get(ref)
            evidence.append({
                "evidence_ref": ref,
                "linked": link is not None,
                "consumed_by": link["agents"] if link else [UNLINKED],
                "tool_names": link["tools"] if link else [],
            })
        unlinked = [item["evidence_ref"] for item in evidence if not item["linked"]]

        assessment = output["assessment"]
        money = output["financial_resolution"]
        verdicts = [e.get("decision_code") for e in events
                    if e.get("event_type") == "verification_completed"]
        hints = []
        if assessment["confidence"] < LOW_CONFIDENCE:
            hints.append("LOW_CONFIDENCE")
        if money["recommended_refund_brl"] >= LARGE_REFUND_BRL:
            hints.append("LARGE_REFUND")
        if output.get("data_conflicts"):
            hints.append("DATA_CONFLICT")
        if unlinked:
            hints.append("UNLINKED_EVIDENCE")
        if assessment["primary_issue"] == "insufficient_evidence":
            hints.append("INSUFFICIENT_EVIDENCE")
        if any(code and code != "PASS" for code in verdicts):
            hints.append("VERIFIER_DOWNGRADED")
        if not events:
            hints.append("NO_TRACE")

        return {
            "case_id": case_id,
            "assessment": assessment,
            "recommended_refund_brl": money["recommended_refund_brl"],
            "currency": money.get("currency", "BRL"),
            "refund_lines": money["refund_lines"],
            "responsible_parties": output["root_cause_analysis"]["responsible_parties"],
            "ranked_causes": output["root_cause_analysis"]["ranked_causes"],
            "data_conflicts": output.get("data_conflicts") or [],
            "resolution_actions": output.get("resolution_actions") or [],
            "timeline": timeline,
            "evidence": evidence,
            "unlinked_refs": unlinked,
            "review_hints": hints,
            "flags": [f for f in self.flags() if f["case_id"] == case_id],
        }

    def summary(self, case_id: str) -> dict[str, Any]:
        output = self.output(case_id)
        return {
            "case_id": case_id,
            "primary_issue": output["assessment"]["primary_issue"],
            "case_status": output["assessment"]["case_status"],
            "confidence": output["assessment"]["confidence"],
            "recommended_refund_brl": output["financial_resolution"]["recommended_refund_brl"],
            "data_conflicts": len(output.get("data_conflicts") or []),
        }

    # --- flags ---------------------------------------------------------------------------
    def flags(self) -> list[dict[str, Any]]:
        if not self.flags_path.is_file():
            return []
        with self.flags_path.open(encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def flag(self, case_id: str, reason_code: str) -> tuple[dict[str, Any], bool]:
        """Idempotent: one line per ``(case_id, reason_code)``. Returns (record, created)."""
        check_case_id(case_id)
        check_reason_code(reason_code)
        self.output(case_id)  # only cases that really have an output can be flagged
        with self._lock:
            for record in self.flags():
                if record["case_id"] == case_id and record["reason_code"] == reason_code:
                    return record, False
            record = {"case_id": case_id, "reason_code": reason_code, "flagged_at": _now()}
            self.flags_path.parent.mkdir(parents=True, exist_ok=True)
            with self.flags_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            return record, True
