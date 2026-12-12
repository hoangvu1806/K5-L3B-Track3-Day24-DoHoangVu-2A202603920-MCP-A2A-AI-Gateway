# Bài nâng cao Day 24: MCP Apps và AG-UI

Hai bài bonus nằm trong thư mục này. Cả hai dùng lại `workflow.solve_case`, `ResilientGateway` và `TraceWriter` của bài chính mà không sửa chúng.

| Bài | Thư mục | Đề |
|---|---|---|
| MCP Apps: màn hình duyệt case | [`case_review/`](case_review/) | [docs/advanced/01-mcp-apps.md](../docs/advanced/01-mcp-apps.md) |
| AG-UI: timeline điều tra và chat | [`agui/`](agui/) | [docs/advanced/02-ag-ui.md](../docs/advanced/02-ag-ui.md) |

## Cài đặt

```sh
pip install -e ".[dev,advanced]"     # thêm ag-ui-protocol và uvicorn
pytest -q advanced/tests             # 19 test, không cần mạng hay mock-data/
```

Mọi lệnh chạy từ thư mục gốc của repo, trong `.venv`.

## 1. MCP Apps: `case-review`

Đây là một MCP server riêng, tách khỏi Evidence Gateway. Server chỉ đọc `outputs/` và `traces/trace.jsonl`, và chỉ ghi vào `review/flags.jsonl`.

| Tool | Ai được gọi | Việc làm |
|---|---|---|
| `review_case(case_id)` | model và app | Có `_meta.ui.resourceUri = ui://case-review/review.html`. Trả `structuredContent` gồm assessment, refund và `refund_lines`, `responsible_parties`, `data_conflicts`, timeline trace, danh sách `evidence` (mỗi ref ghi agent đã `tool_result_consumed` nó, hoặc "không liên kết"), và `review_hints`. Phần `content` dạng text vẫn đủ nghĩa cho host không hỗ trợ Apps. |
| `flag_case(case_id, reason_code)` | chỉ app (`visibility=["app"]`) | Ghi một dòng vào `review/flags.jsonl`. Idempotent theo cặp `(case_id, reason_code)`. |
| `list_cases()`, `list_flagged()` | model | Liệt kê case cùng verdict, và các case đã bị đánh dấu. |

Ràng buộc an toàn:

- `case_id` được kiểm bằng `CASE_ID_PATTERN` trước khi đọc file, nên `../secrets` bị từ chối. Đường dẫn sau khi resolve cũng phải nằm trong `outputs/`.
- `reason_code` phải khớp `^[A-Z][A-Z0-9_]{2,79}$`.
- HTML tự chứa, không tải script từ CDN.
- UI chỉ nhận message có `event.source === window.parent` và chỉ render bằng `textContent`.

Cách chạy:

```sh
python -m advanced.case_review host --port 8765    # host demo trong trình duyệt: http://127.0.0.1:8765/
python -m advanced.case_review serve --port 3001   # Streamable HTTP /mcp cho host MCP Apps khác (vd. ext-apps basic-host)
python -m advanced.case_review stdio               # cho host desktop
```

Host demo ([`case_review/host.py`](case_review/host.py), [`host.html`](case_review/host.html)) thay cho `examples/basic-host` của ext-apps, để demo không cần Node. Phần Python là MCP client nối in-process với server và chặn "model" gọi tool chỉ dành cho app. Phần trang web đóng vai host của giao thức MCP Apps:

1. hiển thị `ui://` trong iframe `sandbox="allow-scripts"`;
2. trả lời `ui/initialize`;
3. gửi `ui/notifications/tool-input` rồi `tool-result`;
4. chuyển tiếp `tools/call` của view;
5. đổi chiều cao iframe theo `ui/notifications/size-changed`.

Cột log bên trái in từng message của giao thức.

## 2. AG-UI: timeline điều tra và chat

`POST /agent` nhận một `RunAgentInput` và trả về SSE. Có hai trường hợp:

- tin nhắn có mã case, hoặc `forwardedProps.case_id`, thì backend chạy điều tra;
- mọi tin nhắn khác là câu hỏi tiếp theo trong cùng `threadId`.

```text
solve_case ──▶ ObservingGateway ──▶ ResilientGateway ──▶ AttemptProbe ──▶ MCP Evidence Gateway
    │            TOOL_CALL_START/ARGS/END/RESULT              mỗi lần thử lỗi: add /timeline/- (attempt_failed)
    └──▶ ObservingTrace ──▶ TraceWriter(traces/agui-trace.jsonl)
             mỗi trace event: STATE_DELTA add /timeline/-
             task_assigned / handoff / verification_completed: STEP_STARTED / STEP_FINISHED
```

- `TOOL_CALL_RESULT` chỉ mang `{tool_name, evidence_ref, domain, found, attempts}` (hoặc `error_kind`), không mang dữ liệu evidence.
- Kết thúc điều tra là một `STATE_DELTA` thay `/output`, `/stats`, `/status = "done"`, rồi một tin nhắn tóm tắt, rồi `RUN_FINISHED`.
- Nếu solver ném lỗi, kể cả `NotImplementedError`, stream kết thúc bằng `RUN_ERROR` và không gửi gì sau đó. Các step còn mở được đóng trước khi stream kết thúc. `GatewayError` được xử lý giống `day24 run`: kết quả là `insufficient_evidence`.
- Nếu client ngắt kết nối giữa chừng, task điều tra bị huỷ.
- Chat trả lời bằng luật (không gọi LLM), chỉ từ output của thread đó: hoàn bao nhiêu, ai chịu trách nhiệm, bằng chứng nào, xung đột, hành động, kết luận.
- Trace của demo ghi vào `traces/agui-trace.jsonl`, không trộn vào `traces/trace.jsonl` của bài nộp.

Cách chạy:

```sh
day24 mock-server --fault-rate 0.05      # terminal 1 (cổng theo MCP_ENDPOINT trong .env)
python -m advanced.agui --port 8000      # terminal 2, mở http://127.0.0.1:8000/
```

Frontend ([`agui/index.html`](agui/index.html)) không dùng framework. Nó tự đọc SSE từ `fetch().body` (`ReadableStream`) và tự áp dụng JSON Patch.

## Test

| File | Kiểm |
|---|---|
| [`tests/test_case_review.py`](tests/test_case_review.py) | `list_tools` có `_meta.ui`; `read_resource` trả MIME `text/html;profile=mcp-app`; phát hiện ref không có `tool_result_consumed`; từ chối 7 `case_id` xấu; `flag_case` idempotent và không đụng `outputs/`. Dùng `async with Client(server)`. |
| [`tests/test_agui.py`](tests/test_agui.py) | Thứ tự event (RUN, TEXT_MESSAGE, TOOL_CALL, STEP). `STATE_SNAPSHOT` cộng mọi `STATE_DELTA` cho ra `status="done"`, `output.case_id` đúng và đủ 5 event bắt buộc. Câu hỏi tiếp theo trong cùng `threadId` được trả lời từ output đó. Solver ném lỗi thì kết thúc bằng `RUN_ERROR`. Retry hiện trên stream mà run vẫn hoàn tất. Endpoint HTTP trả SSE. Chạy `solve_case` thật với mock Evidence Gateway qua MCP in-process. |
