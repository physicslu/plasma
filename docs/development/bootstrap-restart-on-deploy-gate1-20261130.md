# Runtime 部署後自動重啟 plasma-bootstrap — Gate 1

- 狀態：**修訂版 Gate 1 已核准**（2026-11-30）；已實作；Z2 實機驗收見 §8（HTTP 路徑 BLOCKED）。
- 基準：`main` `97d6a7e89`
- PR：#1582

## 1. 問題

Runtime 部署（Full-Copy）會把 release 的 control plane 複製到 `/opt/plasma/bootstrap/`，也會重啟
`plasma-package-control` 和 `plasma-site-worker`。但它**從不重啟** `plasma-bootstrap.service`，只回報
`control_plane.bootstrap_service_restart_required`。所以 Bootstrap 程式碼的修改要等到有人手動重啟才會
生效：PR #1581 實測，部署後仍是舊 PID，手動重啟後才生效。

## 2. 現行事實（`main` 97d6a7e89）

| 項目 | 事實 |
|---|---|
| 兩條部署路徑 | **本機**：`plasmactl deploy z2-ps` → `plasmactl-z2-ps` → `ppu-bootstrap-deployment.py deploy`。**HTTP**：Manager → Bootstrap worker → kit tool → 同一支 `plasmactl-z2-ps` 和 deployment tool，帶 `--api-transaction-id` |
| HTTP 路徑的程序歸屬 | deployment tool 是 `plasma-bootstrap` 的子程序，位在同一個 cgroup。worker 在子程序結束**之後**才寫入最終紀錄 `deployment-api.json` |
| 重啟時紀錄仍在進行中 | 新的 Bootstrap 啟動時（`_recover_interrupted_api_deployment`）會把紀錄改成 `recovery_required`，所以必須先確認紀錄已寫成 `succeeded` |
| 常駐程式 | 啟動時只載入一次：`ppu-bootstrap-service.py`、`ppu-bootstrap.py`、`ppu_controller.py`、`ppu_local_enrollment.py`、`ppu_bootstrap_request_auth.py`。其他檔案（包括 deployment tool 本身）每次請求都重新載入 |
| 用戶端 | `ppu_deploy_api.deployment_state` 原本只讀一次；連線失敗就回報 `DeploymentOutcomeUnknown` |
| 既有 fence | `ppu_controller.TransitionFence` 只在同一個程序內有效，Restart Guard 是另一個程序，無法使用 |
| Unit 相依 | 沒有任何 unit 依賴 `plasma-bootstrap`；它以 root 執行 |

## 3. Owner 裁決（修訂版 Gate 1）

| # | 裁決 |
|---|---|
| D1 | HTTP 路徑延遲 15 秒，但**固定延遲不是安全保證**。用戶端加入同一 transaction ID 的有限唯讀 GET 重試，禁止重送部署 POST |
| D2 | 重啟失敗或守門條件不符時，不改變原始部署結果；必須留下可查詢的持久化 Activation Receipt |
| D3 | 本機部署成功後同步重啟，並驗證 PID、服務 active、API health 和實際執行的程式碼 |
| D4 | 包含 host-only 測試，以及 Z2 HTTP、本機、rollback 三項實機驗收 |

## 4. 設計

### 4.1 Restart fence（修正 TOCTOU）

新增跨程序 flock `/var/lib/plasma-bootstrap/bootstrap-restart.lock`：

- **Bootstrap 的每個 POST**：在 `do_POST` 一開始以 `LOCK_SH|LOCK_NB` 持有，直到請求結束。拿不到就回
  `503 bootstrap_restart_in_progress`。此時還沒做任何驗證，也沒有任何副作用。
- **部署 worker**：`_start_worker` 在發起請求仍持有 fence 時，另外取得一份 shared hold，一直保留到 worker
  寫完最終紀錄。所以從受理請求到 worker 結束，中間沒有空檔。
- **Restart Guard**：同時以 non-blocking 方式取得 fence（`LOCK_EX`）和 Coordinator 的 `deployment.lock`
  （`LOCK_EX`）。任一把拿不到就兩把都放掉，等 1 秒再試，直到 deadline。Guard **不會在持鎖時等待**任何
  需要同一把鎖才能完成的交易。重啟期間 Guard 持有兩把鎖，新的 POST 會收到 503，新的本機部署會被
  Coordinator 拒絕。

### 4.2 重啟判斷：只在實際執行的程式碼不同時重啟

- Bootstrap 啟動時寫入 `bootstrap-running-code.json`，內容是 pid 和 5 個常駐檔的 sha256。
  這份清單只定義在 `ppu-bootstrap-deployment.py` 的 `BOOTSTRAP_RESIDENT_FILES`。
- `decide()` 的判斷方式：
  - 檔案中的 pid 等於目前 `MainPID` 時，比對常駐檔 sha 和已安裝的檔案，不同才重啟。
  - 舊版服務沒有這份紀錄，改看本次 `changed_files` 是否包含常駐檔。
- `bootstrap_service_restart_required` 欄位維持原有語意，保持相容。

### 4.3 觸發（`deploy` 成功之後，在 deployment tool CLI）

只有 Coordinator 回傳 `PASS` 且 state 為 `runtime_active` 時才會觸發。失敗時 Coordinator 會丟出例外，
CLI 回傳 2，不會走到觸發點。`after_deploy` 也會拒絕任何非成功的結果。

| 路徑 | 做法 |
|---|---|
| 本機（無 `--api-transaction-id`） | 同步呼叫 Guard；`plasmactl` 結束前重啟已完成並驗證 |
| HTTP | 先寫入 receipt `scheduled`，再執行 `systemd-run --unit plasma-bootstrap-restart-<tx> --collect --on-active=15s`，呼叫**新安裝**的 `ppu-bootstrap-deployment.py restart-bootstrap`。transient unit 在 Bootstrap 的 cgroup 之外 |

同一個 transaction 的 receipt 已經是 `scheduled` 或 `restarted` 時，不會再排程第二個 timer。

### 4.4 Restart Guard（`restart-bootstrap`）

取得兩把鎖之後，依序做以下檢查：

1. 檢查 journal：`transaction_id` 必須等於本次 tx，否則為 `skipped:STALE_TRANSACTION`。
   state 必須是 `runtime_active`，否則為 `skipped:NOT_SUCCESSFUL`（`rolled_back`、`recovery_required` 都算）。
2. 檢查 release 身分：`control-plane.json` 的 `transaction_id`、`release_id` 和 `/opt/plasma/current`
   必須一致，否則為 `skipped:RELEASE_IDENTITY_MISMATCH`。
3. HTTP 路徑另外檢查 `deployment-api.json`：
   - transaction 不同：`skipped:STALE_TRANSACTION`。
   - 仍是 `queued`/`running`：放掉兩把鎖後重試。
   - 不是 `succeeded`：`skipped:NOT_SUCCESSFUL`。
4. 同一個 transaction 已經 `restarted`：不再重啟，receipt 維持原樣。
5. 執行 `systemctl restart`，然後依序驗證，任一步失敗就記錄對應原因：
   - 服務 active 且出現新的 PID（30 秒內）。
   - `GET /v1/health` 回 200（20 秒內）。位址取自 unit 的 `--host`/`--port`。
   - `bootstrap-running-code.json` 的 pid 等於新 PID，且常駐檔 sha 等於已安裝的檔案（10 秒內）。

   失敗原因依序為 `SYSTEMCTL_RESTART_FAILED`、`SERVICE_NOT_ACTIVE_WITH_NEW_PID`、`HEALTH_FAILED`、
   `RUNNING_CODE_UNVERIFIED`。

來自舊 transaction 的 stale timer 不會覆寫目前的 receipt，只寫 journal log。

### 4.5 Activation Receipt

存放在 `/var/lib/plasma-bootstrap/bootstrap-restart-receipt.json`，權限 0600。內容包括：

- schema `plasma.ppu.bootstrap-restart-receipt.v1`
- `state`：`not_required`、`scheduled`、`restarted`、`skipped`、`failed` 之一
- `reason`、`coordinator_transaction_id`、`api_transaction_id`、`release_id`
- `control_plane_manifest_sha256`、`mode`、`basis`、時間戳
- `before_pid`、`after_pid`、`health`、`running_code`
- `history`：最多保留 20 筆

查詢方式：Bootstrap `GET /v1/status` 和 `GET /v1/deployment` 的 `bootstrap_restart` 欄位；本機部署的 CLI
輸出在 `control_plane.bootstrap_service_restart`。`scheduled` 不等於 `restarted`。重啟問題只會寫進
receipt，不改變部署結果。

### 4.6 用戶端有限重試（D1）

`ppu_deploy_api.BootstrapAPIClient.deployment_state` 的重試規則：

- **只重試傳輸層暫時錯誤**：`API_TRANSPORT_OUTCOME_UNKNOWN:*`、`API_CHALLENGE_TRANSPORT_FAILED`，以及
  challenge 或 GET 回 502/503。
- **重試對象**：同一個 `GET /v1/deployment`，最多 8 次，間隔 2.5 秒，總時間上限 45 秒。
- **用完上限**：回報 `DeploymentOutcomeUnknown("API_TRANSACTION_STATE_UNKNOWN_AFTER_BOUNDED_RETRY:n")`。
- **不重試的情況**：transaction 身分不符和未驗證的 response 一律不重試；也從不重送 POST。

`plasma_program.py`、`ppu_bootstrap_transport.py` 和 Path 2 baseline 都經由這個方法讀取狀態。

### 4.7 不在範圍內

Manager、Controller 和 Console（本次不升級 SWPC Controller）、Root tree、Mock PPU、FPGA 都不在範圍內。

## 5. Host-only 驗收

新增 `software/python/tests/test_ppu_bootstrap_restart_on_deploy.py`，共 35 項。對照 Gate 1 的 15 個驗收項：

| # | 項目 | 測試 |
|---|---|---|
| 1 | 未變更不重啟 | `test_unchanged_running_code_is_not_restarted`、`test_without_running_evidence_only_resident_changes_need_a_restart` |
| 2 | 本機同步重啟 | `test_local_deploy_restarts_synchronously_with_pid_health_and_code_evidence` |
| 3 | HTTP 延遲重啟 | `test_http_deploy_schedules_a_transient_timer_outside_the_service`（timer argv 用真 parser 解析；record 仍在進行中時不持鎖等待） |
| 4 | 部署失敗不重啟 | `test_failed_deployment_never_reaches_the_restart`、`test_unsuccessful_result_is_refused_by_the_trigger` |
| 5 | Rollback 不重啟 | `test_terminal_but_unsuccessful_transaction_is_skipped`（`rolled_back`、`recovery_required`、`failed`） |
| 6 | Lock busy | `test_busy_lock_is_retried_then_skipped_without_restart` |
| 7 | HTTP admission race | `test_restart_guard_and_http_admission_are_mutually_exclusive`（真實 HTTP 服務）、`test_deployment_worker_holds_the_fence_until_its_record_is_written`、`test_request_in_flight_makes_the_guard_wait_not_restart` |
| 8 | Stale timer | `test_stale_timer_never_restarts_or_overwrites_the_newer_receipt` |
| 9 | Duplicate | `test_duplicate_trigger_and_timer_never_restart_twice`、`test_timer_scheduling_failure_is_a_failed_receipt` |
| 10 | systemctl 失敗 | `test_restart_failures_are_recorded_and_never_raise[SYSTEMCTL_RESTART_FAILED]` |
| 11 | PID 改變但 health 失敗 | 同上 `[HEALTH_FAILED]`，另含 PID 未變、running code 未驗證兩種情況 |
| 12 | GET 暫斷與有限重試 | `test_status_read_retries_a_transient_restart_window_with_get_only`、`test_status_retry_is_bounded_and_becomes_outcome_unknown` |
| 13 | 身分不符 | `test_status_identity_mismatch_and_unproven_response_are_never_retried`、`test_transaction_or_release_identity_mismatch_is_skipped` |
| 14 | Receipt 持久化 | `test_receipt_persists_and_is_served_by_status_and_deployment_reads`（真實 HTTP）、`test_cli_keeps_the_deployment_result_when_the_restart_fails` |
| 15 | Regression | Bootstrap、Coordinator、Full-Copy、request auth、deploy API、B3、Mock PPU、`plasma_program` 等相關測試，見 §8 |

## 6. Z2 實機驗收

依 owner 指定的順序執行，結果見 §8 與 [evidence](../evidence/bootstrap-restart-2026-11-30/README.md)：

1. Exact-source kit。
2. HTTP 部署。
3. 驗證 PID、health、release 和 receipt。
4. 用戶端沒有誤判，也沒有重送 POST。
5. 本機部署回舊版。
6. 本機部署新版。
7. Site 2 B1→B3（`fpga_load=false`）。
8. Rollback 驗收：區分「重新部署舊版本」和「Coordinator transaction rollback」。
9. 最終 post-check。

## 7. 殘留風險

- **第一次升級的過渡**：從沒有 fence 的舊版 Bootstrap 升級時，正在執行的舊服務不持有 fence。這一次的
  TOCTOU 保護只靠 Guard 對 `deployment-api.json`、`deployment.lock` 和 journal 的檢查。升級完成並重啟後，
  才由新服務的 fence 完整互斥。
- **Console 和 Manager 不在本次範圍**：Console 在重啟的 2–3 秒內，可能顯示一次狀態讀取錯誤，之後輪詢就會
  恢復。Console 和 Manager 沒有改動。
- **舊版 kit 沒有這個功能**：部署回舊版 kit 時，因為舊 kit 沒有自動重啟，仍需手動重啟 `plasma-bootstrap`。

## 8. Z2 實機驗收結果（2026-11-30，source `dd767b51`）

| 項目 | 結果 |
|---|---|
| Exact-source kit | PASS：run 46346687577，kit sha256 `50727746…` |
| HTTP 部署 | **BLOCKED（既有缺陷）**：kit 的 `install_or_reuse_openocd` 在 Coordinator 之前拒絕，訊息為 `existing OpenOCD runtime content does not match the verified artifact`。原因是同一個 OpenOCD `runtime_id` 在不同 CI run 之間 build 出不同的 bytes。過程中沒有安裝任何東西，也沒有繞過檢查 |
| 本機部署新版 | **PASS**：PID 15453 → 29070，CLI 結束前已重啟；health 200；running code 一致；receipt 為 `restarted` |
| Site 2 B1→B3 | **BLOCKED**：HTTP 嘗試留下 `recovery_required` API 紀錄，Manager 回 `409 ppu_recovery_required` |
| Coordinator transaction rollback | **PASS**：`rolled_back`，沒有重啟，receipt 沒有被改寫 |
| 舊版本重新部署 | **PASS**：舊 kit 沒有自動重啟，照原契約手動重啟 |
| 最終狀態 | Z2 為 `0.2.1-7b473ff370b5`（等同 main）；FPGA、Active Set、Controller 不變；API 紀錄 `f1283b0c` 為 `recovery_required`（需 owner 決定恢復方式） |

完整紀錄見 [evidence](../evidence/bootstrap-restart-2026-11-30/README.md)。

另外，`test_ppu_user_bundle_v3.py::test_fpga_requires_explicit_load_and_separate_owner_privilege` 和其他
Bootstrap 測試一起跑時會失敗，main 上也一樣；單獨跑時會通過，與本 PR 無關。
