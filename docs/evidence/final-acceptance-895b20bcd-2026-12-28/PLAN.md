# 雙 Site 最終實機可靠性驗收計畫

**狀態：等待 Owner。沒有部署，沒有燒錄，沒有修改 Controller 或 Z2。** 日期 2026-12-28。

目標版本：`71db37dfce04e5cdd8a84505959f0e6cc9065361`（最新 main），Controller 與 Z2 相同。

## 1. 版本差異

| 端 | 現在 | 到目標版本的產品差異 |
|---|---|---|
| Z2 | `7f5b10c30` | 只有 `plasma_core/job_logging.py`（#1991、#1993） |
| Controller | `7f5b10c30` | #1993 ACK 規則、#1992 狀態檔斷電保護、#1977／#1979 機器 API、#1986／#1988 Work Order、#1982 移除 Cloudflare 外掛 |

`261d18223` 不採用：它的套件建置被 #1992 的合併取消。兩版的 PPU 程式相同。

套件資訊見 `KIT.md`。Controller 沒有預先建好的套件，由部署工具從乾淨 worktree `worktrees/deploy-71db37dfc` 建置；已在暫存位置試建成功（22 秒），正式安裝未變。

## 2. Preflight（唯讀，2026-12-28 10:03）

| 項目 | 結果 |
|---|---|
| 兩端版本 | 都是 `7f5b10c30`；Z2 `IDLE`，自我檢查 PASS |
| Batch、Job、Reservation、封鎖 | 無 |
| ext4 錯誤、OOM | 0、0 |
| 套件紀錄、開機識別 | 與故障測試時相同 |
| 待送 ACK | 0 |
| **未確認的 UNKNOWN** | **2 筆（Site 1、Site 2 各一）。Controller 部署會被拒絕，兩個 Site 不能燒錄** |
| Z2 時鐘 | 沒有 NTP 來源。重開機後時間會落後（斷電時最多約 1 小時加停電時間）。工具會記錄差值，不作為失敗 |

## 3. 現有 41 份 Receipt

| 檢查 | 結果 |
|---|---|
| 與故障測試結束時比較 | 41 份、119 個檔案逐位元相同 |
| 用真實檔案的複本啟動新版 Runtime，重啟、定期維護、送出前檢查各一次 | 41 份逐位元不變，沒有刪除 |
| 用正式 Controller 紀錄的複本啟動新版 Manager | 待送 ACK 0，對 PPU 的呼叫 0 |
| 先用現行版本確認兩筆 UNKNOWN，再換新版 | 待送 ACK 0，對 PPU 的呼叫 0；結果仍是 `OUTCOME_UNKNOWN` |

部署後與每個情境後都會核對 119 個檔案的 SHA-256；不同就立即停止。Z2 上的副本另存於 `receipts-41/`。

## 4. 執行順序

| 階段 | 內容 | 誰 | 估計 |
|---|---|---|---|
| A | 確認 DUT 與兩筆 UNKNOWN | Owner | 5 分 |
| B | 備份、更新 **Z2**、讀回版本、核對 Receipt；用舊 Controller 跑雙 Site × 5 批 | 自動 | 15 分 |
| C | 更新 **Controller**、`verify`、核對資料與 Receipt；雙 Site × 5 批 | 自動 | 15 分 |
| D | #1987 回歸：F06、F07、F09 各 2 次 | 自動 | 15 分 |
| E | F08-03（Site 1）、F08-04（Site 2） | 自動 | 6 分 |
| F | 確認兩個 DUT 與兩筆 UNKNOWN | Owner | 5 分 |
| G | F08-05（Site 1），再確認一次 | 自動＋Owner | 5 分 |
| H | F10、F11 各 3 次（重開機） | Owner 在場 | 約 45 分 |
| I | F12、F13 各 3 次（斷電） | Owner 操作 | 約 60 分 |
| J | 雙 Site × 100 批，200 個 Job | 自動 | 約 80 分，含前後閒置 |

合計約 4 小時 15 分，其中 Owner 需在場約 2 小時。前一階段未通過就不進下一階段。Owner 可在 G 之後另約時間做 H、I；J 必須最後做。

**時間限制：** 每天 08:00 後第一次寫入會換檔，J 不要跨越 08:00。

## 5. 判定條件

共同條件：沒有錯誤的 PASS、同一 Job 不執行兩次、不重送、41 份 Receipt 不變、ext4 錯誤 0、後續正常 Batch PASS。

| ID | 方式 | 預期 |
|---|---|---|
| F06 | 強制結束 Runtime（Program、Erase） | FAIL；**ACK 為 `ACKNOWLEDGED`，不留下新的未結案 Receipt**；自動恢復 |
| F07 | 強制結束 Site Worker（Program、Verify） | 同上；Site 先封鎖，Worker 驗證 SAFE_OFF 後才開放 |
| F09 | 強制結束一個 Site 的 OpenOCD | 該 Site FAIL 且 ACK；另一 Site PASS |
| F08 | 強制結束 Manager（Erase、Verify、Program） | `OUTCOME_UNKNOWN`；不送 ACK；Receipt 保留 |
| F10 | 閒置時重開機 | 自動回到 `IDLE`；第一次 FPGA 載入是 Golden（`base.bin`） |
| F11 | Erase、Program、Verify 中重開機 | 被中斷的 Job 不是 PASS；FAIL 或 UNKNOWN 都可接受 |
| F12 | Erase、Program、Verify 時斷電 | 同 F11；檔案系統沒有錯誤；舊 Receipt 完整 |
| F13 | FPGA 載入中斷電（送出後 0、4、8 秒） | 不停在 RECOVERY；先載入 Golden 才載入下一個 Image；Image 身分正確 |
| J | 100 批，順序與上次 400 批的前 100 批相同（49 次 FPGA 切換），重試上限 2 | 200/200 第一次就 PASS；可直接與 `7f5b10c30` 比較 |

**限制：**
- 每個燒錄階段只有 1.5–2 秒，人工斷電無法準確落在指定階段。工具會在該階段開始時提示，並記錄實際中斷的位置；Job 已結束才斷電就記為 NOT HIT，不計入次數。要準確命中，需要可程式控制的電源開關。
- F11 是正常關機程序，會依序停止服務；只有 F12、F13 是真正的突然斷電。
- SAFE_OFF 只代表 PPU 停止驅動 SWD，不代表 DUT 已斷電。

## 6. 立即停止
Receipt 改變或消失、錯誤的 PASS、重複執行、未證明 SAFE_OFF 就開放 Site、FPGA 或產品身分不符、第一次載入不是 Golden、ext4 錯誤、OOM、15 分鐘內未回到 `IDLE`、SWD 出現非預期驅動、發熱或異味。

## 7. 沿用的證據（不重測）

| 證據 | 狀態 |
|---|---|
| 520 批（`7f5b10c30`） | 沿用。J 是新版本的雙 Site 確認 |
| F01–F05、F14 共 30 次 | 沿用，依差異稽核（沒有重跑）：PPU 只改了 Receipt 檔案處理；Manager 的 Job 查詢、取消、逾時流程沒有改。Batch 起始與紀錄有改（Work Order），由階段 B–E 與 J 的實測涵蓋 |
| F08 前 2 次、F09 前 10 次、F06／F07 各 5 次 | 安全行為沿用；ACK 行為以新的 6 次為準 |
| 08:00 切檔與自動回收 | 沿用 |
| 機器 API、Work Order | 不在本次範圍；本次只證明它們沒有影響既有燒錄 |

## 8. 退版
先 Controller、後 PPU，都回到 `7f5b10c30`；套件仍保留。退版前不得有待送 ACK。沒有測過舊 Controller 讀取含 Work Order 的紀錄；本次不使用 Work Order。部署工具失敗時會自行還原。
