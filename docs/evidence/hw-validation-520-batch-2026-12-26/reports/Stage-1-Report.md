# Stage 1 報告：20 Batch，Site 1，重試 0

2026-12-25 19:54–20:08（台灣），Controller 與 Z2 都是 `e4c36f0ac`。

**結論：PASS。** 19 項原驗收門檻全部通過，20 個 Job 都是第一次就 PASS，產品錯誤 0 次。

## 重點

- Z2 燒錄中 CPU 51.2% → 45.1%；Runtime CPU（單核）16.2% → 7.9%。
- 每批平均 35.9 → 38.5 秒，**比 `d47958ac6` 慢約 2.6 秒**，但仍比 12-23 版（54.2 秒）快。
- 慢的部分集中在上傳 Bundle：7.6 → 11.0 秒。燒錄時間幾乎不變；FPGA 載入 15.7 → 16.1 秒。
- 沒有 RECOVERY、重試、BLOCKED 或 UNKNOWN。

## 變慢的原因：較可能是 SD 卡寫入變慢，不是新版程式

| 項目 | 12-25 凌晨 | 今天 | 執行的程式 |
|---|---|---|---|
| 接收部署 Kit | 約 13.0 秒 | 約 21.6 秒 | 兩次都是**舊版** Bootstrap |
| 部署「staged」階段 | 1.9 秒 | 5.9 秒 | 部署程式 |
| 部署安裝控制程式 | 0.8 秒 | 2.6 秒 | 部署程式 |
| 每批傳輸 Bundle | 2.4 秒 | 5.8 秒 | 上傳路徑的程式沒有增加同步寫入 |
| Job 狀態寫入中位數 | 16 ms | 37 ms | - |

- 接收 Kit 時新版還沒上線，所以變慢發生在部署之前。
- SD 卡的實際同步寫入延遲沒有直接量測（需要 root），以上是推論。
- ext4 錯誤為 0，沒有核心儲存錯誤。但這台 Z2 曾損壞過兩張卡，後續階段持續觀察。
- 第 18、19 批的 FPGA 載入為 18.7、17.6 秒（其他批約 15.6 秒），同時段的 SD 寫入等待也最高。

## 判讀限制

- 20 個 Job 太少：0 錯誤只能說錯誤率低於約 13.9%（95% 信賴上限）。
- `d47958ac6` 欄的 Controller CPU／RAM／Manager 數據 **NOT COMPARABLE**（當時主機有其他負載）。
- Z2 整機 RAM 與 12-23 版 NOT COMPARABLE（重開機、SD 卡重寫過）。
- 本階段多了幾個唯讀取樣程式，對效能的影響沒有單獨量測。
- 表內 `UNAVAILABLE` 表示當時沒有這項資料；Manager 執行緒實測最大值見 `report.json` 的 `controller_fd_threads`。

## 成功率與錯誤率

| 指標 | 結果 |
|---|---|
| 執行批次 | 20/20 |
| 第一次就 PASS（Job） | 20/20 |
| 最終 PASS（Job） | 20/20 |
| **產品錯誤率（Job）** | 0/20＝0.00%（95% 上限 13.91%） |
| **產品錯誤率（Batch，不含 RECOVERY）** | 0/20＝0.00%（95% 上限 13.91%） |
| **重試成功率** | N/A（NOT EXERCISED）；重試上限 0 |
| 額外 Attempt | 0 |
| RECOVERY | 0 次  |
| BLOCKED／UNKNOWN | 0／0 |
| SAFE_OFF 已驗證 | 20/20 |
| 重複燒錄 | 0 |
| 第一次讀取未 ACK（最後都有 ACK） | 0 個 Job |
| 人工介入 | 0 |

## Before/After

| 指標 | 12-23 版 | `d47958ac6` | `e4c36f0ac` |
|---|---|---|---|
| 比較的批數 | 20 | 20 | 20 |
| Batch 平均（秒） | 54.15 | 35.88 | 38.47 |
| Batch P95（秒） | 78.93 | 52.16 | 55.94 |
| Batch 最大（秒） | 80.77 | 52.97 | 57.51 |
| Jobs/Hour | 62.1 | 92.2 | 86.9 |
| 上傳平均（秒） | 12.17 | 7.58 | 10.98 |
| 上傳 P95（秒） | 13.02 | 8.46 | 12.54 |
| 上傳最大（秒） | 13.02 | 8.46 | 12.54 |
| FPGA 載入次數 | 10 | 10 | 10 |
| FPGA 載入平均（秒） | 19.24 | 15.72 | 16.09 |
| FPGA 載入 P95（秒） | 20.17 | 16.60 | 18.70 |
| FPGA 載入最大（秒） | 20.17 | 16.60 | 18.70 |
| Job 平均，18,768 B（秒） | 6.23 | 5.56 | 5.66 |
| Job 平均，62,800 B（秒） | 9.10 | 8.57 | 8.58 |
| Z2 CPU 平均（%） | 60.1 | 51.2 | 45.1 |
| Z2 CPU P95（%） | 86.5 | 68.0 | 61.6 |
| Z2 CPU 最大（%） | 99.0 | 85.9 | 93.6 |
| Z2 閒置 CPU（%） | 14.6 | 2.1 | 3.0 |
| Z2 RAM 平均（MiB） | 158.1 | 207.3 | 187.7 |
| Z2 RAM P95（MiB） | 178.6 | 228.5 | 208.8 |
| Z2 RAM 最大（MiB） | 189.1 | 238.4 | 215.7 |
| Z2 閒置 RAM（MiB） | 153.5 | 194.6 | 183.9 |
| Z2 RAM 成長（MiB/批） | -0.135 | -0.287 | -0.263 |
| Z2 RAM 成長（MiB/小時） | -8.4 | -26.4 | -22.9 |
| Controller CPU 平均（%） | 2.4 | 6.5 | 1.4 |
| Controller CPU P95（%） | 7.0 | 24.0 | 2.4 |
| Controller CPU 最大（%） | 50.0 | 94.6 | 10.9 |
| Controller 閒置 CPU（%） | 1.5 | 26.2 | 1.2 |
| Controller RAM 平均（MiB） | 7438.5 | 7966.4 | 7498.7 |
| Controller RAM P95（MiB） | 8074.5 | 9034.1 | 7549.6 |
| Controller RAM 最大（MiB） | 8196.8 | 9452.6 | 7623.9 |
| Controller 閒置 RAM（MiB） | 7298.2 | 9121.7 | 7437.7 |
| Controller RAM 成長（MiB/批） | -18.695 | -5.428 | -0.240 |
| Controller RAM 成長（MiB/小時） | -1160.6 | -500.3 | -20.8 |
| Z2 Runtime RSS 平均（MiB） | 21.5 | 21.5 | 22.3 |
| Z2 Runtime RSS 最大（MiB） | 23.5 | 22.4 | 23.5 |
| Z2 Runtime RSS 成長（MiB/批） | 0.023 | 0.006 | 0.029 |
| Z2 Runtime CPU（單核 %） | 28.1 | 16.2 | 7.9 |
| Z2 Runtime 執行緒最大 | UNAVAILABLE | UNAVAILABLE | 7 |
| Z2 Bootstrap RSS 平均（MiB） | 35.3 | 33.4 | 35.9 |
| Z2 Bootstrap RSS 最大（MiB） | 36.8 | 36.5 | 36.7 |
| Z2 Bootstrap RSS 成長（MiB/批） | -0.004 | 0.197 | 0.008 |
| Z2 Bootstrap CPU（單核 %） | 53.4 | 34.9 | 33.0 |
| Z2 Bootstrap 執行緒最大 | UNAVAILABLE | UNAVAILABLE | 5 |
| Z2 Gateway RSS 平均（MiB） | 20.2 | 20.3 | 19.3 |
| Z2 Gateway RSS 最大（MiB） | 20.3 | 20.5 | 19.4 |
| Z2 Gateway RSS 成長（MiB/批） | 0.001 | -0.000 | -0.002 |
| Z2 Gateway CPU（單核 %） | 3.1 | 2.4 | 2.0 |
| Z2 Gateway 執行緒最大 | UNAVAILABLE | UNAVAILABLE | 3 |
| Manager RSS 平均（MiB） | 176.0 | 109.1 | 149.3 |
| Manager RSS 最大（MiB） | 178.4 | 168.9 | 151.8 |
| Manager RSS 成長（MiB/批） | 0.222 | 0.054 | 0.032 |
| Manager CPU（單核 %） | 1.2 | 14.4 | 1.0 |
| Manager 執行緒最大 | UNAVAILABLE | UNAVAILABLE | UNAVAILABLE |
| STATUS P50（ms） | UNAVAILABLE | UNAVAILABLE | 23.1 |
| STATUS P95（ms） | UNAVAILABLE | UNAVAILABLE | 36.3 |
| STATUS P99（ms） | UNAVAILABLE | UNAVAILABLE | 52.2 |
| STATUS 最大（ms） | UNAVAILABLE | UNAVAILABLE | 79.4 |
| Manager FD 最大 | UNAVAILABLE | UNAVAILABLE | 13.0 |
| SD 寫入（MiB/批） | UNAVAILABLE | UNAVAILABLE | 8.6 |
| SD 讀取（MiB/批） | UNAVAILABLE | UNAVAILABLE | 3.5 |
| SD 寫入次數/批 | UNAVAILABLE | UNAVAILABLE | 546.3 |
| Z2 iowait（%） | UNAVAILABLE | UNAVAILABLE | 5.2 |
| Z2 日誌（KiB/批） | UNAVAILABLE | UNAVAILABLE | 1.4 |
| Receipt 最多同時（份） | UNAVAILABLE | UNAVAILABLE | 5.0 |
| Receipt 保留 P95（秒） | UNAVAILABLE | 11.1 | 10.6 |
| Controller 紀錄（bytes/批） | 19711.0 | 20052.0 | 21267.0 |
| 狀態寫入 P50（ms） | 15.8 | 15.7 | 36.9 |
| 狀態寫入最大（ms） | 139.4 | 87.7 | 136.5 |

## 每批資料

| 批 | Bundle | 結果 | 整批秒 | 上傳秒 | 燒錄 ms | FPGA 載入秒 | SD 寫入 MiB／次數／每次 ms | 重試 | Z2 CPU 平均／最大 | Z2 RAM 平均／最大 | Ctrl CPU 平均／最大 | Ctrl RAM 平均／最大 | Manager RSS |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | A | PASS | 14.2 | 未上傳 | 5455 | 未載入 | 1.3／175／70.6 | 0 | 49／94% | 187／199 | 1.3／2.4% | 7489／7505 | 125.8 |
| 2 | B | PASS | 54.1 | 10.9 | 8683 | 15.6 | 11.2／650／43.4 | 0 | 47／64% | 190／215 | 1.2／3.8% | 7492／7510 | 151.4 |
| 3 | C | PASS | 55.9 | 11.8 | 8711 | 15.6 | 11.7／752／100.7 | 0 | 46／66% | 190／214 | 1.2／2.9% | 7491／7505 | 151.7 |
| 4 | D | PASS | 51.8 | 10.7 | 5707 | 15.6 | 11.0／654／60.8 | 0 | 47／66% | 190／215 | 2.0／10.3% | 7504／7600 | 147.0 |
| 5 | C | PASS | 54.7 | 10.7 | 8668 | 15.6 | 11.6／740／39.4 | 0 | 46／66% | 190／215 | 1.5／6.9% | 7550／7624 | 151.5 |
| 6 | B | PASS | 55.9 | 12.5 | 8641 | 15.5 | 11.1／670／136.3 | 0 | 45／66% | 190／215 | 1.2／2.7% | 7500／7519 | 151.7 |
| 7 | B | PASS | 17.8 | 未上傳 | 8290 | 未載入 | 1.3／165／109.2 | 0 | 44／66% | 186／196 | 1.4／2.6% | 7499／7514 | 151.4 |
| 8 | D | PASS | 31.9 | 10.4 | 5707 | 未載入 | 8.7／405／30.9 | 0 | 46／67% | 186／198 | 1.3／2.7% | 7493／7505 | 147.1 |
| 9 | D | PASS | 12.1 | 未上傳 | 5394 | 未載入 | 1.2／160／52.7 | 0 | 51／65% | 187／198 | 1.4／2.8% | 7491／7499 | 125.5 |
| 10 | B | PASS | 35.9 | 10.7 | 8669 | 未載入 | 8.9／410／30.7 | 0 | 44／64% | 186／197 | 1.3／2.9% | 7496／7505 | 151.5 |
| 11 | A | PASS | 51.9 | 10.7 | 5686 | 15.6 | 11.2／695／39.8 | 0 | 47／65% | 190／214 | 1.4／4.3% | 7499／7523 | 125.8 |
| 12 | D | PASS | 53.6 | 12.5 | 5659 | 15.6 | 12.2／908／51.8 | 0 | 45／65% | 190／216 | 1.2／2.4% | 7492／7507 | 147.1 |
| 13 | A | PASS | 52.6 | 10.9 | 6205 | 15.6 | 11.1／687／88.3 | 0 | 46／62% | 190／215 | 1.2／2.3% | 7496／7517 | 151.4 |
| 14 | C | PASS | 35.9 | 10.6 | 8714 | 未載入 | 9.2／496／70.1 | 0 | 44／66% | 186／198 | 1.2／2.5% | 7503／7535 | 151.3 |
| 15 | C | PASS | 15.0 | 未上傳 | 8314 | 未載入 | 0.8／63／18.6 | 0 | 50／64% | 186／197 | 1.3／2.8% | 7509／7521 | 151.6 |
| 16 | A | PASS | 33.6 | 10.7 | 5777 | 未載入 | 9.4／558／53.8 | 0 | 44／66% | 186／198 | 1.4／2.8% | 7489／7504 | 151.2 |
| 17 | A | PASS | 13.8 | 未上傳 | 5383 | 未載入 | 0.8／69／25.4 | 0 | 46／64% | 186／198 | 1.4／2.6% | 7501／7511 | 151.2 |
| 18 | B | PASS | 57.5 | 10.6 | 8598 | 18.7 | 11.8／830／143.7 | 0 | 46／72% | 184／203 | 1.2／2.8% | 7496／7518 | 151.3 |
| 19 | C | PASS | 55.4 | 10.1 | 8722 | 17.6 | 11.5／782／134.1 | 0 | 47／68% | 184／215 | 1.2／2.7% | 7507／7527 | 125.5 |
| 20 | C | PASS | 15.5 | 未上傳 | 8337 | 未載入 | 1.2／163／42.3 | 0 | 48／63% | 186／195 | 1.4／2.6% | 7500／7511 | 125.7 |

## 原驗收門檻

```
quarters: available MB [307, 308, 307, 308] unreclaimable slab MB [17.4, 17.4, 17.4, 17.4] anon MB [129, 129, 129, 129] CPU % [45.4, 44.7, 44.9, 45.2] swap used MB [47.2, 47.2, 47.2, 47.2, 47.2] min available MB 276
  pkg-helper  RSS MB by quarter [12.7, 12.7, 12.7, 12.7] pids 1
  worker      RSS MB by quarter [19.8, 19.8, 19.8, 19.8] pids 1
  server      RSS MB by quarter [22.1, 22.2, 22.3, 22.5] pids 1
  activation  RSS MB by quarter [7.0, 7.0, 7.0, 7.0] pids 1
  gateway     RSS MB by quarter [19.3, 19.2, 19.2, 19.2] pids 1
  bootstrap   RSS MB by quarter [35.7, 35.7, 35.7, 35.7] pids 1
  switch      first half 54.50 s, second half 54.21 s
  reuse       first half 33.88 s, second half 34.72 s
  same-bundle first half 14.73 s, second half 14.79 s
OK   all gates pass (20)
OK   one result per Batch, all PASS
OK   expected Jobs, all distinct
OK   each Job submitted once
OK   SAFE_OFF verified for every Job
OK   Reservations released
OK   FPGA loads 10 == expected 10
OK   PPU states only IDLE/DEPLOYMENT/BOOTING: BOOTING,DEPLOYMENT,IDLE
OK   ext4 errors 0
OK   Receipts: 21 ended, left only the 4 old ones
OK   OOM 0
OK   Z2 sampler ran to the end
OK   pkg-helper not restarted
OK   worker not restarted
OK   server not restarted
OK   activation not restarted
OK   gateway not restarted
OK   bootstrap not restarted
OK   min available RAM > 100 MB
```
