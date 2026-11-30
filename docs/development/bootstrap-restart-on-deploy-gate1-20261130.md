# Runtime 部署後自動重啟 plasma-bootstrap — Gate 1

- 狀態：**Gate 1 提案，等待 owner 核准**；本 PR 目前只有文件，沒有實作。
- 日期：2026-11-30
- 基準：`main` `97d6a7e89`

## 1. 問題

Runtime 部署（Full-Copy）會把 release 的 control plane 複製到 `/opt/plasma/bootstrap/`，也會重啟
`plasma-package-control` 和 `plasma-site-worker`（`CONTROL_PLANE_SERVICES`）。但它**從不重啟**
`plasma-bootstrap.service`。部署結果只回報 `control_plane.bootstrap_service_restart_required`，
沒有任何元件依這個旗標做事；`docs/deployment/z2-ps-installer.md` 也明寫了這個行為。

後果：Bootstrap 程式碼的修改要等到有人手動重啟才會生效，部署成功不代表新程式在跑。

- PR #1581 實測：部署後 `plasma-bootstrap` 仍是舊 PID（00:25 啟動），手動重啟後才生效。
- 過去的 evidence（#1386 Full-Copy、PPV2 3786d44f0、#1557）都是人工判斷後手動重啟。

## 2. 現行事實（`main` 97d6a7e89）

| 項目 | 事實 |
|---|---|
| 兩條部署路徑 | **本機**：`plasmactl deploy z2-ps` → `plasmactl-z2-ps` → `ppu-bootstrap-deployment.py deploy`，不帶 `--api-transaction-id`。**HTTP**：Manager → `plasma-bootstrap` worker → kit tool → 同一支 `plasmactl-z2-ps` 和 deployment tool，帶 `--api-transaction-id` |
| HTTP 路徑的程序歸屬 | deployment tool 是 `plasma-bootstrap` 的子程序，位在同一個 cgroup。直接 `systemctl restart plasma-bootstrap` 會連自己和 worker 一起殺掉，最終紀錄就寫不進去 |
| 最終紀錄 | HTTP 路徑下，worker 在子程序結束**之後**才把 `deployment-api.json` 寫成 `succeeded`，`result` 內含 `control_plane.bootstrap_service_restart_required` |
| 用戶端輪詢 | `scripts/ppu_deploy_api.py`：單次讀取、不重試；讀取時連線失敗會回報 `DeploymentOutcomeUnknown` |
| Unit 相依 | Z2 上沒有任何 unit 對 `plasma-bootstrap` 設 `Requires`、`BindsTo` 或 `PartOf`，所以重啟它不會連帶重啟其他服務。它以 root 執行，`ProtectSystem=no` |
| 重啟期間的影響 | 約 2–3 秒內 Bootstrap HTTP 無回應，Gateway G13 admission socket 暫時不可用，寫入會 fail closed 回 503 |

## 3. 提案

在 `scripts/ppu-bootstrap-deployment.py` 新增：

### 3.1 `restart-bootstrap` 子命令（重啟守門）

用法：`ppu-bootstrap-deployment.py restart-bootstrap [--api-transaction-id ID] [--wait-s 60]`

1. 取得 Coordinator 的 `deployment.lock`，最多等 `--wait-s` 秒；拿不到就跳過。
2. 帶 `--api-transaction-id` 時，等到 `deployment-api.json` 中該 transaction 的 state 變成 terminal
   （`succeeded`、`failed`、`recovery_required`、`reconciled`），最多等 `--wait-s` 秒；
   如果紀錄已換成**另一個**仍在進行中的 transaction，就跳過。
3. 條件都符合時，執行 `systemctl restart plasma-bootstrap.service`，然後確認服務 `active` 且 PID 已改變。
4. 每個結果都寫一行 journal log：`restarted`、`skipped:<原因>` 或 `failed:<原因>`。

### 3.2 部署成功後觸發

只在 `runtime_active` 且 `bootstrap_service_restart_required = true` 時觸發：

| 路徑 | 做法 |
|---|---|
| 本機（沒有 `--api-transaction-id`） | deployment tool 在 transaction 結束、釋放 lock 之後，**同步**呼叫 `restart-bootstrap`。這時不在 Bootstrap 的 cgroup 內，可以直接重啟 |
| HTTP（有 `--api-transaction-id`） | 用 `systemd-run --collect --unit plasma-bootstrap-restart-<tx> --on-active=15s` 排一個 transient timer，執行**新安裝**的 `/opt/plasma/bootstrap/ppu-bootstrap-deployment.py restart-bootstrap --api-transaction-id <tx>`。Transient unit 不在 Bootstrap 的 cgroup 內；15 秒延遲讓 worker 寫完最終紀錄，也讓用戶端（每 2 秒輪詢一次）先讀到 `succeeded` |

部署結果新增 `control_plane.bootstrap_service_restart`，值為 `"restarted"`、`"scheduled"`、
`"not_required"` 或 `"failed:<原因>"`。

### 3.3 安全規則

- **不新增阻擋點**：重啟排程或執行失敗，都不會改變部署結果；舊的 `bootstrap_service_restart_required`
  旗標保留，維持現狀。
- **不打斷新部署**：有新的 transaction 正在進行時一律跳過。
- **失敗路徑不重啟**：`rolled_back`、`verify_failed`、`recovery_required` 都不觸發重啟。
- **不重複**：同一個 transaction 只排程一次，unit 名稱帶 tx id，重複執行 `systemd-run` 會失敗並記 log。
- **其他服務不變**：`CONTROL_PLANE_SERVICES` 的現有重啟流程維持原樣。

### 3.4 不在範圍內

- Manager、Controller、Console 與用戶端輪詢行為：仍然是單次讀取、不重試。
- Root tree（`ppu-privileged-source-install.py`）的服務重啟。
- Mock PPU（`plasma_server.mock_ppu`）：不使用 Full-Copy control plane。

## 4. 驗收

### 4.1 Host-only

1. `restart-bootstrap`：
   - 拿到 lock 且 transaction 已 terminal → 重啟。
   - 另一個 transaction 進行中 → 跳過。
   - 等不到 lock 或等候逾時 → 跳過。
   - `systemctl` 失敗 → 回報 failed，不丟例外。
2. 觸發條件：
   - 本機路徑同步呼叫；HTTP 路徑產生正確的 `systemd-run` argv。
   - 只在 `runtime_active` 且 changed 非空時觸發。
   - `rolled_back` 時不觸發。
3. 排程失敗不改變部署結果，`bootstrap_service_restart` 正確回報。
4. 現有的 `test_ppu_full_copy_deployment.py`、Bootstrap 和部署相關測試全部通過。
5. 更新 `docs/deployment/z2-ps-installer.md` 中「never restarts it」的描述。

### 4.2 Z2 實機（本 Gate 1 核准後即授權執行）

目前 Z2 為 `0.2.1-7b473ff370b5`（程式碼等同 main）。以本分支 build 的 kit X 進行：

1. **HTTP 路徑**：經 Manager 以 HTTP 部署 X。預期：
   - API 紀錄為 `succeeded`，結果是 `bootstrap_service_restart = scheduled`。
   - 約 15 秒後 `plasma-bootstrap` 的 PID 改變、啟動時間晚於部署時間，journal 記錄 `restarted`。
   - 用戶端讀到 `succeeded`，沒有出現 `OutcomeUnknown`。
2. **本機路徑**：
   - 先用本機 `plasmactl deploy z2-ps` 部署回 `7b473ff3` kit。舊 kit 沒有自動重啟功能，需手動重啟；
     這一步同時也是 rollback 演練。
   - 再用本機方式部署 X。預期結果為 `restarted`，`plasma-bootstrap` 的 PID 在 `plasmactl` 結束前就已改變。
3. **Post-check**：
   - 服務四個都在運作。
   - Root IMAGE 和 FPGA `operating` 不變，Active Set 不變，沒有 OpenOCD。
   - 用 Site 2 B1→B3（`fpga_load=false`）確認重啟後的 Bootstrap 能正常處理請求。
4. **Rollback**：部署回 `0.2.1-7b473ff370b5`，再手動重啟 `plasma-bootstrap`。

如果 HTTP 路徑的 Runtime 上傳（約 118 MB）經 Manager 時遇到既有限制，會先確認原因並回報，不另外繞路。

## 5. 估計

- 正式碼：約 +100 行，在 `scripts/ppu-bootstrap-deployment.py`。
- 測試：約 +200 行。
- 文件：本文件，加上 `z2-ps-installer.md` 一段修正。

## 6. 請 owner 決定

| # | 問題 | 建議 |
|---|---|---|
| D1 | HTTP 路徑的重啟延遲 | 15 秒，讓 worker 寫完紀錄、用戶端先讀到結果 |
| D2 | 守門條件不符或重啟失敗時 | 跳過並記 log，不改變部署結果，不新增阻擋 |
| D3 | 本機路徑 | 部署結束後同步重啟，`plasmactl` 結束時新 Bootstrap 已在運作 |
| D4 | §4.2 Z2 實機驗收（HTTP 與本機兩條路徑，含 rollback 演練） | 包含在本 Gate 1 |
