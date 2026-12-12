"""Follow-up answers built only from the output the investigation already produced.

Rule-based on purpose: no LLM is called, so no prompt, key or extra customer data can leak, and
every number in an answer is copied from ``outputs/<case>.json``-shaped data.
"""

from __future__ import annotations

import re
from typing import Any

_TOPICS: list[tuple[str, re.Pattern[str]]] = [
    ("refund", re.compile(r"hoàn|refund|bao nhiêu|tiền|money|amount|brl", re.I)),
    ("party", re.compile(r"trách nhiệm|\bai\b|responsible|\bwho\b|lỗi của|blame", re.I)),
    ("evidence", re.compile(r"bằng chứng|evidence|\bref", re.I)),
    ("conflict", re.compile(r"xung đột|conflict|lệch", re.I)),
    ("action", re.compile(r"hành động|làm gì|action|next step", re.I)),
    ("issue", re.compile(r"vấn đề|kết luận|vì sao|tại sao|nguyên nhân|issue|why|cause|tin cậy|"
                         r"confidence", re.I)),
]


def summary(output: dict[str, Any]) -> str:
    a = output["assessment"]
    money = output["financial_resolution"]
    return (
        f"{output['case_id']}: {a['primary_issue']} ({a['case_status']}, confidence "
        f"{a['confidence']}). Đề xuất hoàn {money['recommended_refund_brl']} "
        f"{money.get('currency', 'BRL')}, dựa trên {len(output['evidence_refs'])} evidence ref."
    )


def _party(p: dict[str, Any]) -> str:
    return p["party_type"] + (f" ({p['party_id']})" if p.get("party_id") else "")


def answer(question: str, output: dict[str, Any] | None) -> str:
    if output is None:
        return ("Thread này chưa có kết quả điều tra. Hãy gửi một mã case, ví dụ L3A_MOCK_001, "
                "rồi hỏi tiếp.")
    topics = [name for name, pattern in _TOPICS if pattern.search(question)]
    if not topics:
        return summary(output) + (" Bạn có thể hỏi: hoàn bao nhiêu, ai chịu trách nhiệm, "
                                  "bằng chứng nào, có xung đột dữ liệu không.")
    a = output["assessment"]
    money = output["financial_resolution"]
    rca = output["root_cause_analysis"]
    parts: list[str] = []
    for topic in topics:
        if topic == "refund":
            lines = "; ".join(f"{line['reason_code']} {line['amount_brl']} BRL"
                              for line in money["refund_lines"]) or "không có dòng hoàn tiền"
            parts.append(f"Đề xuất hoàn {money['recommended_refund_brl']} "
                         f"{money.get('currency', 'BRL')} ({lines}).")
        elif topic == "party":
            parts.append("Bên chịu trách nhiệm: "
                         + ", ".join(_party(p) for p in rca["responsible_parties"]) + ".")
        elif topic == "evidence":
            refs = output["evidence_refs"]
            parts.append(f"{len(refs)} evidence ref: " + (", ".join(refs) if refs else "không có")
                         + ".")
        elif topic == "conflict":
            conflicts = output.get("data_conflicts") or []
            described = "; ".join(
                f"{c['field']} giữa {'/'.join(c['sources'])}, chọn {c.get('selected_source')} "
                f"({c['resolution_code']})" for c in conflicts)
            parts.append(f"Xung đột: {described}." if conflicts else "Không có xung đột dữ liệu.")
        elif topic == "action":
            parts.append("Hành động: " + (", ".join(output.get("resolution_actions") or [])
                                          or "không có") + ".")
        elif topic == "issue":
            causes = ", ".join(c["cause_code"] for c in rca["ranked_causes"])
            parts.append(f"Kết luận {a['primary_issue']} với confidence {a['confidence']}; "
                         f"nguyên nhân: {causes or 'không rõ'}.")
    return " ".join(parts)
