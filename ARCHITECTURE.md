# Architecture Record · Day 24 · Track 3

Thiết kế của `src/student_agent/workflow.py`. Toàn bộ suy luận là luật (rule-based), không dùng
LLM; mọi số liệu lấy từ evidence MCP, lời khách chỉ dùng để định tuyến.

## 1. System overview

```text
inputs/<case_id>.json
   │  (CLI ghi case_received)
   ▼
Coordinator ── classify_claim(message) → CLAIM_* (chỉ để chọn agent / claim cần kiểm)
   │
   ├─ task_assigned → order-agent    ── get_order, get_order_items ─┐
   │     (order found=false → dừng, insufficient_evidence)          │
   ├─ task_assigned → payment-agent  ── get_payments               │
   ├─ task_assigned → refund-agent   ── get_refunds  (đơn huỷ/hết   ├─ ResilientGateway
   │                                    hàng hoặc khách hỏi refund) │  (idempotency, retry,
   ├─ task_assigned → shipment-agent ── get_shipment (claim giao    │   timeout) → MCP server
   │                                    trễ / chưa nhận / không rõ) │
   │  decide() → Draft(primary_issue, status, refund_lines, parties)│
   ├─ task_assigned → policy-agent   ── get_policy(topic) ─────────┘
   │     (thiếu điều khoản → hạ cấp; xung đột nguồn → get_policy("data_sources"))
   ▼
Verifier (không gọi tool) ── verify_output() → PASS hoặc DOWNGRADED_<lý do>
   ▼
output dict  (CLI validate schema, ghi outputs/, case_finalized)
```

Thứ tự ưu tiên trong `decide()` (mỗi bước chỉ dựa trên evidence):

1. Có refund `failed` → `refund_failed`; có refund `pending` trong SLA → `refund_pending`.
2. `order_status = canceled` và có capture → `canceled_order_paid`; `unavailable` → `unavailable_order_paid`.
3. Claim thanh toán: capture trùng (`authorization_id` + số tiền) → `duplicate_charge`; tổng capture
   > giá + phí ship → `payment_mismatch`; nhiều capture có tổng đúng → `valid_split_payment`.
4. Claim giao hàng: ngày giao (theo shipment) sau ngày hẹn tính theo **ngày lịch** → trễ; bàn giao
   cho hãng sau `shipping_limit_date` muộn nhất (so cả giờ) → `late_delivery_seller`, ngược lại
   `late_delivery_logistics`. Không trễ hoặc đã giao mà khách nói chưa nhận → `unsupported_claim`.
5. Không gì ở trên khớp, hoặc order `found=false` → `insufficient_evidence`.

## 2. Agent ownership

| Actor | Input | Trách nhiệm | Output/handoff |
| --- | --- | --- | --- |
| Coordinator | Case (lời khách, `referenced_order_ids`, `received_at`) | Phân loại claim, giao việc, chạy `decide()`, ghép output. Không gọi tool | `task_assigned`; output nháp cho verifier |
| Order/item | `order_id` | `get_order`, `get_order_items`: đơn có tồn tại, trạng thái, item, seller, giá, `shipping_limit_date` | `handoff` `ORDER_FOUND` / `ORDER_NOT_FOUND` |
| Payment | `order_id` | `get_payments`: các capture, tổng đã trả, nhóm capture trùng | `handoff` `SINGLE_CAPTURE` / `MULTIPLE_CAPTURES` / `DUPLICATE_CAPTURE_FOUND` |
| Refund | `order_id`, `received_at` | `get_refunds`: refund failed / pending / quá hạn SLA | `handoff` `REFUND_FAILED` / `REFUND_PENDING` / `REFUND_OVERDUE` / `NO_REFUND` |
| Shipment | `order_id` | `get_shipment`: ngày giao, ngày bàn giao, ngày hẹn, hãng vận chuyển | `handoff` `SHIPMENT_FOUND` / `SHIPMENT_NOT_FOUND` |
| Policy | `topic` | `get_policy(topic)` cho loại vấn đề đã chọn; `data_sources` khi có xung đột | `handoff` `POLICY_<TOPIC>_READ`, `policy_decided` |
| Verifier | Output nháp + kho evidence của case | Kiểm invariant (mục 6), hạ cấp nếu sai. Không gọi tool | `verification_completed` `PASS` / `DOWNGRADED_*` |

Quyền gọi tool là cố định trong code: mỗi hàm agent chỉ gọi tool của miền mình qua
`CaseWorkspace.fetch()`. Không dùng `get_seller`, `get_customer`, `get_product`: seller id đã có
trong item, luật nghiệp vụ không cần thông tin khách hay sản phẩm.

## 3. Giao tiếp giữa các agent

- **Envelope:** coordinator chỉ giao `order_id` của case (hoặc `topic` cho policy-agent). Agent trả
  về một dict fact đã rút gọn (ví dụ `total_captured`, `duplicates`, `failed`, `late`) và ghi
  `handoff` kèm `decision_code` và `evidence_refs` đã dùng.
- **Correlation:** mọi sự kiện trace có `case_id`; mọi lời gọi gateway truyền đúng `case_id`.
  `CaseWorkspace` được tạo mới cho từng case, nên evidence không đi qua case khác.
- **Điều kiện handoff:** order-agent dừng chuỗi khi `found=false` (không gọi payment/shipment với
  đơn không tồn tại). Refund-agent chỉ được giao khi đơn huỷ/hết hàng hoặc khách hỏi refund;
  shipment-agent chỉ được giao khi claim liên quan tới giao hàng.
- **Không vòng lặp:** luồng là một chuỗi thẳng, mỗi agent được giao tối đa một lần (policy-agent
  tối đa hai topic, có cache theo topic). Không agent nào tự giao việc cho agent khác.
- **Timeout:** do `ResilientGateway` (`call_timeout` 60 s, 3 lần thử). Trace chỉ ghi decision code,
  không ghi nội dung suy luận hay dữ liệu cá nhân.

## 4. Evidence lifecycle

1. `EvidenceGateway` kiểm response theo contract `day24-mcp-evidence-v1`; sai contract thì raise.
2. `CaseWorkspace.fetch()` lưu `data` và `evidence_ref` theo slot (`get_order`,
   `get_policy:refund`...), thêm ref vào tập `consumed`, emit `tool_result_consumed`.
3. Mỗi `primary_issue` có danh sách tool được trích dẫn (`CITED_TOOLS`) + policy topic đã dùng:
   output chỉ trích dẫn evidence thật sự hỗ trợ kết luận (ví dụ `duplicate_charge` trích order,
   items, payments, policy `payments`; không trích shipment).
4. `found=false` vẫn là evidence: case đơn không tồn tại trích đúng ref `get_order` đó.
5. CLI gọi `gateway.forget_case()` sau mỗi case; workflow không đọc file nào của server.

## 5. Failure policy

| Failure | Retry? | Fallback | Trace event/code |
| --- | --- | --- | --- |
| MCP timeout / 5xx / 429 | Có: tối đa 3 lần, exponential backoff + jitter, `call_timeout` 60s (`resilience.py`) | Hết lần retry thì `GatewayError(transient)`, case ra `insufficient_evidence` (`fallback.py`) | `verification_completed`, `FALLBACK_TOOL_TRANSIENT` |
| Not found | Không: cache âm theo idempotency key | Entity không tồn tại trả `found=false` → `insufficient_evidence`, trích ref đó | `handoff` `ORDER_NOT_FOUND`, `verification_completed` `PASS` |
| Response sai evidence contract | Không | Fallback, không dùng dữ liệu đó | `FALLBACK_TOOL_INVALID_RESPONSE` |
| LLM lỗi / timeout / JSON hỏng | Không dùng LLM | Phân loại claim bằng luật từ khoá | Không áp dụng |
| Source conflict | Không | Hỏi `get_policy("data_sources")`; chọn shipment (carrier tracking) cho ngày giao, ghi `data_conflicts`, giảm confidence 0,93 → 0,85 | `policy_decided` `DATA_SOURCE_SHIPMENT_SELECTED` |
| Invalid specialist result | Không | Policy thiếu điều khoản cần thiết → `insufficient_evidence` (`POLICY_PROVISION_MISSING`); verifier phát hiện invariant sai → hạ cấp `insufficient_evidence`, refund 0 | `verification_completed` `DOWNGRADED_<lý do>` |

Kiểm thử offline: `day24 simulate` và `pytest` (xem `docs/resilience.md`).

## 6. Verification invariants

`verify_output()` kiểm trước khi trả output:

- tổng `refund_lines[].amount_brl` bằng `recommended_refund_brl` (sai số 0,01);
- `no_action` không có tiền hoàn; `action_required` phải có ít nhất một hành động;
- `insufficient_evidence` có confidence ≤ 0,4 và không hoàn tiền; confidence trong [0, 1];
- có ít nhất một `evidence_ref`, và mọi ref đều nằm trong tập `consumed` của **case này**;
- mọi id trong `affected_entities` và `refund_lines[].entity_id` xuất hiện trong evidence đã nhận
  (không id đoán từ lời khách);
- schema được CLI kiểm lại bằng `l3a-output-v2.schema.json`.

Một invariant sai → hạ cấp toàn bộ kết luận về `insufficient_evidence` / `needs_investigation`,
confidence 0,2, không hoàn tiền, cause `VERIFIER_<lý do>`; không "sửa" số cho đẹp.

## 7. Reproducibility

- Không model, không seed: workflow tất định; chỉ jitter của retry trong `resilience.py` là ngẫu
  nhiên (không ảnh hưởng kết luận).
- Phụ thuộc theo `pyproject.toml`, Python 3.13 trong `.venv`; chạy tuần tự từng case, mỗi case gọi
  tuần tự (không concurrency).
- Lệnh: `day24 mock-server` (terminal riêng) rồi `day24 run --note "<note>"`, `day24 validate`,
  `day24 package`, `day24 verify --mssv 2A202603554`. Fault injection chỉ cấu hình ở server
  (`--fault-rate`). Số đo nằm trong `results/runs.csv`. Không ghi API key vào repo.
