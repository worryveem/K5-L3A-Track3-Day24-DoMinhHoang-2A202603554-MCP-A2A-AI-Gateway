# Báo cáo Day 24 · Track 3 · Đỗ Minh Hoàng · 2A202603554

Fork: https://github.com/worryveem/K5-L3A-Track3-Day24-DoMinhHoang-2A202603554-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: `5ffbb66` ("Du doan thi nghiem"), trước lần chạy `fault=0` đầu tiên lúc 2026-12-11T03:18:09Z.

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---|---|---|
| `fault=0` | 0 | 0 | Lần chạy `dev` (cùng code) có 443 requests, 0 lỗi: không tiêm lỗi thì không có gì để retry. |
| `fault=0.05` | ≈ 23 (khoảng 12–35) | 0 | Mỗi lần gọi server lỗi với xác suất 0,05, gateway thử tối đa 3 lần: số retry kỳ vọng ≈ 443 × (0,05 + 0,05²) ≈ 23. Một request chỉ thất bại hẳn khi lỗi cả 3 lần (0,05³ = 1,25·10⁻⁴), kỳ vọng 443 × 1,25·10⁻⁴ ≈ 0,06 request, nên gần như chắc chắn 0 fallback. |
| `fault=0.2` | ≈ 106 (khoảng 85–130) | ≈ 3 (khoảng 1–6) | Retry kỳ vọng ≈ 443 × (0,2 + 0,2²) ≈ 106. Xác suất lỗi cả 3 lần là 0,2³ = 0,008, kỳ vọng 443 × 0,008 ≈ 3,5 request hỏng; mỗi request hỏng làm `gateway.call` raise `GatewayError` và cả case rơi về fallback, nên ≈ 3 case. `server_calls` ≈ `requests` + `retries`. |

Sau khi chạy: dự đoán nào sai, sai vì cơ chế gì?

- `fault=0`: đúng (0 retry, 0 fallback trên 443 requests).
- `fault=0.05`: đo được 28 retry, nằm trong khoảng dự đoán 12–35 (kỳ vọng ≈ 23); 0 fallback đúng.
  Lệch +5 retry so với kỳ vọng là dao động ngẫu nhiên của lỗi tiêm (độ lệch chuẩn của số lần lỗi
  ≈ √(443 × 0,05 × 0,95) ≈ 4,6).
- `fault=0.2`: đo được 100 retry (dự đoán ≈ 106) và 2 fallback (dự đoán ≈ 3, khoảng 1–6): cả hai
  nằm trong khoảng. Điểm tôi **không dự đoán**: `requests` giảm từ 443 xuống 439. Cơ chế:
  `gateway.call` raise `GatewayError` ở lời gọi hỏng, `solve_case` dừng nên các lời gọi sau trong
  case đó không xảy ra. Case `L3A_MOCK_051` hỏng ngay ở `get_order` (lời gọi đầu) nên mất 4
  requests (items, payments, refunds, policy); `L3A_MOCK_025` hỏng ở `get_policy` (lời gọi cuối)
  nên không mất request nào: 443 − 4 = 439.

## 1. Thí nghiệm độ bền

Số lấy từ `results/runs.csv` (cột `note`, `requests`, `server_calls`, `retries`, `failures`,
`fallback_cases`).

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | `95dfe86b71b1` | 443 | 443 | 0 | 0 | 0 |
| `fault=0.05` | `95dfe86b71b1` | 443 | 471 | 28 | 0 | 0 |
| `fault=0.2` | `95dfe86b71b1` | 439 | 539 | 100 | 2 | 2 |

Giải thích bằng số (nêu metric và điều kiện cho mọi so sánh):

- Retry che được lỗi tới mức `fault` nào? Ở `fault=0.05`, retry che **toàn bộ**: 28 lần gọi lỗi
  đều được thử lại thành công, `failures` = 0, `fallback_cases` = 0 trên 100 case. Ở `fault=0.2`,
  retry che 100 lần gọi lỗi nhưng 2 request lỗi cả 3 lần (`failures` = 2), nên bắt đầu có fallback
  (2/100 case). Với 3 lần thử, xác suất một request hỏng hẳn là fault³: 1,25·10⁻⁴ ở 0,05 so với
  8·10⁻³ ở 0,2 (gấp 64 lần), nên khoảng giữa 0,05 và 0,2 là nơi fallback bắt đầu xuất hiện với
  ≈ 440 requests mỗi lần chạy.
- Vì sao `server_calls` lớn hơn `requests` khi có lỗi, và lớn hơn bao nhiêu? `requests` đếm lời gọi
  logic của agent; `server_calls` đếm mọi lần gateway gửi lên server, kể cả lần retry. Trong cả 3
  điều kiện `server_calls` − `requests` = `retries` đúng bằng nhau: 0 ở `fault=0`, 471 − 443 = 28
  (+6,3 %) ở `fault=0.05`, 539 − 439 = 100 (+22,8 %) ở `fault=0.2`. `cache_hits` = 0 ở cả 3 điều
  kiện vì workflow không gọi lại cùng `(case_id, tool, args)` trong một case, nên idempotency
  không giảm thêm lời gọi nào.
- Case nào bị fallback ở `fault=0.2`, và điều đó ảnh hưởng gì tới kết luận của case?
  `L3A_MOCK_025` (`get_policy` lỗi 3 lần) và `L3A_MOCK_051` (`get_order` lỗi 3 lần). Ở lần chạy
  `final` (`fault=0`) hai case này là `late_delivery_logistics` hoàn 16,13 BRL và
  `unavailable_order_paid` hoàn 84,23 BRL; ở `fault=0.2` cả hai thành `insufficient_evidence`,
  `needs_investigation`, confidence 0,2, hoàn 0 BRL, cause `TOOL_TRANSIENT`. Kết luận an toàn
  (không đoán) nhưng sai nghiệp vụ, nên bài nộp dùng lần chạy `final` với `fault=0`
  (0 fallback).

## 2. Naive so với resilient (`day24 simulate`)

```text
scenario           naive   calls | resilient calls retry dedup llm           detail
-----------------------------------------------------------------------------------
happy_path         OK          4 | OK            4     0     0 -
transient_timeout  CRASH       2 | OK            3     1     0 -             naive: TimeoutError: MCP tool get_payments timed out
server_503_twice   CRASH       1 | OK            4     2     0 -             naive: RuntimeError: MCP tool get_order failed: 503 service unavailable
hung_call          OK          2 | OK            3     1     0 -
full_outage        CRASH       2 | FALLBACK      4     2     0 -             transient -> insufficient_evidence
not_found          CRASH       1 | FALLBACK      1     0     0 -             not_found -> insufficient_evidence
bad_response       CRASH       2 | FALLBACK      2     0     0 -             invalid_response -> insufficient_evidence
duplicate_calls    OK          5 | OK            2     0     3 -
llm_primary_down   CRASH       1 | OK            1     0     0 secondary     naive: LLMError: overloaded
llm_bad_json       CRASH       1 | OK            1     0     0 secondary     naive: ValueError: no JSON object in response
llm_all_down       CRASH       1 | FALLBACK      1     0     0 rule_fallback LLM down -> rule
```

Trên 11 kịch bản: naive crash 8, OK 3; resilient OK 7, FALLBACK 4, crash 0.

Một kịch bản naive crash hoặc gọi trùng, và cơ chế nào trong `resilience.py` sửa nó:

- `server_503_twice`: naive crash ngay ở lời gọi đầu (1 call, `RuntimeError ... 503`). Resilient
  dùng `ResilientGateway._call_with_retry`: `classify()` xếp 503 là `ErrorKind.TRANSIENT`, chờ theo
  `RetryPolicy.delay()` (0,5 s × 2^(attempt−1), jitter ±25 %) rồi thử lại; 2 retry, lần thứ 3 thành
  công, case OK với 4 calls.
- `duplicate_calls`: naive gửi 5 calls lên server; resilient chỉ 2, 3 lời gọi trùng được trả từ
  cache. Cơ chế: `idempotency_key(case_id, tool, args)` + `_results` (kết quả đã có) và
  `_inflight` (lời gọi đang chạy, các lời gọi đồng thời cùng key chờ chung một future).

## 3. Phân tích 3 case

Mỗi case: lời khách nói gì, agent nào gọi tool nào, `evidence_ref` nào, kết luận và confidence.

### 3.1 Một case `insufficient_evidence`

**`L3A_MOCK_007`**: khách viết "I paid for order … and never heard back. What happened?".

- Coordinator phân loại claim `PAYMENT_GENERIC`, giao `order-agent` (`LOOKUP_ORDER`).
- `order-agent` gọi `get_order` → `ev_MOCK_wpMp16G9wmyZczCqbnXGYx3a2Jzi3yfX`, `data.found=false`.
  Agent handoff `ORDER_NOT_FOUND` và **dừng chuỗi**: không gọi payment/shipment với một đơn
  không tồn tại.
- Kết luận: `insufficient_evidence`, `needs_investigation`, confidence 0,25, hoàn 0 BRL, cause
  `ORDER_NOT_FOUND`, hành động `ESCALATE_TO_MANUAL_REVIEW`; trích dẫn đúng 1 ref ở trên (bằng
  chứng của sự vắng mặt). Verifier `PASS` (không hoàn tiền, confidence ≤ 0,4, ref đã consumed).
- Vì sao không phải `unsupported_claim`: không có evidence nào **nói ngược** lời khách (không có
  đơn, thanh toán hay giao hàng để so); chỉ có sự vắng mặt của đơn, nên không đủ cơ sở kết luận.
  Cả 9 case `insufficient_evidence` trong lần chạy `final` đều cùng mẫu này.

### 3.2 Một case có `data_conflicts`

**`L3A_MOCK_022`**: khách viết "Order … arrived 11 days late. I want compensation.".

- Claim `LATE_DELIVERY`. `order-agent`: `get_order` (`ev_MOCK_zvxI0wyTx5TvxyT794CdO_DEVsDglxSi`),
  `get_order_items` (`ev_MOCK_TRb9Fjd51FJroBoPsGk4kJNCO5gq6gtO`, 2 item, `shipping_limit_date`
  muộn nhất 2017-04-26 21:01:54). `payment-agent`: `get_payments` (dùng để kiểm, không trích vì
  không liên quan kết luận). `shipment-agent`: `get_shipment`
  (`ev_MOCK_vJhwr_IakRLAlW8EKxAgs5pnD38DlgRM`).
- Xung đột: `order.order_delivered_customer_date` = 2017-05-17 09:30:02, nhưng
  `shipment.delivered_at` = 2017-05-18 18:30:02. `policy-agent` gọi
  `get_policy("data_sources")` (`ev_MOCK_yx5YJZCM5fIHfDJSzBn1azxIioHEX63s`): "Carrier tracking
  (shipment) is authoritative". Ghi `data_conflicts`: field `delivered_at`, sources
  `[order, shipment]`, selected `shipment`, `CARRIER_TRACKING_AUTHORITATIVE`.
- Suy luận: ngày giao 2017-05-18 > ngày hẹn 2017-05-12 (so ngày lịch) → trễ 6 ngày (khách nói 11:
  lời khách phóng đại, không dùng). Bàn giao cho hãng 2017-05-04 11:36:47 > hạn 2017-04-26
  21:01:54 → lỗi seller. `get_policy("late_delivery")`
  (`ev_MOCK_l2dnwS4650-3AUv5TExrVCoqbMkjJYxv`): hoàn toàn bộ `freight_value` = 32,65 BRL.
- Kết luận: `late_delivery_seller`, `action_required`, confidence 0,85 (hạ từ 0,93 vì có xung
  đột nguồn), refund line 32,65 BRL theo `order_id`. Ở case này cả hai nguồn đều cho kết luận
  "trễ", nên xung đột không đổi `primary_issue`, chỉ đổi ngày được dùng.

### 3.3 Một case bạn làm sai hoặc không chắc

**`L3A_MOCK_005`** (và 8 case `unavailable_order_paid` khác): khách viết "item out of stock and I
was charged anyway".

- Evidence: `get_order` (`order_status = unavailable`), `get_order_items` trả `items: []`,
  `get_payments` 1 capture 245,66 BRL, `get_refunds` rỗng, `get_policy("refund")`: "Refund the full
  amount captured", `refund_line_entity: order_id`. Phần loại vấn đề và số tiền (245,66 BRL, theo
  `order_id`) tôi khá chắc vì đi thẳng từ policy.
- **Không chắc**: bên chịu trách nhiệm. Tôi chọn `seller` với `party_id = null` (hết hàng thường
  là lỗi tồn kho của seller), nhưng không có item nên không có `seller_id` nào trong evidence, và
  policy `refund` không nói ai chịu trách nhiệm. Đáp án có thể là `platform` (sàn nhận tiền cho
  đơn không thể giao, giống cách tôi xử lý `canceled_order_paid`). Tương tự, với các case không
  có lỗi (`valid_split_payment`, `unsupported_claim`, `refund_pending`) tôi để
  `responsible_parties` rỗng: đáp án có thể chờ `unknown`.
- Cách sửa: không đoán thêm từ dữ liệu hiện có. Khi có phản hồi của scorer (thành phần "nhất quán
  giữa các field"), đổi bảng `party` trong `decide()` theo đúng một chỗ; nếu sàn có policy về
  trách nhiệm cho đơn `unavailable`, policy-agent đọc nó và dùng thay cho hằng số.

## 4. Giới hạn

Bài là **mô phỏng**. Với mỗi phần, nêu một hệ quả cụ thể cho kết luận của bạn:

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm | Mọi refund, capture trùng, thu thừa và xung đột ngày giao là dữ liệu sinh theo mẫu sạch (9 case mỗi loại, trùng thì cùng `authorization_id` và cùng số tiền tuyệt đối). Luật so khớp chính xác của tôi (sai số 0,01 BRL) đạt phân bố 9–10 case mỗi loại trên bộ này, nhưng với dữ liệu thật (capture trùng lệch vài xu, refund một phần) nhiều case sẽ rơi vào `insufficient_evidence` hoặc bị xếp sai. |
| Lời khiếu nại sinh từ mẫu câu | 100 lời khách chỉ dùng 18 mẫu câu tiếng Anh: bộ phân loại từ khoá `classify_claim` bao được 100/100 case, không cần LLM. Với tin nhắn thật (tiếng Bồ Đào Nha, sai chính tả, nhiều vấn đề trong một tin) luật từ khoá sẽ định tuyến sai; nhánh `UNKNOWN` có sẵn nhưng chưa được kiểm trên dữ liệu như vậy. |
| Gateway chạy local, lỗi tiêm ngẫu nhiên theo `--fault-rate` | Lỗi là 503 độc lập, đều theo từng lời gọi, không có độ trễ mạng thật: vì vậy công thức fault³ dự đoán đúng 2 fallback ở `fault=0.2`. Lỗi thật thường theo cụm (cả dịch vụ sập vài phút); khi đó 3 lần thử với backoff tối đa ≈ 1,5 s không đủ và số fallback sẽ cao hơn nhiều so với 2/100 đo được. |
| Chấm bằng scorer so với đáp án có sẵn | Tôi không có đáp án, nên những quy ước không có trong policy (bên chịu trách nhiệm của `unavailable_order_paid`, mã `cause_code`/hành động, `case_status` của `refund_pending`) là lựa chọn của tôi và có thể lệch đáp án dù kết luận nghiệp vụ đúng. Scorer cũng không đo được kết luận có hợp lý với nhân viên chăm sóc khách hàng hay không. |

## 5. Ghi nhận hỗ trợ

AI đã dùng (công cụ, cho phần nào), tài liệu đã đọc, người đã trao đổi:

- AI: Claude Code (Claude Sonnet 5.5) hỗ trợ đọc tài liệu đề, khảo sát dữ liệu qua MCP, viết
  `src/student_agent/workflow.py`, `ARCHITECTURE.md`, chạy thí nghiệm và soạn nháp báo cáo này.
  Tôi đã đọc lại và chịu trách nhiệm về toàn bộ code và số liệu.
- Tài liệu: `README.md`, `docs/GUIDE.md`, `docs/mock-server.md`, `docs/resilience.md`,
  `RUBRIC.md`, `contracts/schemas/l3a-output-v2.schema.json`, nội dung 5 policy lấy qua
  `get_policy`.
- Người đã trao đổi: không có.

## 6. Bonus (nếu làm)

Không làm bài nâng cao.
