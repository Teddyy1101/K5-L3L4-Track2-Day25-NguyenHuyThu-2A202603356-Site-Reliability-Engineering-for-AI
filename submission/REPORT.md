# Báo cáo Day 25: SRE cho dịch vụ LLM

Họ tên: Nguyen Huy Thu · MSSV: 2A202603356 · Máy đo (CPU, số lõi, OS, Python): Intel Core i5-11400H @ 2.70 GHz, 6 lõi / 12 luồng, Windows 11 (10.0.26100), Python 3.14.10 (AMD64). Lúc đo, máy có một tiến trình khác chiếm nhiều CPU (tải 50–100%), nên số đo dao động giữa các lần chạy. Mọi số dưới đây lấy từ lượt `py lab.py all` cuối cùng (seed 25).

Mọi số liệu dẫn kèm đường dẫn tệp trong `results/`.

## Phần A: SLI, SLO và baseline

**A1.** SLI đã chọn và lý do tách TTFT/TPOT:

- **Availability SLI** = số request trả `200` / số request hợp lệ, đo tại gateway trong cửa sổ 30 ngày. Mục tiêu 99%. Request `401` (sai key) không tính vì đó là lỗi của client. `503 shed` và `5xx` từ provider **có** tính là lỗi. `429 tenant_rate_limit` chỉ loại khỏi mẫu số khi tenant vượt hạn mức đã ký; tenant trong hạn mức mà bị 429 thì tính là lỗi.
- **Latency SLI** = tỉ lệ request thành công có TTFT ≤ 800 ms, với TTFT đo từ lúc gateway nhận request đến token đầu tiên. Cách đo này tính cả thời gian xếp hàng, retry và backoff (`vlab/gateway.py`, `rec["ttft_ms"]`). Mục tiêu p95 ≤ 800 ms. `submission/slo.json` giữ nguyên `ttft_p95_ms: 800`, `availability: 0.99`.
- **TPOT** theo dõi làm SLI riêng, chỉ để quan sát; baseline p50 8,8 ms, p95 9,06 ms (`results/baseline.json`).

Vì sao không gộp TTFT và TPOT thành một con số "latency":

1. Hai số do hai cơ chế khác nhau quyết định. TTFT gồm hàng đợi decode slot cộng prefill, cộng retry và backoff ở gateway; nó tăng vọt khi quá tải (Phần D). TPOT là tốc độ decode của model, gần như hằng số (8,8–9,1 ms ở mọi kịch bản).
2. Người dùng chat cảm nhận độ trễ chủ yếu qua TTFT, vì sau token đầu văn bản đã chạy liên tục. Còn tổng thời gian phụ thuộc `max_tokens`: baseline có `total_ms` trung bình 412,6 ms với 32 token ra, nhưng TTFT p50 chỉ 137,3 ms.
3. Cách khắc phục khác nhau. TTFT xấu thì xử lý bằng shedding, giới hạn tenant hoặc thêm slot. TPOT xấu thì xử lý bằng model nhỏ hơn, batching hoặc phần cứng. Gộp lại thì không biết phải sửa ở đâu.

**A2.** p95 TTFT tự tính và so với `results/baseline.json`: đọc `results/baseline.requests.jsonl` có 137 request, cả 137 đều `200`. Tôi sắp xếp `ttft_ms` rồi lấy phần tử `sorted[int(0.95·137)] = sorted[130]` (nearest-rank, cùng công thức `pct()` của harness) và được **205,8 ms**, khớp đúng `ttft_ms.p95 = 205.8` trong `results/baseline.json`. p50 (137,3) và p99 (252,1) cũng khớp. Nếu dùng nội suy tuyến tính (`statistics.quantiles(..., method="inclusive")`) thì được 192,68 ms. Lệch 13 ms là do phương pháp tính percentile chứ không phải do dữ liệu: với n = 137, phía trên p95 chỉ còn 7 mẫu, nên đuôi phân phối rất nhạy với cách chọn chỉ số. Vì vậy khi báo cáo cần ghi kèm số mẫu và phương pháp tính. Span tương ứng trong `results/baseline.spans.jsonl` dùng thuộc tính GenAI semconv v0.1.0: `gen_ai.operation.name=chat`, `gen_ai.request.model=main-large`, `gen_ai.usage.input_tokens=72`, `gen_ai.usage.output_tokens=32`.

**A3.** Error budget 30 ngày (phút, số request lỗi ở 300 req/phút):

- Tính theo thời gian: (1 − 0,99) × 30 × 24 × 60 = **432 phút**, tức 7,2 giờ có thể "sập hoàn toàn" mỗi 30 ngày.
- Tính theo request: 300 req/phút × 43 200 phút = 12 960 000 request mỗi 30 ngày. 1% số đó là **129 600 request lỗi**, tương đương 432 phút × 300 req/phút.

## Phần B: Resilience dưới chaos

**B1.** Bảng trước/sau theo từng hook. Mỗi ô ghi success / p95 TTFT (ms) / amplification. Mỗi dòng sau dòng starter bật thêm một hook. Biến thể của mỗi dòng nằm trong `results/<thư mục>/policy_variant.py`: đó là `submission/policy.py` cộng vài dòng ghi đè `CONFIG` ở cuối tệp.

| Thay đổi | errors: success / p95 / amp | outage: success / p95 / amp | ratelimit: success / p95 / amp |
|---|---|---|---|
| starter (`results/before/chaos.json`) | 0,7681 / 175,6 / 1,00 | 0,0 / – / 1,00 | 0,8519 / 254,9 / 1,00 |
| + `is_retryable` (429/500/502/503) + `backoff_delay` full jitter + `retry-after`, `max_attempts=3`; breaker không bao giờ mở, chưa fallback (`results/b1-retry/chaos.json`) | 1,0 / 235,7 / 1,29 | 0,0 / – / **3,00** | 0,9136 / 1256,8 / 1,309 |
| + `CircuitBreaker` (5 lỗi liên tiếp, mở 2 s, half-open 1 probe) (`results/b2-breaker/chaos.json`) | 1,0 / 238,2 / 1,29 | 0,0 / – / 0,261 | 0,9136 / 2179,1 / 1,235 |
| + `fallback_model = fallback-small`, đây là bản nộp (`results/chaos.json`) | **1,0 / 227,2 / 1,29** | **1,0 / 182,8 / 1,304** | 0,9506 / 2371,3 / 1,432 |
| bản nộp nhưng **không** retry 429 (`retry_429=False`) (`results/b3-no429/chaos.json`) | 1,0 / 215,3 / 1,29 | 1,0 / 178,6 / 1,304 | 0,8519 / 196,1 / 1,074 |

Cơ chế của từng bước:

- **Retry.** Với lỗi 503 độc lập xác suất 20%, ba lần thử đều hỏng có xác suất 0,2³ = 0,8%. Vì vậy `errors` lên success 1,0 với 89 lời gọi cho 69 request (amp 1,29, gần 1 + 0,2 + 0,04 theo lý thuyết). p95 tăng khoảng 60 ms do backoff U(0, 50 ms) và U(0, 100 ms).
- **Outage cần breaker.** Khi model chết hẳn, retry chỉ nhân tải: amp lên 3,0 (207 lời gọi) mà success vẫn bằng 0. Đây đúng là một retry storm. Breaker cắt số lời gọi xuống 18 (amp 0,261) vì sau 5 lỗi liên tiếp nó ngắt nhanh, nhưng chưa có chỗ để đi.
- **Fallback.** Khi breaker mở, request đi thẳng sang `fallback-small`: success 1,0, `fallback_share` 1,0, p95 182,8 ms. Model nhỏ có TTFT nền thấp hơn (0,05 s so với 0,12 s). Amp 1,304 vì mỗi lời gọi tới fallback đã tính 1, cộng thêm vài lời gọi tới `main-large` lúc breaker chưa mở và các probe half-open mỗi 2 s.

Cả `errors` và `outage` đạt success ≥ 0,97 / 0,95 và amp ≤ 1,6.

**B2.** Status được retry và lý do:

- **Retry:** `503` (overloaded), `502` (stream hỏng hoặc không có token), `500`. Đây là lỗi tạm thời phía server: cùng một request gửi lại sau vài chục ms có xác suất thành công cao. Request chat ở đây idempotent (không có side effect), nên gửi lại là an toàn. Có retry `429`, nhưng chỉ sau `retry-after` (xem B3).
- **Không retry trên cùng model:** `504`, là timeout của chính gateway. Lời gọi đó đã tốn `request_timeout_s`, chờ thêm một lần nữa thì TTFT gấp đôi. Gateway chuyển thẳng sang fallback vì vòng lặp trong `vlab/gateway.py` `break` sang model kế tiếp.
- **Không retry 4xx khác** (`400` request sai hoặc model không tồn tại, `401`/`403` key sai, `404`, `413`): đó là lỗi xác định. Gửi lại 1 hay 3 lần vẫn nhận đúng câu trả lời ấy. Retry chỉ gây hại: amp tăng ×3 vô ích, TTFT của request lỗi kéo dài thêm vài trăm ms trước khi client biết lỗi, và log/metric bị nhân bản. Riêng 401 lặp lại còn trông như dò key, có thể khiến provider khoá key của cả tenant.
- **Backoff:** `U(0, min(0,4 s, 0,05·2^(n−1)))` (full jitter, AWS). Retry không đồng loạt nên không tạo đợt tải dồn vào provider đang yếu. Trần 0,4 s giữ được 2 lần retry trong khoảng 0,15 s ở trường hợp xấu nhất, vẫn dư nhiều so với 800 ms.

**B3.** Đánh đổi `retry-after` với TTFT ở `ratelimit`:

- **Có** chờ `retry-after` (bản nộp): success tăng từ 0,8519 lên **0,9506**, nhưng p95 TTFT tăng từ 196,1 ms lên **2371,3 ms**, amp từ 1,074 lên 1,432. `good_rate` còn *giảm* từ 0,8519 xuống 0,8025 (`results/chaos.json` so với `results/b3-no429/chaos.json`). Request được cứu thì trễ ≥ 1 s (`retry-after` ≥ 1 s), nên chỉ được tính "thành công" chứ không "tốt". Ngoài ra lần retry tiêu token ITPM mà request mới lẽ ra dùng, nên một số request mới lại bị 429. Tổng ngân sách 15k token/phút không đổi; retry chỉ dời ai được phục vụ chứ không tạo thêm capacity. Fallback không giúp được vì bucket ITPM tính theo key: `fallback_share` chỉ 0,0519.
- **Lựa chọn của tôi:** vẫn retry 429 theo `retry-after`, có trần 2 s (`retry_after_cap_s`) và tối đa 2 lần. Lý do: SLO availability là cam kết tính bằng budget (Phần A). Với agent CSKH, câu trả lời đến sau 2 s vẫn tốt hơn một lỗi, mà lỗi thì người dùng sẽ bấm gửi lại, cũng tiêu ITPM y như vậy. Cái giá (p95 vượt SLO) là có thật và tôi nêu rõ ở đây. Cách sửa đúng gốc là capacity (xin tăng ITPM hoặc thêm key, xem D3) chứ không phải retry. Nếu tenant tương tác nhạy với độ trễ hơn với lỗi, đặt `retry_429=False` sẽ cho p95 196 ms và good_rate cao hơn. Ở production, tôi sẽ để tenant `batch` retry còn tenant tương tác fail fast.

## Phần C: Công bằng giữa tenant và load shedding

**C1.** Cách chọn `tenant_rate_per_s`, `tenant_burst`:

- **Capacity:** `main-large` có 6 slot. Thời gian giữ slot ≈ TTFT nền 0,12 s + 31 × 8,8 ms TPOT ≈ 0,39 s, nên trần ≈ 6 / 0,39 ≈ **15 req/s** (khớp D2).
- **`tenant_rate_per_s = 10`:** đủ cho tenant hợp lệ đông nhất. `shop` ở baseline gửi 137 request trong 15 s (≈ 9,1 req/s thực tế với Poisson), và với cấu hình này không bị từ chối request nào (`results/baseline.json`, 137 × `200`). Mức này nhỏ hơn capacity nên một tenant một mình không chiếm hết slot. Không chọn capacity/số tenant (≈ 4–5 req/s) vì như thế sẽ chặn chính `shop` ở baseline và chaos (8 req/s). Tổng hạn mức các tenant (4 × 10) vượt capacity, tức là overbooking có chủ ý; lớp shedding (C2) chặn phần dư.
- **`tenant_burst = 12`:** khoảng 1,2 s tải ở mức `rate`, đủ hấp thụ các cụm Poisson của `shop`. Burst lớn hơn cho tenant ồn xả một cục lúc bắt đầu, lấp đầy hàng đợi và làm `shop` bị shed oan. Burst 12 ≈ 2 lượt đầy 6 slot.
- **Kết quả** (`results/fairness.json`): `noisy` (30 req/s) bị bucket trả 194 × `429 tenant_rate_limit`. Phần lọt qua bị shed 22 lần, và 89 request được phục vụ (≈ 8,9 req/s, ≤ rate 10).

**C2.** 503 sớm so với xếp hàng, số `shop`/`noisy` trước và sau:

| | `shop` good_rate | `shop` p95 TTFT | `noisy` good_rate | `noisy` status | toàn bộ good |
|---|---|---|---|---|---|
| starter (`results/before/fairness.json`) | 0,1111 | 9945,3 ms | 0,0426 | 259 × 200, 18 × 504, 28 × 429 | 0,0499 (≈ 17 request tốt) |
| bản nộp (`results/fairness.json`) | **0,9444** | **381,3 ms** | 0,2918 | 89 × 200, 22 × 503, 194 × 429 | 0,3607 (123 request tốt) |

Cơ chế: provider xếp hàng FIFO trước 6 slot. Với starter, 35 req/s đổ vào nơi chỉ phục vụ được khoảng 15 req/s, nên hàng đợi dài thêm khoảng 20 request mỗi giây. Mỗi vị trí trong hàng thêm khoảng 0,39/6 ≈ 65 ms vào TTFT của mọi người phía sau, vì vậy sau vài giây TTFT lên ~10 s và chạm timeout 10 s (504). Gần như *mọi* request đều thành công nhưng vô dụng: 293 × `200` mà chỉ 0,0499 đạt SLO. Xếp hàng biến quá tải thành trễ cho tất cả.

Trả 503 hoặc 429 ngay (trong log, `total_ms` = 0,1 ms) giữ hàng đợi gần 0. Request được nhận thì đạt SLO (p95 toàn bộ 388 ms), còn client bị từ chối biết ngay để backoff hoặc chuyển sang đường khác, thay vì giữ kết nối 10 s rồi vẫn trượt. Số request *tốt* tăng từ khoảng 17 lên 123 (×7) dù số `200` giảm từ 293 xuống 123. Goodput mới là thứ cần giữ, không phải throughput.

`should_shed` có hai tầng:
- Trần cứng `max_inflight = 12` cho mọi tenant, hạ xuống 9 khi p95 gần đây > 600 ms.
- Tenant "nặng", tức vừa bị chính bucket của nó từ chối trong 2 s qua, chỉ được giữ tối đa `heavy_max_inflight = 6` (bằng số slot). Tenant ồn được dùng đầy slot nhưng không bao giờ tạo được hàng đợi trước `shop`. Tín hiệu "nặng" truyền từ `TokenBucket.allow()` sang `should_shed()` qua `threading.local`, vì gateway gọi hai hook liên tiếp trên cùng luồng xử lý request.

`shop` chỉ bị shed 2 request (thời điểm `noisy` xả burst lúc đầu, trước khi bucket đánh dấu nó là "nặng").

**C3.** Token bucket khi có nhiều replica và bản production:

- **Ba replica gateway, mỗi replica một bucket trong bộ nhớ:** hạn mức thực tế thành 3 × 10 = 30 req/s và burst 36 cho mỗi tenant. Load balancer round-robin thì tenant ồn lấy đủ gấp 3. Nếu sticky hoặc lệch tải thì một replica từ chối oan trong khi replica khác còn dư. Bucket còn mất trạng thái mỗi lần deploy hay restart. Chia `rate/3` cho mỗi replica chỉ đúng khi tải chia đều, và sai ngay khi một replica chết.
- **Production cần:**
  1. Bucket tập trung trong Redis, mỗi lần `allow` là một script Lua nguyên tử (đọc `tokens, ts` → refill → trừ → ghi, kèm `PEXPIRE`). Không dùng GET rồi SET riêng vì hai replica sẽ cùng đọc thấy một token còn lại.
  2. Giới hạn theo **token** chứ không theo request. Provider tính ITPM/OTPM, và một request 4k token đắt gấp 50 lần một request 72 token như trong lab. Trừ `input_tokens` ước lượng lúc nhận request, điều chỉnh theo `gen_ai.usage.output_tokens` thực tế khi stream xong.
  3. Hạn mức theo hợp đồng từng tenant (`bank` khác `batch`), cộng một quota toàn cục khớp ITPM của provider key.
  4. Fail-open có kiểm soát khi Redis chậm: rơi về bucket cục bộ `rate/N` thay vì chặn hết.
  5. Trả header `retry-after` và `x-ratelimit-remaining` cho client.

## Phần D: Capacity, đầu gối, Little's law

**D1.** Đầu gối trước và sau, goodput theo offered (`results/before/ramp.csv` so với `results/ramp.csv`):

| offered (req/s) | 4 | 8 | 12 | 16 | 20 | 24 | 28 |
|---|---|---|---|---|---|---|---|
| starter goodput | 3,5 | 6,33 | **11,83** | 11,0 | 4,17 | 6,5 | 3,17 |
| starter p95 TTFT (ms) | 168 | 203 | 420 | 2224 | 1957 | 3485 | 5798 |
| bản nộp goodput | 3,5 | 6,33 | 11,83 | **16,17** | 16,17 | 16,0 | **16,33** |
| bản nộp p95 TTFT (ms) | 157 | 206 | 408 | 474 | 520 | 516 | 518 |

- **Starter:** đầu gối ở **12–16 req/s** (`first_step_below_slo_rps = 16`, `max_goodput_rps = 11.83`). Qua đầu gối, goodput *sụp* xuống 3,17 ở 28 req/s vì hàng đợi không giới hạn làm mọi request trễ.
- **Bản nộp:** `first_step_below_slo_rps` vẫn là 16, vì từ đó gateway bắt đầu từ chối phần vượt capacity nên good_rate < 0,99. Nhưng goodput giữ **phẳng ở 16–16,33 req/s** tới 28 req/s (`max_goodput_rps = 16.33`; ở 28 req/s đạt 16,33, bằng 100% max). p95 TTFT không vượt 520 ms.
- **Ý nghĩa:** đầu gối của *provider* không đổi, vì policy không thêm slot nào. Shedding biến vách đá thành bình nguyên. Phần vượt capacity nhận 503 hoặc 429 tức thì thay vì kéo cả hệ thống trượt SLO.

**D2.** Kiểm Little's law:

- **Thời gian phục vụ W:** mỗi request giữ một slot khoảng TTFT nền + 31 × TPOT ≈ 0,12 s + 31 × 8,8 ms ≈ 0,39 s. Ở baseline gateway đo `total_ms` trung bình 412,6 ms (`results/baseline.requests.jsonl`), cao hơn một chút vì có thêm overhead HTTP.
- **Thông lượng tối đa lý thuyết:** λ_max = L / W = 6 slot / 0,39–0,41 s ≈ **14,5–15,3 req/s**.
- **So với đo được:** `max_goodput_rps = 16.33` (`results/ramp_meta.json`), cao hơn 7–12%. Nguyên nhân là harness chia số request tốt cho 6 s cửa sổ phát tải, trong khi các request đến gần cuối vẫn được phục vụ thêm khoảng 0,4–0,5 s sau đó. 98 request tốt ở bậc 28 (`ok = 98`) chia cho khoảng 6,4 s thực tế ≈ 15,3 req/s, khớp lý thuyết.
- **Kiểm ngược ở bậc 28:** λ_vào ≈ 16,3 req/s, W ≈ 0,41 s, nên L ≈ 6,7 request đang trong hệ thống. Nghĩa là 6 slot luôn bận cộng một hàng đợi trung bình chưa tới 1 request. Đó chính là điều `max_inflight` và `heavy_max_inflight` nhắm tới. Starter cho cùng λ = 28 thì L tăng không giới hạn; theo Little, W = L/λ tăng theo, và TTFT p95 lên 5,8 s.

**D3.** Số replica cho 60 req/s và giả định:

- **Giả định:** request giống trong lab (72 token vào, 32 token ra), không có chaos, load balancer chia đều, mục tiêu TTFT p95 ≤ 800 ms. Mỗi replica provider chỉ chạy ở khoảng 80% capacity (≈ 12 req/s), vì ở bậc 12 req/s p95 là 408 ms và good_rate 1,0, còn từ 16 req/s phải bắt đầu từ chối.
- **Provider (`main-large`, 6 slot):** 60 / 12 = **5 replica** (30 slot). Thêm 1 cho N+1, để mất một replica vẫn còn 5 × 15 = 75 req/s ≥ 60. Tổng **6 replica**. Kiểm bằng Little: L = 60 × 0,41 ≈ 25 slot bận trên 36 slot có sẵn, khoảng 68% sử dụng.
- **Gateway:** L = 60 × 0,41 ≈ 25 request đồng thời. Với `max_inflight = 12` mỗi replica thì cần ≥ 3 replica. Lấy **4** (N+1), và đặt `max_inflight` của mỗi replica theo số slot phía sau nó chia cho số gateway. Một gateway trong lab đã nhận 28 req/s offered mà p95 vẫn ≤ 520 ms, nên gateway không phải nút cổ chai.
- **Quota:** 60 req/s × 72 token × 60 s ≈ 259 200 input token/phút, vượt xa ITPM 60 000 mỗi key. Cần ≥ 5 key hoặc xin hạn mức ITPM ≥ 300k. Nếu không, hệ thống sẽ gặp đúng kịch bản `ratelimit` dù số replica đủ.
- **Fallback:** `fallback-small` (12 slot, khoảng 0,17 s mỗi request, ≈ 70 req/s mỗi replica) nên có ít nhất 1 replica luôn sẵn sàng để đỡ khi `main-large` sập.

## Phần E: Cảnh báo, runbook, postmortem

**E1.** Ngưỡng và % budget mỗi rule (`submission/alerts.json`). Budget = 1% request trong 30 ngày (720 h). Burn rate b duy trì trong cửa sổ W tiêu b × W / 720 h phần budget.

| Rule | severity | dài / ngắn | burn | % budget tiêu trong cửa sổ dài | Hết budget sau | Kết quả (`results/alerts.json`) |
|---|---|---|---|---|---|---|
| `page-fast` | page | 60 / 5 phút | 14,4 | 14,4 × 1 h / 720 h = **2%** | 50 h | `fast_burn` page sau **34 phút** |
| `page-slow` | page | 360 / 30 phút | 6 | 6 × 6 h / 720 h = **5%** | 5 ngày | `slow_burn` page sau **273 phút** |
| `ticket-chronic` | ticket | 4320 / 360 phút | 1 | 1 × 72 h / 720 h = **10%** | 30 ngày | `chronic` ticket sau **2200 phút**, không page |

`summary`: `fast_burn_paged`, `slow_burn_paged`, `chronic_ticketed` đều true; `chronic_paged`, `blip_paged` đều false; `noise_pages = 0`.

Cơ chế:
- **Cửa sổ ngắn** bằng 1/12 cửa sổ dài, để rule tắt nhanh khi sự cố đã hết thay vì kêu tiếp cả giờ do dư âm của cửa sổ dài.
- **Thời gian phát hiện khớp lý thuyết.** `fast_burn` có lỗi 25%, tức burn 25, nên cửa sổ 1 h cần 14,4/25 × 60 ≈ 35 phút để vượt ngưỡng (đo được 34). `slow_burn` có lỗi 8%, burn 8: cần 6/8 × 360 = 270 phút (đo được 273). `chronic` có lỗi 2%, burn 2 (cộng nền 0,1%): cửa sổ 3 ngày cần khoảng 36 h.
- **Vì sao `blip` không page:** lỗi 30% (burn 30) chỉ 3 phút, nên trung bình cửa sổ 1 h chỉ 30 × 3/60 ≈ 1,5 < 14,4. Nó tiêu 0,29% budget, không đáng đánh thức ai.
- **Vì sao 6 spike 1 phút lỗi 5% không gây nhiễu:** burn 5 trong 1 phút không đẩy được cửa sổ dài nào vượt ngưỡng.
- **Vì sao `chronic` không page:** burn 2 thấp hơn cả 6 lẫn 14,4. Nó vẫn tiêu nhiều nhất (19,13% budget) nhưng không cần ai dậy lúc 3 giờ sáng; một ticket để sửa trong giờ hành chính là đúng.

**E2.** Runbook cảnh báo `page-fast` (burn > 14,4 ở cả 1 h và 5 phút):

1. **Triệu chứng và ý nghĩa.** Tỉ lệ lỗi ≥ 14,4% (≈ 14,4 × 1%) trong cả giờ qua và 5 phút qua. Nếu kéo dài, budget 30 ngày hết trong khoảng 50 h; mỗi giờ mất ≥ 2% budget. Acknowledge trong 5 phút.
2. **Xác định phạm vi (≤ 5 phút).** Lọc log JSON của gateway (`*.requests.jsonl`, hoặc log tập trung) trong 15 phút gần nhất:
   - đếm theo `status` và `reason`:
     - `provider_503`/`provider_502` là provider lỗi;
     - `provider_429` là hết ITPM;
     - `breaker_open` là breaker đang ngắt;
     - `shed` là quá tải ở gateway;
     - `tenant_rate_limit` là tenant vượt hạn mức;
   - đếm theo `tenant`, để biết một tenant hay tất cả bị ảnh hưởng;
   - đếm theo `model` và `fallback`, để biết fallback có đang gánh không;
   - xem `attempts` (retry có đang khuếch đại tải không) và `ttft_ms` p95.

   Ở trace, lọc span `chat main-large` có `status=ERROR`, rồi group by `http.response.status_code`, `gen_ai.response.model`, `app.tenant`, `app.attempts`. Dashboard cần có: burn rate 5m/1h/6h, success rate theo model, p95 TTFT, inflight, tỉ lệ shed, `provider_calls / requests` (amplification), và `fallback_share`.
3. **Giảm thiểu, theo thứ tự (làm bước rẻ và dễ đảo ngược trước):**
   1. **Provider 5xx trên `main-large`:** kiểm tra `fallback_model` đã bật và breaker đã mở (`reason=breaker_open`, `fallback=true` tăng). Nếu chưa, bật fallback hoặc hạ `breaker_failure_threshold`. Kiểm tra status page của provider.
   2. **Amplification > 1,6:** giảm `max_attempts` xuống 2 và kiểm tra backoff có jitter, để retry không đè thêm lên provider đang yếu.
   3. **`provider_429`:** xem ITPM của key nào cạn. Siết `tenant_rate_per_s` của tenant tiêu nhiều token nhất, tạm chuyển `batch` sang key hoặc khung giờ khác, xin tăng quota.
   4. **`shed` tăng cùng một tenant chiếm phần lớn request:** siết bucket của tenant đó (rate hoặc burst) và báo cho chủ tenant.
   5. **`shed` tăng đều mọi tenant (tải thật vượt capacity):** scale out provider và gateway theo D3. Tạm hạ `max_tokens` để giảm thời gian giữ slot.
   6. **Lỗi bắt đầu ngay sau một lần deploy hoặc đổi cấu hình** (`policy.py`, `alerts.json`, phiên bản model): rollback trước, điều tra sau.
4. **Escalate.** Sau 15 phút giảm thiểu mà burn 5 phút vẫn > 14,4, hoặc budget đã tiêu trong sự cố > 5%: gọi incident commander và on-call của team provider/platform. Mở ticket với vendor nếu lỗi nằm ở provider. Nếu tenant `bank` (khách có SLA) bị ảnh hưởng, báo account owner để thông báo khách.
5. **Đóng.** Cảnh báo tự tắt khi burn 5 phút < 14,4. Chỉ đóng incident khi burn 5 phút < 1 liên tục 30 phút, fallback đã được trả về `main-large` (breaker closed, `fallback_share` về khoảng 0), và đã ghi lại timeline cùng % budget đã tiêu. Sự cố tiêu ≥ 2% budget thì phải có postmortem.

**E3.** Postmortem sự cố `fast_burn` (không đổ lỗi, ≤ 1 trang):

> **Tóm tắt.** Ngày 6 của chu kỳ 30 ngày (phút 7800, 10:00–11:00, giờ cao điểm khoảng 300 req/phút), khoảng 25% request chat của agent CSKH trả lỗi trong 60 phút. Cảnh báo `page-fast` page on-call sau 34 phút. Sự cố tự hết khi provider phục hồi lúc 11:00.
>
> **Tác động.** 25% request lỗi trong 60 phút ở cả ba tenant, tương đương **4,66% error budget 30 ngày** (`results/alerts.json`, `fast_burn.budget_consumed = 0.0466`). Chưa vi phạm SLO 30 ngày, nhưng một sự cố tiêu gần 1/20 budget.
>
> **Timeline (thời gian mô phỏng).**
> - 10:00: tỉ lệ lỗi nhảy từ khoảng 0,1% lên khoảng 25%.
> - 10:05: burn 5 phút đã > 14,4, nhưng cửa sổ 1 h chưa đủ, nên chưa page. Đây là thiết kế chống nhiễu.
> - 10:34: `page-fast` bắn và on-call acknowledge.
> - 10:40: theo runbook, log cho thấy `reason=provider_503` chiếm đa số, trải đều mọi tenant, `fallback_share` thấp.
> - 11:00: lỗi về nền.
> - 11:05: cảnh báo tắt nhờ cửa sổ 5 phút.
>
> **Nguyên nhân gốc (giả định).** Provider `main-large` lỗi một phần (25% trả 503). Lỗi không đủ dồn dập để 5 lần liên tiếp mở breaker, nên gateway không chuyển hẳn sang fallback. Với `max_attempts = 3`, đa số request được retry cứu, nhưng những request mà lần thử cuối vẫn lỗi lại không được thử `fallback-small`, vì cấu hình fallback lúc đó chưa bật trên môi trường production. Đây là khoảng trống của quy trình triển khai cấu hình, không phải lỗi của một cá nhân.
>
> **Điều làm tốt.** Cảnh báo nhiều cửa sổ bắt đúng sự cố mà không page nhầm `blip` (`noise_pages = 0`). Runbook giúp xác định ngay rằng lỗi nằm ở provider chứ không ở tenant hay quá tải. Retry có jitter không làm amplification vượt mức (≈ 1,3).
>
> **Cần cải thiện.**
> - Phát hiện mất 34 phút vì burn 25 chỉ vượt 14,4 ở cửa sổ 1 h sau khoảng 35 phút. Cần thêm một rule page nhanh hơn cho lỗi rất cao (ví dụ 5 phút / 1 phút, burn ≥ 30) và kiểm nó với `make burn` để giữ `noise_pages = 0`.
> - Fallback phải bật mặc định và được kiểm tra bằng chaos test trong CI.
> - Dashboard chưa có `fallback_share` và amplification.
>
> **Action items.**
> 1. Bật `fallback_model` mặc định và thêm `lab.py chaos` vào CI chặn merge (chủ: platform team, 1 tuần).
> 2. Thử rule page 5m/1m burn 30 trên replay 30 ngày (chủ: SRE on-call rotation, 2 tuần).
> 3. Thêm panel `fallback_share`, amplification và burn rate vào dashboard (chủ: observability team, 1 tuần).
> 4. Liên hệ vendor để lấy RCA phía provider và thoả thuận thông báo sự cố (chủ: vendor manager, 2 tuần).

## Ghi chú dùng AI

Bài này được làm với **Claude Code (model Claude Opus 5.5)**, theo yêu cầu của tôi là hoàn thành toàn bộ bài:

- **AI viết:** `submission/policy.py` (retry/backoff, circuit breaker, token bucket, shedding ưu tiên chặn tenant nặng), `submission/alerts.json`, và bản nháp toàn bộ báo cáo này.
- **AI chạy thử nghiệm:** chạy nhiều lượt tinh chỉnh tham số (`tenant_burst`, `max_inflight`, timeout ngắn để chuyển sang fallback; cách cuối bị loại vì làm kết quả tệ hơn) trong thư mục tạm.
- **Cách sinh các bước B1:** script sinh biến thể trong `results/b1-retry/`, `results/b2-breaker/`, `results/b3-no429/` (`policy_variant.py` = `policy.py` cộng vài dòng ghi đè `CONFIG`), chạy bằng `lab.py chaos --policy ... --out ...`.

Cách kiểm tra:
- Mọi con số trong báo cáo được trích bằng script đọc trực tiếp `results/*.json`, `*.csv`, `*.jsonl`; không có số nào gõ tay từ trí nhớ.
- p95 ở A2 được tính lại độc lập từ `baseline.requests.jsonl`.
- Các ngưỡng % budget ở E1 được tính lại bằng tay.
- Policy không đọc tên kịch bản, `sys.argv`, biến môi trường hay tệp trong `results/`; chỉ phản ứng theo tín hiệu gateway truyền vào.
- Tệp frozen không bị sửa (`py -m labkit`).

Không đưa key hay token nào vào prompt.
