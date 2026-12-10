# Architecture Record · Day 24 · Track 3

Tài liệu mô tả đúng những gì đang chạy trong `src/student_agent/` (`workflow.py`, `agents.py`,
`rules.py`) ở lần chạy `final`. Không ghi prompt hay chain-of-thought: hệ thống này chạy bằng luật
xác định, không dùng LLM (`LLM_PROVIDER` để trống).

## 1. System overview

```text
inputs/<case_id>.json
        │
        ▼
   Coordinator ── intent_of(lời khách): chỉ chọn nhóm bằng chứng cần xem trước, không phải sự thật
        │ task_assigned
        ├────────▶ order-agent    get_order, get_order_items ─┐
        ├────────▶ payment-agent  get_payments                │  mỗi lời gọi đi qua
        ├────────▶ shipment-agent get_shipment                ├─ ResilientGateway ──▶ MCP Evidence Gateway
        ├────────▶ refund-agent   get_refunds                 │  (idempotency, retry, timeout)
        ├────────▶ policy-agent   get_policy                  │
        │          handoff (decision code + evidence_ref)  ◀──┘
        ▼
   rules.py  evidence ──▶ Finding ──▶ output nháp (đúng schema)
        │ task_assigned (VERIFY_DRAFT)
        ▼
    Verifier ── PASS ─────────▶ outputs/<case_id>.json
        └── vi phạm ─▶ hạ cấp thành insufficient_evidence (fallback.py)
                         traces/trace.jsonl ghi mọi bước
```

Luồng một case: coordinator đọc lời khách để chọn hướng điều tra, rồi luôn bắt đầu bằng
order-agent (`get_order`).

- Đơn không tồn tại: kết luận `insufficient_evidence`, trích đúng ref của lần tra cứu cho thấy đơn không có.
- Đơn `canceled` hoặc `unavailable`: refund-agent xem hoàn tiền trước. Đã có hoàn tiền (đang chờ hoặc lỗi) thì policy `refund_sla`; chưa có thì payment-agent và policy `refund`.
- Đơn `delivered`: nếu lời khách nói về giao hàng thì shipment-agent và policy `late_delivery`; nếu nói về tiền thì payment-agent, item và policy `payments`. Lời khách không rõ thì xem tiền trước, nếu không có bất thường mới xem giao hàng.
- Trạng thái đơn khác (đang giao, đang xử lý...): chưa đủ cơ sở để kết luận nên ra `insufficient_evidence`.

Lỗi hạ tầng không được chuyển thành dữ liệu phỏng đoán: nếu một nguồn hết lần retry, `GatewayError`
nổi lên tới CLI và case ra fallback `insufficient_evidence` (xem mục 5).

## 2. Agent ownership

Quyền gọi tool được thực thi bằng code (`agents.TOOL_SCOPES`): agent gọi tool ngoài phạm vi sẽ nhận
`ScopeError`, và đó được coi là lỗi lập trình, không retry.

| Actor | Input | Trách nhiệm | Tool được gọi | Output/handoff |
| --- | --- | --- | --- | --- |
| Coordinator | `case` (lời khách, `referenced_order_ids`, `received_at`) | Chọn hướng điều tra, giao việc, ghép `Finding` thành output, giao cho verifier | Không có | `task_assigned` cho agent chuyên trách và verifier |
| Order/item | `order_id` | Đơn có tồn tại không, trạng thái, các item (giá, phí ship, `seller_id`, `shipping_limit_date`) | `get_order`, `get_order_items` | `handoff` `ORDER_<STATUS>` / `ORDER_NOT_FOUND` / `ITEMS_FOUND` |
| Payment | `order_id` | Liệt kê các lần capture: số tiền, `authorization_id`, tổng đã thu | `get_payments` | `handoff` `PAYMENTS_<n>` |
| Shipment | `order_id` | Ngày bàn giao cho hãng, ngày giao thật, ngày hứa giao theo hãng vận chuyển | `get_shipment` | `handoff` `SHIPMENT_FOUND` / `SHIPMENT_NOT_FOUND` |
| Refund | `order_id` | Trạng thái hoàn tiền: `pending`, `failed` (kèm lý do), hạn xử lý | `get_refunds` | `handoff` `REFUNDS_<n>` |
| Policy | `topic` (`refund`, `late_delivery`, `refund_sla`, `payments`, `data_sources`) | Lấy luật áp dụng và ghi `policy_decided` | `get_policy` | `handoff` `POLICY_<TOPIC>` |
| Verifier | output nháp + ledger evidence của case | Kiểm các bất biến ở mục 6; không gọi tool | Không có | `verification_completed` (`PASS` hoặc `DOWNGRADED_<mã lỗi>`) |

Policy-agent không chỉ "nói chuyện cho đủ": các tham số lấy từ kết quả policy được dùng trong
luật, ví dụ `refund_line_entity` (đơn vị của dòng hoàn tiền), `processing_days` (hạn xử lý hoàn
tiền) và `delivery_date` (nguồn nào được tin khi hai nguồn lệch nhau).

## 3. Giao tiếp giữa các agent

- **Correlation:** mọi sự kiện trace và mọi lời gọi MCP đều mang `case_id`. `Ledger` và cache idempotency của
  gateway tách theo case; CLI gọi `forget_case()` khi xong case, nên evidence không đi từ case này sang case khác.
- **Message envelope:** coordinator giao việc bằng `task_assigned` (`actor=coordinator`, `target=<agent>`,
  `decision_code=<việc>`). Agent trả lời bằng `handoff` (`actor=<agent>`, `target=coordinator`,
  `decision_code=<kết quả>`, `evidence_refs=[ref]`). Agent dùng một evidence thì ghi
  `tool_result_consumed` (`tool_name`, `evidence_refs`, `attributes.found`).
- **Điều kiện handoff:** agent chuyên trách bàn giao ngay sau khi nhận evidence của mình. Coordinator chỉ giao
  việc kế tiếp sau khi nhận handoff, nên thứ tự là tuần tự và xác định. Ví dụ: lấy item chỉ khi shipment cho thấy
  đơn trễ (cần để biết ai bàn giao muộn); lấy policy `data_sources` chỉ khi order và shipment lệch ngày.
- **Timeout và vòng lặp:** mỗi lời gọi MCP có `call_timeout` 60 giây và tối đa 3 lần thử. Luồng điều tra là một
  cây quyết định không có vòng lặp: mỗi agent chạy tối đa một lần cho mỗi case (lời gọi trùng được gateway cache).
- Trace chỉ chứa sự kiện và mã quyết định quan sát được, không có nội dung suy luận.

## 4. Evidence lifecycle

1. `EvidenceGateway.call` kiểm mỗi phản hồi theo `mcp-evidence-response-v1`; phản hồi sai hợp đồng thành `invalid_response`.
2. `ResilientGateway` cache kết quả theo `(case_id, tool, args)`, nên cùng một câu hỏi chỉ có một `evidence_ref`.
3. `Agent.fetch` ghi evidence vào `Ledger` của case (ref và mọi giá trị chuỗi trong dữ liệu) rồi emit
   `tool_result_consumed`.
4. `rules.py` đọc evidence, tạo `Finding` và chỉ trích dẫn các ref thuộc nhóm bằng chứng liên quan tới loại
   vấn đề (đơn + thanh toán cho đơn hủy; thanh toán + item cho tranh chấp tiền; đơn + item + shipment cho giao trễ;
   hoàn tiền cho hoàn tiền đang chờ hoặc lỗi), cộng ref của policy đã áp dụng.
5. Evidence `found=false` vẫn là evidence: đơn không tồn tại thì ref của lần tra cứu đó được trích dẫn để chứng
   minh sự vắng mặt, và không gọi tiếp các tool khác với id đoán.
6. Verifier kiểm mọi ref trong output đều có trong ledger của chính case này trước khi chốt.

## 5. Failure policy

| Failure | Retry? | Fallback | Trace event/code |
| --- | --- | --- | --- |
| MCP timeout / 5xx / 429 | Có: tối đa 3 lần, exponential backoff + jitter, `call_timeout` 60s (`resilience.py`) | Hết lần retry thì `GatewayError(transient)`; case ra `insufficient_evidence`, confidence 0,2, hoàn 0 BRL (`fallback.py`), các case khác vẫn chạy tiếp | `verification_completed`, `FALLBACK_TOOL_TRANSIENT` |
| Not found (đơn không tồn tại) | Không | Không phải lỗi: server trả `found=false`, coordinator kết luận `insufficient_evidence` và trích dẫn ref đó, confidence 0,3 | `handoff` `ORDER_NOT_FOUND`, rồi `verification_completed` `PASS` |
| Entity ngoài phạm vi case | Không: cache âm | Không xảy ra vì chỉ dùng `referenced_order_ids`; nếu xảy ra, fallback của CLI | `FALLBACK_TOOL_INVALID_REQUEST` |
| Response sai evidence contract | Không | Fallback, không dùng dữ liệu đó | `FALLBACK_TOOL_INVALID_RESPONSE` |
| LLM lỗi / timeout / JSON hỏng | Không áp dụng: workflow này không dùng LLM nên không có điểm hỏng này | Không cần | Không có |
| Source conflict | Không phải lỗi gọi, nên không retry | Lấy `get_policy(data_sources)`; nguồn được tin là tracking của hãng vận chuyển nên chọn `shipment`, ghi vào `data_conflicts` (`field`, `sources`, `selected_source`, `resolution_code`) và hạ confidence từ 0,95 xuống 0,9. Nếu policy không nêu rõ nguồn thì `selected_source = null`, `resolution_code = AUTHORITY_UNKNOWN` | `policy_decided` `RESOLVE_SOURCE_CONFLICT` |
| Invalid specialist result | Không | Verifier hạ cấp output nháp thành `insufficient_evidence` (confidence 0,2, hoàn 0, chỉ giữ ref hợp lệ của case), không "sửa cho đẹp" | `verification_completed` `DOWNGRADED_<mã lỗi>` |
| Dữ liệu thiếu (không có item, ngày giao, lần capture) | Không | Kết luận `insufficient_evidence` với mã nguyên nhân cụ thể, ví dụ `ITEM_DATA_MISSING` | `handoff` bình thường, `PASS` ở verifier |

Kiểm thử offline: `day24 simulate` và `pytest` (xem `docs/resilience.md`). Retry có giới hạn và
idempotent; thiếu evidence không bao giờ được thay bằng dữ liệu phỏng đoán.

## 6. Verification invariants

Verifier (`workflow.verify_output`) chạy trên output nháp, không gọi tool, và kiểm:

1. **Tiền khớp:** tổng `refund_lines[].amount_brl` bằng `recommended_refund_brl` (làm tròn 2 chữ số).
2. **Trạng thái và tiền:** `no_action` thì không có tiền hoàn; `action_required` thì có ít nhất một hành động.
3. **Confidence:** trong khoảng [0, 1]; `insufficient_evidence` thì confidence không quá 0,5 và hoàn 0 BRL.
4. **Quyền sở hữu evidence:** mọi `evidence_ref` trong output đều do gateway trả về trong chính case này (ledger).
5. **Claim có bằng chứng:** kết luận khác `insufficient_evidence` thì phải có ít nhất một evidence.
6. **Entity scope:** mọi id trong `affected_entities` và `refund_lines[].entity_id` xuất hiện trong evidence
   của case hoặc là order được nêu trong case.
7. **Trách nhiệm nhất quán:** bên chịu trách nhiệm là `seller` thì `party_id` phải nằm trong `seller_ids`; các bên
   không phải seller hoặc hãng vận chuyển thì `party_id` là `null`.
8. **Xung đột nguồn:** `selected_source` của mỗi `data_conflicts` phải nằm trong `sources` (hoặc `null`).

Kiểm không qua thì hạ cấp, không vá. Schema (`day24 validate`) được CLI kiểm thêm một lần sau verifier.

## 7. Reproducibility

- **Model/config:** không dùng LLM (`LLM_PROVIDER` trống). Mọi kết luận do luật xác định trong `rules.py`
  quyết định, nên cùng evidence thì cho cùng output; không có random seed trong workflow.
  Chỉ có thứ tự mã tham chiếu (`evidence_ref`) khác nhau giữa các lần chạy, vì server cấp ref mới cho mỗi lời gọi.
- **Dependency:** `pyproject.toml` (Python 3.11 trở lên); cài bằng `pip install -e ".[dev]"`.
- **Concurrency:** tuần tự, một case một lần, mỗi agent một lời gọi MCP tại một thời điểm. Idempotency và gộp lời gọi
  song song của `ResilientGateway` vẫn có hiệu lực nếu sau này chạy song song.
- **Giới hạn tài nguyên:** 361 lời gọi MCP cho 100 case khi server không lỗi (số `requests` ở lần chạy `final`). Chỉ cần CPU.
- **Lệnh chạy** (cổng 8001 trên máy này đã bị chương trình khác chiếm nên dùng 18765, đặt trong `.env`):

  ```sh
  day24 mock-server --port 18765        # terminal 1 (không có --fault-rate cho lần chạy chấm điểm)
  day24 run --note "final"              # terminal 2
  day24 validate && day24 package && day24 verify --mssv 2A202603920
  ```

- **Khóa API:** `MCP_API_KEY` ở `.env`, không commit. Các ref được trích dẫn đều nằm trong audit của khóa này.
