# Bootstrap restart on Runtime deploy — Z2 physical acceptance (2026-11-30)

- PR #1582；設計：[Gate 1](../../development/bootstrap-restart-on-deploy-gate1-20261130.md)
- Exact source：`dd767b51182d12e3243c8db5e7cbd5056f678bb9`
- Kit：Z2 PS release run 46346687577，`plasma-z2-ps-kit-0.2.1-dd767b51182d.tar.gz`，sha256
  `5072774663a6ffb204db64547d853ec2fc3ffcfe0bc7d655ffc749a95d993d0e`
- 舊版已驗證 kit：`0.2.1-7b473ff370b5`（PR #1581，程式碼等同 main `97d6a7e89`）

## 結果

| 項目 | 結果 |
|---|---|
| 1 Exact-source kit | PASS |
| 2–4 HTTP 部署（經 Manager） | **BLOCKED**：既有缺陷，見下文 |
| 5 本機部署回舊版 | 起點即為 `7b473ff3`（HTTP 嘗試沒有改動任何東西），第 8b 步再部署一次 |
| 6 本機部署新版、同步重啟 | **PASS** |
| 7 Site 2 B1→B3 | **BLOCKED**：被第 2 步留下的 API 紀錄 fence 擋下 |
| 8a Coordinator transaction rollback | **PASS**：沒有自動重啟 |
| 8b 舊版本重新部署 | **PASS**：舊 kit 沒有這個功能，照原契約手動重啟 |
| 9 Post-check | PASS；有一項殘留，見下文 |

## 事前檢查

- **Z2**：
  - Runtime 為 `0.2.1-7b473ff370b5`，Bootstrap PID 15453（10:40:59 起）。
  - Root IMAGE `plasma-swd-opp-cd216fca3509.bin`，FPGA `operating`，Manifest `060abac3`。
  - Active Set Gen33 `bfc22721`：11:19–11:20 另一個已結束的 Site 2 Batch `2d9b4223`（PASS）啟用的。
- **SWPC**：沒有進行中的 Batch、Reservation 或 OpenOCD；Controller 為 `8323b2d436a7`，沒有升級。

## HTTP 部署（第 2–4 步）— BLOCKED

- **執行**：經 Manager 以 1 MiB chunk 上傳 113 次並 commit，然後**只送一次**部署 POST，transaction 為
  `f1283b0c91e9449aa624c69f0f42cf8b`。之後持續唯讀 GET 輪詢。
- **結果**：約 40 秒後變成 `recovery_required` / `coordinator_result_unreconciled`。
- **錯誤**：kit 的 `plasmactl z2-ps` 在 Coordinator **之前**的 `install_or_reuse_openocd` 步驟拒絕：
  `openocd-runtime: existing OpenOCD runtime content does not match the verified artifact`（exit 2）。
- **原因**：Z2 上的 `0.12.0-9ea7f3d647c8` 是 2026-10-15 build 的；kit 內 `runtime_id` 相同的 artifact 是
  2026-11-28 重新 build 的。兩者差在 `bin/openocd`（banner 內嵌 build 時間，以及隨之改變的 GNU build-id），
  以及 11/28 build 新增的 `target/stm32f103xl.cfg`。（**更正，#1584**：原本寫「6 個 `scripts/cpld/xilinx-*.cfg`
  不同」是錯的，那是 pty SSH 擷取時 `xilinx` 被遮蔽造成路徑比對失敗的假象，這些檔案的 sha 完全相同；
  詳見 [#1584 Gate 1](../../development/openocd-artifact-reproducible-gate1-20261130.md) §2。）
  OpenOCD artifact 在不同 CI run 之間不可重現，但 `runtime_id` 相同；HTTP（kit）路徑
  一定會帶 `--openocd-artifact`，所以必定失敗。本機 `plasmactl deploy` 不帶這個參數，因此不受影響。
- **證明沒有安裝任何東西**：
  - Coordinator journal 仍是之前的 Bundle transaction `c8220e64`（`asset_set_active`）。
  - release 和 control plane 都沒變，所有服務 PID 都沒變。
- **未繞過**：沒有替換 OpenOCD、修改 artifact 或改走其他路徑，也沒有把它當作 HTTP PASS。

**殘留影響**：這筆 `recovery_required` API 紀錄會讓 Manager 對 Z2 回
`409 ppu_recovery_required`，擋住**所有 Platform 維護和 programming Batch**（第 7 步就是因此被擋）。既有
恢復路徑都不適用：

- `ppu-bootstrap-preinstall-recovery.py` 只接受特定幾種 kit 驗證拒絕的字串。
- `/v1/deployment/reconcile` 只處理已經 `runtime_active` 的 Runtime transaction。

所以需要 owner 決定，見 PR 的 Gate 2 報告。

## 本機部署新版（第 6 步）— PASS

用 `plasmactl deploy z2-ps` 部署 `0.2.1-dd767b51182d`，Coordinator transaction 為
`be249799-ad9c-4cd5-952f-d963fed4a236`。

| 項目 | 結果 |
|---|---|
| Bootstrap PID | 15453 → 29070，`ActiveEnterTimestamp` 11:33:55 |
| CLI 結束時間 | 11:34:05（重啟在 CLI 結束前完成） |
| `/v1/health` | 200 `{"service":"plasma-ppu-bootstrap"}` |
| Running code | PID 29070；5 個常駐檔的 sha 等於 `/opt/plasma/bootstrap` 中已安裝的檔案 |
| Receipt | `state=restarted`、`mode=local`、`basis=changed_files`（舊服務沒有 running-code 紀錄）、`release_id=0.2.1-dd767b51182d`、`control_plane_manifest_sha256=0e916733…` |
| 經 Manager 查詢 | `bootstrap.bootstrap_restart.state=restarted`、`after_pid=29070` |
| 相容欄位 | `bootstrap_service_restart_required=true`（與原本相同） |
| 服務 | 6 個都 active |

## Coordinator transaction rollback（第 8a 步）— PASS

用新版 deployment tool，對舊 release `7b473ff3` 執行 deploy 並加上既有的 HIL 專用參數
`--qualification-fail-health-check`。

- **部署結果**：`deploy_rc=2`；journal `f2646496` 為 `rolled_back` / `activation_failed_rolled_back`。
- **還原狀態**：`/opt/plasma/current` 和 control plane（`be249799`）都還原回 `dd767b51`。
- **沒有自動重啟**：Bootstrap PID 仍是 29070；receipt 的 sha256 前後相同（`53783064…`），沒有被改寫。

## 舊版本重新部署（第 8b 步）— PASS

- **部署**：用 `7b473ff3` kit 的 `plasmactl deploy z2-ps` 部署回 `0.2.1-7b473ff370b5`，結果 PASS，
  `bootstrap_service_restart_required=true`。
- **沒有自動重啟**：舊 kit 沒有這個功能，PID 仍是 29070。
- **手動重啟**：照原有契約手動 `systemctl restart plasma-bootstrap`，PID 變成 30187，health 200。

這一步是「部署一個舊版本」的**新 transaction**，和第 8a 步由 Coordinator 在失敗時自動還原的 rollback 不同。

## 最終狀態（第 9 步）

- **Runtime**：`/opt/plasma/current` 為 `0.2.1-7b473ff370b5`（程式碼等同 main），Bootstrap PID 30187。
  6 個服務都 active。
- **FPGA**：Root IMAGE 和 FPGA `operating` 不變，Manifest `060abac3` 不變，沒有重新載入 FPGA。
- **Active Set**：Gen33 `bfc22721`，不變。Golden、Catalog、Profile 和 Controller 都沒有改動。
- **Journal**：Coordinator 為 `b3b7e621`，`runtime_active`。
- **API 紀錄**：`f1283b0c` 仍為 `recovery_required`（殘留，見上文）。
- **其他**：沒有 OpenOCD，也沒有 Reservation。

## Race condition regression（host-only）

`software/python/tests/test_ppu_bootstrap_restart_on_deploy.py`：

- `test_restart_guard_and_http_admission_are_mutually_exclusive`：用真實 Bootstrap HTTP 服務驗證，Guard
  持有 fence 時 POST 回 503，而且沒有任何副作用；放開後 POST 恢復成功。
- `test_deployment_worker_holds_the_fence_until_its_record_is_written`。
- `test_request_in_flight_makes_the_guard_wait_not_restart`。
- `test_http_deploy_schedules_a_transient_timer_outside_the_service`：record 仍在進行中時，Guard 不持鎖等待。
