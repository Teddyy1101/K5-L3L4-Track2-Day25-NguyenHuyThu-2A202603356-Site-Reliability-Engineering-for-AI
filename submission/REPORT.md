# Báo cáo Day 25: SRE cho dịch vụ LLM

Họ tên: Nguyễn Huy Thứ 
MSSV: 2A202603356 
Máy đo (CPU, số lõi, OS, Python): Intel Core i5-11400H @ 2.70 GHz, 6 lõi / 12 luồng, Windows 11 (10.0.26100), Python 3.14.10 (AMD64)

Mọi số liệu dẫn kèm đường dẫn tệp trong `results/` (lượt `py lab.py all` cuối, seed 25).

## Phần A: SLI, SLO và baseline

**A1.** SLI đã chọn:

- **Availability** = request `200` / request hợp lệ, cửa sổ 30 ngày, mục tiêu 99%. Không tính `401` (lỗi client). Có tính `shed` và `5xx`.
- **Latency** = tỉ lệ request thành công có TTFT ≤ 800 ms, mục tiêu p95. TTFT đo từ lúc gateway nhận request, nên gồm cả xếp hàng, retry và backoff.
- `submission/slo.json` giữ nguyên 800 ms / 0,99.
- **TPOT** theo dõi riêng: p50 8,8 ms, p95 9,06 ms (`results/baseline.json`).

Không gộp TTFT và TPOT vì hai số do hai cơ chế khác nhau quyết định:

1. **TTFT** = hàng đợi decode slot + prefill + retry. Nó bùng lên khi quá tải (Phần D).
2. **TPOT** là tốc độ decode, gần như hằng số (8,8–9,1 ms ở mọi kịch bản).
3. **Người dùng chat cảm nhận chủ yếu qua TTFT.** Baseline TTFT p50 là 137,3 ms, trong khi `total_ms` trung bình 412,6 ms thì phụ thuộc `max_tokens`.
4. **Cách sửa khác nhau.** TTFT xấu thì xử lý bằng shedding, quota hoặc thêm slot. TPOT xấu thì đổi model hoặc phần cứng.

**A2.** p95 tự tính và so với `results/baseline.json`:

- **Cách tính:** đọc `results/baseline.requests.jsonl` (137 request, cả 137 đều `200`), sắp xếp `ttft_ms`, lấy `sorted[int(0,95·137)] = sorted[130]` theo nearest-rank, giống `pct()` của harness.
- **Kết quả:** **205,8 ms**, khớp `ttft_ms.p95`. p50 (137,3) và p99 (252,1) cũng khớp.
- **Với nội suy tuyến tính** (`statistics.quantiles`, inclusive): 192,68 ms. Lệch là do phương pháp: với n = 137, phía trên p95 chỉ còn 7 mẫu, nên đuôi rất nhạy với cách chọn chỉ số. Vì vậy cần ghi kèm n và phương pháp.
- **Span** trong `results/baseline.spans.jsonl` dùng GenAI semconv v0.1.0: `gen_ai.operation.name=chat`, `gen_ai.usage.input_tokens=72`, `gen_ai.usage.output_tokens=32`.

**A3.** Error budget 30 ngày:

- **Theo thời gian:** (1 − 0,99) × 43 200 phút = **432 phút**.
- **Theo request:** ở 300 req/phút có 12 960 000 request mỗi 30 ngày, nên budget là 1% = **129 600 request lỗi**.

## Phần B: Resilience dưới chaos

**B1.** Mỗi ô ghi success / p95 TTFT (ms) / amplification. Mỗi dòng bật thêm một hook. Biến thể của mỗi dòng là `policy.py` cộng các dòng ghi đè `CONFIG`, lưu ở `results/<thư mục>/policy_variant.py`.

| Thay đổi | errors | outage | ratelimit |
|---|---|---|---|
| starter (`results/before/chaos.json`) | 0,7681 / 175,6 / 1,00 | 0,0 / – / 1,00 | 0,8519 / 254,9 / 1,00 |
| + retry: `is_retryable` + `backoff_delay` (full jitter, `retry-after`), `max_attempts=3` (`results/b1-retry/`) | 1,0 / 235,7 / 1,29 | 0,0 / – / **3,00** | 0,9136 / 1256,8 / 1,309 |
| + `CircuitBreaker` 5 lỗi / 2 s / 1 probe (`results/b2-breaker/`) | 1,0 / 238,2 / 1,29 | 0,0 / – / 0,261 | 0,9136 / 2179,1 / 1,235 |
| + fallback `fallback-small`, bản nộp (`results/chaos.json`) | **1,0 / 227,2 / 1,29** | **1,0 / 182,8 / 1,304** | 0,9506 / 2371,3 / 1,432 |
| bản nộp, không retry 429 (`results/b3-no429/`) | 1,0 / 215,3 / 1,29 | 1,0 / 178,6 / 1,304 | 0,8519 / 196,1 / 1,074 |

Cơ chế từng bước:

- **Retry.** Lỗi 503 với xác suất 20%, độc lập, nên 3 lần đều hỏng chỉ có xác suất 0,2³ = 0,8%. Kết quả: 89 lời gọi cho 69 request, amp 1,29.
- **Retry khi model chết hẳn:** chỉ nhân tải. amp 3,0 mà success vẫn bằng 0, đúng hình mẫu retry storm.
- **Breaker.** Sau 5 lỗi liên tiếp nó ngắt nhanh, số lời gọi còn 18 (amp 0,261), nhưng chưa có chỗ để chuyển sang.
- **Fallback.** Khi breaker mở, request đi thẳng sang model nhỏ: success 1,0, `fallback_share` 1,0. Amp 1,304 vì có vài lời gọi tới `main-large` trước khi breaker mở và các probe half-open mỗi 2 s.

**B2.** Status được retry:

- **Retry:** `503`, `502`, `500`. Đây là lỗi tạm thời phía server, và request chat không có side effect nên gửi lại là an toàn. Có retry `429`, nhưng chỉ sau `retry-after`.
- **Không retry `504`** (timeout của chính gateway) trên cùng model: lời gọi đó đã tốn `request_timeout_s`, chờ thêm thì TTFT gấp đôi. Gateway chuyển thẳng sang fallback.
- **Không retry các 4xx khác** (`400`, `401`, `403`, `404`, `413`): đó là lỗi xác định, gửi lại vẫn nhận đúng câu trả lời ấy. Retry chỉ nhân tải ×3, kéo dài thời gian trước khi client biết mình sai, và nhân bản log. Với 401, retry lặp lại còn trông như dò key, có thể khiến cả key bị khoá.
- **Backoff:** `U(0, min(0,4 s, 0,05·2^(n−1)))`. Retry được trải đều, không dồn vào provider đang yếu, và hai lần retry tốn tối đa khoảng 0,15 s.

**B3.** `ratelimit` (`results/chaos.json` so với `results/b3-no429/chaos.json`):

- **Chờ `retry-after`:** success tăng từ 0,8519 lên **0,9506**, nhưng p95 TTFT tăng từ 196,1 lên **2371,3 ms**, amp từ 1,074 lên 1,432.
- **`good_rate` lại giảm** từ 0,8519 xuống 0,8025. Request được cứu thì trễ ≥ 1 s. Lần retry còn tiêu token ITPM mà request mới lẽ ra dùng, vì ngân sách 15k token/phút là cố định: retry dời ai được phục vụ chứ không tạo thêm capacity.
- **Fallback không giúp được** vì ITPM tính theo key (`fallback_share` chỉ 0,0519).
- **Lựa chọn:** vẫn retry 429, nhưng chờ tối đa 2 s (`retry_after_cap_s`) và tối đa 2 lần. Với agent CSKH, câu trả lời đến sau 2 s vẫn tốt hơn một lỗi khiến người dùng tự bấm gửi lại, cũng tốn ITPM như vậy. Cái giá là p95 vượt SLO. Cách sửa gốc là xin thêm quota (D3).
- **Nếu tenant cần độ trễ hơn tính sẵn sàng:** đặt `retry_429=False` (p95 196 ms). Ở production, `batch` nên retry còn tenant tương tác nên fail fast.

## Phần C: Công bằng giữa tenant và load shedding

**C1.** Cách chọn `tenant_rate_per_s`, `tenant_burst`:

- **Capacity:** `main-large` có 6 slot. Mỗi request giữ slot khoảng 0,12 + 31 × 0,0088 ≈ 0,39 s, nên trần ≈ **15 req/s**.
- **`tenant_rate_per_s = 10`:** đủ cho tenant hợp lệ đông nhất. `shop` ở baseline gửi 137 request trong 15 s (≈ 9,1 req/s) và không bị từ chối request nào (`results/baseline.json`). Mức này vẫn nhỏ hơn capacity, nên một tenant một mình không chiếm hết slot.
- **Không chọn capacity/số tenant (≈ 5 req/s)** vì sẽ chặn chính `shop` (8 req/s). Tổng hạn mức các tenant vượt capacity là overbooking có chủ ý; lớp shedding chặn phần dư.
- **`tenant_burst = 12`:** khoảng 1,2 s tải, đủ hấp thụ các cụm Poisson. Burst lớn hơn cho tenant ồn xả một cục lúc đầu và làm `shop` bị shed oan.
- **Kết quả** (`results/fairness.json`): `noisy` bị bucket trả 194 × `429` và được phục vụ 89 request (≈ 8,9 req/s).

**C2.** 503 sớm so với xếp hàng:

| | `shop` good / p95 | `noisy` good | `noisy` status | toàn bộ good |
|---|---|---|---|---|
| starter (`results/before/fairness.json`) | 0,1111 / 9945,3 ms | 0,0426 | 259 × 200, 18 × 504, 28 × 429 | 0,0499 (≈ 17 request) |
| bản nộp (`results/fairness.json`) | **0,9444 / 381,3 ms** | 0,2918 | 89 × 200, 22 × 503, 194 × 429 | 0,3607 (123 request) |

**Vì sao starter gần như vô dụng.** Provider xếp hàng FIFO trước 6 slot. 35 req/s đổ vào chỗ chỉ phục vụ được khoảng 15 req/s, nên hàng đợi dài thêm khoảng 20 request mỗi giây. Mỗi vị trí trong hàng thêm khoảng 65 ms vào TTFT của mọi người phía sau. Sau vài giây TTFT lên khoảng 10 s và chạm timeout (504). Có 293 request `200` mà chỉ 5% đạt SLO.

**Vì sao trả lỗi ngay tốt hơn.** Trả 503 hoặc 429 ngay (trong log, `total_ms` = 0,1 ms) giữ hàng đợi gần 0, nên request được nhận đều đạt SLO (p95 toàn bộ 388,2 ms). Client bị từ chối biết ngay để backoff. Số request *tốt* tăng ×7 (từ 17 lên 123) dù số `200` giảm.

**`should_shed` có hai tầng:**
- **Trần cứng:** `max_inflight = 12` cho mọi tenant, hạ xuống 9 khi p95 gần đây > 600 ms.
- **Tenant "nặng"** (vừa bị chính bucket của nó từ chối trong 2 s qua) chỉ được giữ tối đa 6 request đang chạy, bằng số slot. Tenant ồn được dùng đầy slot nhưng không tạo được hàng đợi trước `shop`. Tín hiệu "nặng" truyền từ `TokenBucket.allow()` sang `should_shed()` qua `threading.local`, vì gateway gọi hai hook liên tiếp trên cùng luồng.

`shop` chỉ bị shed 2 request, lúc `noisy` xả burst đầu tiên.

**C3.** Token bucket khi chạy nhiều replica:

- **Bucket trong bộ nhớ trên 3 replica gateway:** hạn mức thực thành 3 × 10 req/s, burst 36. Load balancer lệch tải thì replica này từ chối oan trong khi replica kia còn dư. Bucket cũng mất trạng thái mỗi lần deploy.
- **Bản production cần:**
  1. Bucket trong Redis, mỗi lần `allow` là một script Lua nguyên tử (refill + trừ + `PEXPIRE` trong một lệnh). Không dùng GET rồi SET riêng vì sẽ race.
  2. Giới hạn theo **token** (ITPM/OTPM) thay vì theo request: trừ token đầu vào khi nhận request, rồi điều chỉnh theo `gen_ai.usage.output_tokens` khi stream xong.
  3. Hạn mức theo hợp đồng của từng tenant, cộng một quota toàn cục khớp ITPM của key.
  4. Khi Redis lỗi, rơi về bucket cục bộ `rate/N` thay vì chặn hết.
  5. Trả `retry-after` cho client.

## Phần D: Capacity, đầu gối, Little's law

**D1.** Goodput (req/s) và p95 TTFT (ms) theo tải offered (`results/before/ramp.csv` so với `results/ramp.csv`):

| offered | 4 | 8 | 12 | 16 | 20 | 24 | 28 |
|---|---|---|---|---|---|---|---|
| starter goodput / p95 | 3,5 / 168 | 6,33 / 203 | **11,83** / 420 | 11,0 / 2224 | 4,17 / 1957 | 6,5 / 3485 | 3,17 / 5798 |
| bản nộp goodput / p95 | 3,5 / 157 | 6,33 / 206 | 11,83 / 408 | **16,17** / 474 | 16,17 / 520 | 16,0 / 516 | **16,33** / 518 |

- **Starter:** đầu gối ở 12–16 req/s (`first_step_below_slo_rps = 16`, `max_goodput_rps = 11.83`). Sau đó goodput *sụp* xuống 3,17 vì hàng đợi không giới hạn.
- **Bản nộp:** đầu gối vẫn là 16 vì từ đó gateway bắt đầu từ chối phần dư, nhưng goodput **phẳng ở khoảng 16 req/s** tới 28 req/s (100% `max_goodput_rps = 16.33`), p95 ≤ 520 ms.
- **Ý nghĩa:** policy không thêm capacity. Nó biến vách đá thành bình nguyên.

**D2.** Kiểm Little's law:

- **Thời gian phục vụ:** W ≈ 0,12 + 31 × 8,8 ms ≈ 0,39 s. `total_ms` trung bình ở baseline là 412,6 ms, cao hơn một chút vì có overhead HTTP.
- **Thông lượng tối đa:** λ_max = 6 slot / W ≈ **14,5–15,3 req/s**.
- **So với đo được:** `max_goodput_rps = 16.33`, cao hơn khoảng 7%. Lý do: harness chia số request tốt (`ok = 98` ở bậc 28) cho 6 s phát tải, trong khi các request đến gần cuối còn được phục vụ thêm khoảng 0,4 s nữa (≈ một W). 98 / 6,4 s ≈ 15,3 req/s, khớp lý thuyết.
- **Ở bậc 28:** L = λ·W ≈ 16,3 × 0,41 ≈ 6,7 request trong hệ thống, tức đầy 6 slot cộng hàng đợi chưa tới 1 request. Đó chính là mục tiêu của `max_inflight` / `heavy_max_inflight`.
- **Với starter:** L tăng không giới hạn, nên W = L/λ tăng theo và p95 lên 5,8 s.

**D3.** Số replica cho 60 req/s:

- **Giả định:** request giống trong lab (72 token vào, 32 token ra), không có chaos, load balancer chia đều. Mỗi replica provider chỉ chạy ở khoảng 80% capacity (≈ 12 req/s), vì bậc 12 req/s có p95 408 ms và good 1,0.
- **Provider `main-large`:** 60 / 12 = 5 replica, cộng 1 cho N+1, tổng **6 replica** (36 slot). Kiểm bằng Little: L = 60 × 0,41 ≈ 25 slot bận, khoảng 68% sử dụng.
- **Gateway:** L ≈ 25 request đồng thời. Với `max_inflight = 12` mỗi replica thì cần ≥ 3; lấy **4** (N+1). Gateway không phải nút cổ chai: một replica đã nhận 28 req/s offered mà p95 vẫn ≤ 520 ms.
- **Quota:** 60 × 72 × 60 ≈ 259k input token/phút, vượt ITPM 60k mỗi key. Cần ≥ 5 key hoặc xin quota ≥ 300k, nếu không sẽ lặp lại đúng kịch bản `ratelimit`.
- **Fallback:** giữ ít nhất 1 replica `fallback-small` (≈ 70 req/s mỗi replica) để đỡ khi `main-large` sập.

## Phần E: Cảnh báo, runbook, postmortem

**E1.** Budget = 1% request trong 720 h. Burn rate b duy trì trong cửa sổ W tiêu b × W / 720 h phần budget. Rule trong `submission/alerts.json`, kết quả trong `results/alerts.json`:

| Rule | severity | dài / ngắn (phút) | burn | % budget trong cửa sổ dài | Kết quả |
|---|---|---|---|---|---|
| `page-fast` | page | 60 / 5 | 14,4 | 14,4 × 1 / 720 = **2%** | `fast_burn` page sau 34 phút |
| `page-slow` | page | 360 / 30 | 6 | 6 × 6 / 720 = **5%** | `slow_burn` page sau 273 phút |
| `ticket-chronic` | ticket | 4320 / 360 | 1 | 1 × 72 / 720 = **10%** | `chronic` ticket sau 2200 phút, không page |

`summary`: page đủ hai sự cố, ticket `chronic`, không page `blip`, `noise_pages = 0`.

Cơ chế:
- **Cửa sổ ngắn** bằng 1/12 cửa sổ dài để rule tắt nhanh khi sự cố hết.
- **Thời gian phát hiện khớp lý thuyết.** `fast_burn` có burn 25, cần 14,4/25 × 60 ≈ 35 phút để vượt ngưỡng (đo được 34). `slow_burn` có burn 8, cần 6/8 × 360 = 270 phút (đo được 273).
- **`blip`** (burn 30 trong 3 phút) chỉ đẩy trung bình cửa sổ 1 h lên khoảng 1,5, và chỉ tiêu 0,29% budget, nên không page.
- **`chronic`** (burn 2) tiêu nhiều nhất (19,13% budget) nhưng không gấp, nên chỉ cần ticket.

**E2.** Runbook `page-fast` (burn > 14,4 ở cả 1 h và 5 phút):

1. **Ý nghĩa.** Lỗi ≥ 14,4% trong cả 1 h lẫn 5 phút qua; mỗi giờ mất ≥ 2% budget, và nếu kéo dài thì hết budget trong khoảng 50 h. Acknowledge trong 5 phút.
2. **Xác định phạm vi (≤ 5 phút).** Lọc log JSON gateway 15 phút gần nhất:
   - group by `status` và `reason`:
     - `provider_503`/`provider_502` là provider lỗi;
     - `provider_429` là hết ITPM;
     - `breaker_open` là breaker đang ngắt;
     - `shed` là quá tải ở gateway;
     - `tenant_rate_limit` là tenant vượt hạn mức;
   - group by `tenant`, `model` và `fallback`;
   - xem `attempts` (retry có khuếch đại tải không) và `ttft_ms`.

   Ở trace, lọc span `status=ERROR` theo `http.response.status_code`, `gen_ai.response.model`, `app.tenant`. Dashboard: burn 5m/1h/6h, success theo model, p95 TTFT, inflight, tỉ lệ shed, amplification, `fallback_share`.
3. **Giảm thiểu (làm bước rẻ và dễ đảo ngược trước):**
   1. **Provider 5xx:** kiểm tra fallback đã bật và breaker đã mở (`fallback=true` tăng). Nếu chưa, bật fallback hoặc hạ `breaker_failure_threshold`.
   2. **Amplification > 1,6:** hạ `max_attempts` xuống 2.
   3. **`provider_429`:** siết bucket tenant tiêu nhiều token nhất, dời `batch` sang key hoặc khung giờ khác, xin quota.
   4. **`shed` dồn vào một tenant:** siết rate/burst của tenant đó và báo chủ tenant.
   5. **`shed` đều mọi tenant:** scale out theo D3 và tạm hạ `max_tokens`.
   6. **Lỗi ngay sau deploy hoặc đổi cấu hình:** rollback trước, điều tra sau.
4. **Escalate.** Sau 15 phút mà burn 5 phút vẫn > 14,4, hoặc sự cố đã tiêu > 5% budget: gọi incident commander và on-call platform, mở ticket với vendor. Nếu `bank` bị ảnh hưởng, báo account owner.
5. **Đóng.** Khi burn 5 phút < 1 liên tục 30 phút, breaker đã closed và `fallback_share` về khoảng 0. Ghi timeline và % budget đã tiêu. Sự cố tiêu ≥ 2% budget thì phải có postmortem.

**E3.** Postmortem sự cố `fast_burn` (không đổ lỗi):

> **Phạm vi dữ liệu.** Bài replay 30 ngày chỉ sinh tỉ lệ lỗi theo phút, không có log từng request. Các mốc đánh dấu *(đo)* lấy từ `results/alerts.json`. Mốc *(giả định)* và nguyên nhân gốc là kịch bản giả định để luyện viết postmortem.
>
> **Tóm tắt.** Ngày 6 của chu kỳ (phút 7800–7860, 10:00–11:00, giờ cao điểm), khoảng 25% request lỗi trong 60 phút. `page-fast` page sau 34 phút. Lỗi tự hết lúc 11:00.
>
> **Tác động** *(đo)*. **4,66% error budget 30 ngày** (`fast_burn.budget_consumed = 0.0466`), mọi tenant. Chưa vi phạm SLO 30 ngày.
>
> **Timeline.**
> - 10:00 *(đo)*: lỗi nhảy từ 0,1% lên 25%.
> - 10:05: burn 5 phút đã vượt 14,4 nhưng cửa sổ 1 h chưa vượt, nên chưa page; đây là thiết kế chống nhiễu.
> - 10:34 *(đo)*: `page-fast` page.
> - 10:40 *(giả định)*: on-call theo runbook thấy `reason=provider_503` chiếm đa số, trải đều các tenant, `fallback_share` thấp.
> - 11:00 *(đo)*: lỗi về nền.
> - Khoảng 11:05: cảnh báo tắt nhờ cửa sổ 5 phút.
>
> **Nguyên nhân gốc** *(giả định)*. `main-large` lỗi một phần (25% trả 503), không đủ dồn dập để breaker mở. Request mà lần retry cuối vẫn lỗi không được thử `fallback-small`, vì fallback chưa được bật trong cấu hình production. Đây là khoảng trống của quy trình triển khai cấu hình, không phải lỗi của một cá nhân.
>
> **Làm tốt.** Cảnh báo nhiều cửa sổ bắt đúng sự cố mà không page `blip` (`noise_pages = 0`). Runbook giúp khoanh vùng lỗi về phía provider.
>
> **Cần cải thiện.** Phát hiện mất 34 phút, vì burn 25 cần khoảng 35 phút để vượt 14,4 ở cửa sổ 1 h. Fallback chưa được chaos test trong CI. Dashboard thiếu `fallback_share`.
>
> **Action items.**
> 1. Bật fallback mặc định và thêm `lab.py chaos` làm cổng chặn trong CI (platform team, 1 tuần).
> 2. Thử thêm rule 5m/1m với burn 30, kiểm bằng `make burn` để giữ `noise_pages = 0` (SRE on-call, 2 tuần).
> 3. Thêm panel `fallback_share` và amplification vào dashboard (observability team, 1 tuần).
> 4. Lấy RCA từ vendor (vendor manager, 2 tuần).

## Ghi chú dùng AI

- **Công cụ:** Claude Code (Claude Opus 5.5).
- **AI đã làm:**
  - viết `submission/policy.py`, `submission/alerts.json` và bản nháp báo cáo này;
  - chạy các lượt tinh chỉnh tham số;
  - sinh các biến thể B1 trong `results/b1-retry/`, `results/b2-breaker/`, `results/b3-no429/` bằng `lab.py chaos --policy ... --out ...`.
- **Cách kiểm tra lại:**
  - mọi số được trích bằng script đọc trực tiếp `results/`;
  - p95 ở A2 tính lại độc lập;
  - các ngưỡng % budget ở E1 tính lại bằng tay;
  - `py -m labkit` xác nhận tệp frozen còn nguyên;
  - policy chỉ phản ứng theo tín hiệu gateway truyền vào.
- Không đưa key hay token vào prompt.
