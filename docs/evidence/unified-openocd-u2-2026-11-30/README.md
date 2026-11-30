# U2 Unified OpenOCD Engine — 部署、Selection、Rollback 與 Physical HIL（2026-11-30）

- **範圍：** U2 Gate 1（Owner 2026-11-30 批准，含 Q6：部署＋HIL）。PR #1590。
- **Candidate：** branch HEAD `ce48e5955950`（`77177fe07` U2 實作 + merge `origin/main` `79285917e`）。
  Kit 由 `workflow_dispatch` 在該 HEAD 建置：run `46412658954`，`plasma-z2-ps-kit-0.2.1-ce48e5955950.tar.gz`
  sha256 `b189e3e854373ea28d69ce1c67af1a191608297c3c68522a14307f83ad463f83`（sidecar 相符）；PPU release archive `5f447941…`。
- **Engine：** Kit 內唯一 Engine `plasma-openocd-0.12.0+dev-5088db4c9154-34adfdc96611923b-linux-armv7l.tar.gz`，
  artifact sha256 `1cbcf85c2342c50a84d480655da8b6d2f15b8824ee80dbd1628c1b85d1fceafe` == `release/plasma-openocd-engine-artifacts.json` ARMv7 pin。
  CI 沒有重新編譯：還原 main 的 sealed compile（run `46407621157`，`build_inputs_sha256` `6c6ae8ec…`），只重新封裝並 `check-pin`。
- **未變更：** FPGA RTL／Register Map、Native SWD Driver、Root Guard、Active Set（gen 33）、Control Station、`release/openocd.json`。
  Z2 既有 Engine 目錄全部保留（未刪除）。
- 原始紀錄：SWPC 本機 evidence 目錄 `plasma-evidence/unified-openocd-u2-20261130/`（不入庫）。

## 結果總表

| ID | 項目 | 結果 |
|---|---|---|
| D1 | Manager HTTP 部署（單次 POST、唯讀輪詢） | **PASS** tx `05417da17b134db8a5a40465c65be40a`（coordinator `2ef5e2b5…`），143.7 s `succeeded`；POST 計數 uploads 1 / chunks 114 / commit 1 / deployments 1；無 OUTCOME_UNKNOWN |
| H0 | Engine Selection identity | **PASS** 見下 |
| H1 | Site 1／Site 2 DPIDR | **PASS** 兩個 Site 皆 `0x1ba01477`（Unified binary banner） |
| H2 | Site 2 E/P/V + Read | **PASS** E/P/V batch `125bbef8` 10.2 s，safe_off；Read 64 KiB batch `b2bcd38d`，前 62 800 B == image，Plan match，NO_RESET |
| H3 | Sites 1+2 並行 ×5 | **PASS** 10/10（`cc3487c5` 66.4 s 在 SSH 掃描負載下；乾淨重測 `d4b76a9a` 52.6 s） |
| H4 | SAFE_OFF／Job Binding／FPGA Image | **PASS** Receipt `safe_off_state=VERIFIED`、job binding／plan／image asset expected == observed、`adapter_khz=2000`；FPGA image `z2-swd-opp-v1-cd216fca3509`（firmware `c48624ec…`）未變 |
| H5 | Native SWD 效能 | **無 Engine 退化**；見「效能」 |
| H6 | 交易 Rollback 後燒錄回歸 | **PASS** 見下 |
| H7 | Engine-only（Local plasmactl、同 Release 重部署）後回歸 | **PASS** 見下 |
| H7 | Runtime-only（HTTP）後回歸 | **PASS** 見「Runtime-only Upgrade」 |
| G | Gateway `openocd-control-plane` 診斷 | **PASS** Site 1／2 經 Manager relay：Selected Engine `…34adfdc96611923b`、binary `d7321624…`、Tcl RPC `version`、dummy、行程已停止 |

## H0 Engine Selection

| | 部署前 | 部署後 |
|---|---|---|
| Runtime | `0.2.1-731db3b95c19` | `0.2.1-ce48e5955950` |
| `openocd_root` | `…/0.12.0-5088db4c9154-plasma-swd-b8a7db670649-fdfb24a3f543`（手動安裝的 Native，manifest v1） | `…/0.12.0+dev-5088db4c9154-34adfdc96611923b`（Unified，manifest v3） |
| `openocd_sha256` | `b8a7db67…0f861` | `d7321624e3819b7844dcb7675cc620efd68e9c0ea546025983cf38d53c8b0369`（== pin `binary_sha256`） |
| `admission_sha256` | `fdfb24a3…ed7d` | `fdfb24a3…ed7d` |
| Driver／ABI／SWCLK | `plasma_swd` 5／2000 kHz | `plasma_swd` 5／2000 kHz（保留） |
| record sha256 | `752d4d167a0a…b931f` | `007e7553df49…b538` |

- Engine 交易紀錄 `/var/lib/plasma-bootstrap/deployment-engine-selection.json`：`state=committed`、
  `previous.sha256=752d4d16…`（完整 bytes 以 base64 保存）、`selected.sha256=007e7553…`、與 coordinator 同一 transaction id。
- `plasmactl status z2-ps`：`OpenOCD: 0.12.0+dev-5088db4c9154-34adfdc96611923b (0.12.0+dev; binary d7321624e381; plasma_swd ABI 5; 2000 kHz)`。
  `plasmactl verify z2-ps` PASS（Selection READY，manifest v3）。
- 不再寫入或讀取 `install/openocd-runtime.json`（Z2 上舊檔 14:27 保留未動）。`ldd`：libusb-1.0、libgpiod.so.2、libudev 皆解析。
- **Site Worker 真的執行 Unified binary：** OpenOCD evidence banner 在部署前全為 Native
  `0.12.0+dev-g5088db4-dirty (2026-11-03-16:34)`，部署後為 Unified 固定 build date `(2026-10-21-21:26)`；
  CPU trace 的 `/proc/<pid>/exe` 也指向 `…34adfdc96611923b/bin/openocd`。

## H6 交易 Rollback（真實 Z2）

1. 以 Root 工具 `ppu_site_engine.py select <Native> --restart`（Job gate 下）明確切回舊 Native：record sha 回到 `752d4d16…`（與部署前位元組相同）。
2. 以 Kit 內 coordinator 本機部署同一 Release，`--openocd-engine-id <Unified> --qualification-fail-health-check`：
   交易切到 Unified 後 health check 失敗 → coordinator `e4142ac0…` `rolled_back`／`activation_failed_rolled_back`；
   Selection 還原為 `752d4d16…`；Engine 交易紀錄 `restored`／`activation_rolled_back`；服務全部 active。
3. 回歸（舊 Native）：Site 2 E/P/V `e573ff14` 10.8 s PASS；2-Site×5 `d5ff831e` 10/10 48.9 s PASS。
   （第一次提交在 Runtime 重啟期間被 Manager 於 admission 前拒絕：BLOCKED、0 attempts、`ADMISSION_PPU_STATE_UNREADABLE`，結果確定；z2 ready 後以新 Batch 提交。）

## H7 Engine-only 升級（Local plasmactl、同 Release 重部署、Artifact Reuse）

在 Z2 上以 Kit 的 `plasmactl deploy z2-ps` 重部署同一 Release `0.2.1-ce48e5955950`：
- `openocd-runtime.py install --require-unified` → `reused: true`（未重裝、未重寫）。
- 交易 `1e479579…`：`engine_selection.changed=true, switched=true`，`752d4d16…` → `007e7553…`（與首次部署位元組相同）；Runtime 不變；verify PASS。
- 回歸：Site 2 `21381509` 10.4 s PASS；2-Site×5 `ae283276` 10/10 51.4 s PASS。

## 效能（H5）

基準：Site 2 E/P/V 11.2 s；Sites 1+2 ×5 49.7 s（#1586）。條件相同：STM32F103C8T6、`plasma-blue-pill-cdc-v0.2.bin`（`e691ab23…`）、2000 kHz、同一 Profile、同一 FPGA Image；A/B 期間只切換 Engine selection，Release 相同。

| Batch（2-Site×5，無額外負載） | Native | Unified |
|---|---|---|
| 秒數 | 49.5（B0）、48.9（H6）、48.7、51.2 → 平均 49.6 | 52.6（H3b）、51.4（H7）、52.0、49.0 → 平均 51.3 |

Single Site：Native 10.0／10.8 s，Unified 10.2／10.4 s。

Z2 Site Worker 逐 Job 計時（平均）：

| | openocd_ms | admission_ms | worker_run_ms |
|---|---|---|---|
| Native 2-Site×5（B0／H6） | 4444／4479 | 2034／2067 | 7354／7331 |
| Unified 2-Site×5（H3b／H7） | 4504／4492 | 2082／2065 | 7436／7451 |

`/proc` CPU 取樣（相同 tracer 負載）：每個 OpenOCD 行程 CPU 2.62 s（Unified）vs 2.64 s（Native），壽命 4.60 vs 4.58 s；
該組 batch 反而 Unified 56.6 s < Native 61.2 s。

**判定：** Engine 本身（OpenOCD 時間、CPU、行程壽命）沒有差異，不判定為 Native SWD 效能退化。2-Site batch 平均差 1.6 s（約 3%）
落在 run-to-run 變異範圍內（兩組範圍重疊），差異出現在 Worker 之外（Runtime 前置 phase 與 Manager Repeat 排程），
沒有證據歸因到 Engine；列為殘餘觀察（NOT_ATTRIBUTED）。H3 的 66.4 s 是同時執行 SSH `sudo` 掃描造成的負載（各 phase 同步變慢）。

## Runtime-only Upgrade（HTTP，Engine 不變）

- Kit：`3fb0d5a89e9b`（本 PR docs commit；run `46418421186`，Kit sha256 `d92231ed913cc561d1b6e0aee1d5947855b14fa2937252dcf6b3a0d2e505c687`）。
  CI 同樣未編譯（sealed compile → repackage → `check-pin`），Engine artifact `1cbcf85c…` 不變。
- Manager HTTP 部署 tx `504545d752fc4361b3dee599ff7b4edc`（coordinator `09bc9ea5…`），135.3 s `succeeded`，單次 deployments POST。
- Runtime `0.2.1-ce48e5955950` → `0.2.1-3fb0d5a89e9b`；Engine 已安裝 → reuse；selection record `007e7553…` 位元組與 mtime 都未變，
  Engine 交易紀錄仍是前一個交易（沒有寫入、沒有切換）。
- 回歸：Site 2 `761e4ddc` 10.4 s PASS；2-Site×5 `f6acc172` 10/10 50.4 s PASS。事後 z2 ready、0 Job、Reservation NONE、Site 1/2 idle。
- 這個 Kit 相對於前一個 Release 只有文件變更（功能上為 no-op），只用於驗收 Runtime-only 路徑。

**Z2 目前狀態：** Runtime `0.2.1-3fb0d5a89e9b`、Selected Engine Unified `0.12.0+dev-5088db4c9154-34adfdc96611923b`（record `007e7553…`）。
Rollback：Runtime `0.2.1-731db3b95c19` + Native selection record `752d4d16…`（舊 Native 目錄保留，可由交易或 `ppu_site_engine.py select` 明確選回）。

## 範圍與限制

- 本次 HIL 證明 Unified engine 在 Site 1／2 的 STM32F103C8T6 E/P/V/R、並行與 SAFE_OFF；不自動轉移或提升任何 L2/L3 Qualification（U3／U6）。
- 未在實機執行「中斷交易復原」與 Fresh Install（Host-only 驗收涵蓋：`test_unified_engine_deployment_transaction.py`）；不清除 Z2。
- `#1583` preinstall-recovery 未觸發（部署未失敗）；pre-install 拒絕的 exit 3／mutation=false 契約由 Host-only 測試涵蓋。
