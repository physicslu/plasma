# PPU Bootstrap Upload Retention — Gate 1

- 狀態：**Gate 1 已核准**（2026-11-30，D1–D4 照建議）；實作見 §7。
- 日期：2026-11-30
- 基準：`main` `72ec99d2e`

## 1. 問題

PPU Bootstrap 收到的每個上傳（`POST /v1/uploads` → chunks → commit）都會永久留在
`/var/lib/plasma-bootstrap/uploads/`，產品裡沒有任何程式會刪除它們。

2026-11-30 在 Z2 實測：

| 項目 | 觀察 |
|---|---|
| 累積期間 | 2026-11-03 → 2026-11-30 |
| 上傳組數 | 70 組（每組 `<id>.json`、`<id>.tar.gz`、`<id>.tar.gz.sha256`） |
| 佔用 | 約 4.05 GB；Runtime 安裝包每個約 118 MB |
| 仍被引用 | 1 組（`deployment-api.json` 與 Coordinator journal 指向的 Active Set 上傳） |

owner 指示下，已用人工方式清除另外 69 組，並在刪除期間持有 `deployment.lock`。紀錄放在 evidence
目錄，本文不重複。其他狀態目錄都很小：`/opt/plasma/releases` 101 MB、`assets/staged`
46 MB、control-plane snapshot 1 份，所以這次只處理 uploads。

## 2. 現行生命週期（`main` 72ec99d2e）

| 階段 | 程式位置 | 是否讀上傳檔 |
|---|---|---|
| 建立、接收 chunk、commit | `scripts/ppu-bootstrap-service.py` `create_upload`、`append_chunk`、`commit_upload` | 寫入 |
| B2 admission | `admit_package`：任何已 commit 的 `upload_id` | 讀一次（驗證與 qualification） |
| B3 install | `start_bundle_install`：只接受**目前** `deployment-api.json` 中 `state=admitted` 且 `upload_id` 相同的上傳，TTL 為 `B2_ADMISSION_TTL_S` = 3600 s | 讀一次 |
| Runtime 部署 | `start_deployment`：任何已 commit 的 `upload_id` | 讀一次 |
| 恢復與 rollback | Coordinator 使用 control-plane snapshot、asset snapshot 和 `/opt/plasma/releases`，**不重讀上傳檔** | 否 |
| 用戶端 | `scripts/ppu_deploy_api.py` `upload()` 每次都建立新的上傳，從不重用舊的 `upload_id` | — |
| Manager | `plasma_manager/bootstrap.py` 只轉送請求，不存檔 | — |

結論：只有「目前紀錄引用的上傳」和「剛 commit、尚未送出 B2 或部署的上傳」有用途，其他
上傳在產品路徑上永遠不會再被讀。

## 3. 提案

在 Bootstrap service 內新增 `prune_uploads(paths)`。它在 `POST /v1/uploads` 的處理程式中執行，
時機是已持有 `mutation_lock`、建立新上傳**之前**。只有 uploads 會讓這個目錄成長，所以只需要這一個
觸發點。

### 3.1 保留規則（符合任一條就保留）

| 規則 | 內容 |
|---|---|
| R1 | `deployment-api.json` 的 `upload_id`，不論 state，包含 `admitted`、`recovery_required` |
| R2 | Coordinator journal `deployment.json` 的 `release_artifact` 所指向的上傳 |
| R3 | `state=receiving` 且 meta 檔 mtime 在 24 h 內：傳輸中的上傳 |
| R4 | `state=committed` 且 commit 在 `B2_ADMISSION_TTL_S`（1 h）內：已上傳、尚未送出的寬限期 |

其餘上傳整組刪除：`.json`、`.tar.gz`、`.tar.gz.sha256`、`.part`。

### 3.2 安全規則

- **Fail-safe**：`deployment-api.json` 或 journal 只要存在但無法解析，這次就完全不刪，只記 log。
- **只動自己的檔案**：只處理檔名符合 `UPLOAD_ID_RE` 的上傳；其他檔案、目錄和 symlink 一律不碰，
  也不跟隨 symlink。
- **不新增阻擋點**：清理失敗不影響上傳請求，`create_upload` 照常執行，只記 log。這符合 owner
  「不得新增 blocking check」的規則。
- **可稽核**：每刪一組上傳，就寫一行 log 到 journal，內容包含 `upload_id`、大小和 sha256。
- **不改 API**：HTTP API、wire format 和 response 都不變；Manager、Controller 和 CLI 也不用改。

### 3.3 不在範圍內

- `operator-recovery/` 備份、control-plane snapshot、`/opt/plasma/releases`、`assets/staged`
  和 `/lib/firmware`。
- Controller Side 和 Manager。
- 設定檔或可調參數：兩個 TTL 寫成常數；確實有需要時再另開 Gate 1。

## 4. 驗收

### 4.1 Host-only

新增 `software/python/tests/test_ppu_bootstrap_upload_retention.py`，涵蓋：

1. R1–R4 各自保留，未引用且超過期限的上傳會被刪除。
2. `deployment-api.json` 或 journal 損毀時一律不刪。
3. 非 UUID 檔名、目錄和 symlink 不受影響。
4. 清理丟出例外時，`create_upload` 仍然成功。
5. 用 HTTP handler 跑完整的 upload → commit → 第二次 upload，第一個上傳在 R4 期限內仍保留，
   超過期限後被刪除。
6. 現有 Bootstrap、deployment 相關測試全部通過，包含 `test_ppu_deploy_api_host.py` 和
   `test_ppu_bootstrap_deployment.py`。

### 4.2 Z2 實機（本 Gate 1 核准後即授權執行）

1. 從本分支 build Z2 PS kit，用 `plasmactl deploy z2-ps` 部署 Runtime；Bootstrap 隨 control plane
   一起更新。這次部署是本機 release artifact，不經過 uploads。
2. 用 Manager 的 Bundle B1→B2→B3（`mode=activate`、`fpga_load=false`），對**目前已啟用的
   Site 2 Set** 做兩次。這只是 Active Set 指標的操作，不載入 FPGA，也不燒錄 DUT。
3. 預期結果：
   - 第一次上傳時，目前引用的 `93b8b41f…` 保留（R1）。
   - 第二次上傳時，`93b8b41f…` 已不再被引用且超過 1 h，因此被刪除；第一次的上傳仍被 R1 保留。
   - journal 留有刪除紀錄。
4. Post-check：
   - Bootstrap、server、site-worker 和 web 服務都在運作。
   - Active Set 不變，FPGA Manager 為 `operating`，Root journal 為 IMAGE。
5. Rollback：用 `plasmactl deploy z2-ps` 部署回目前的 `0.2.1-60ecfb3681bc` kit。

## 5. 估計

- 正式碼：約 +60 行，全部在 `scripts/ppu-bootstrap-service.py`。
- 測試：約 +150 行，一個新測試檔。
- 文件：本文件，完成後補上實測結果。

## 6. 請 owner 決定

| # | 問題 | 建議 |
|---|---|---|
| D1 | 已 commit、尚未送出的寬限期 | 1 h，與 `B2_ADMISSION_TTL_S` 一致 |
| D2 | 傳輸中（receiving）上傳的保留期 | 24 h |
| D3 | 觸發點 | 只在建立新上傳時，不加背景排程 |
| D4 | §4.2 Z2 實機驗收與部署 | 包含在本 Gate 1 |

## 7. 實作

owner 裁決：D1 = 1 h、D2 = 24 h、D3 = 只在建立新上傳時清理、D4 = 包含 Z2 實機驗收。

- `scripts/ppu-bootstrap-service.py`
  - `prune_uploads(paths, now=None)`：實作 §3.1 的 R1–R4 與 §3.2 的安全規則。
  - `_referenced_upload_ids(paths)`：讀出 R1、R2 引用的上傳；任一紀錄無法解析就拋出例外。
  - `BootstrapHTTPServer.prune_stale_uploads()`：在 `POST /v1/uploads` 處理程式中、`create_upload`
    之前呼叫，此時已持有 `mutation_lock`。有部署執行緒正在跑時跳過；任何例外只寫 log，不影響上傳。
  - 常數 `UPLOAD_RECEIVING_RETENTION_S` = 24 h、`UPLOAD_COMMITTED_GRACE_S` =
    `B2_ADMISSION_TTL_S`。
- 實作時補上的細節：
  - **沒有 `.json` 的殘留檔案**：例如上次清理中途中斷。這類檔案適用 24 h 規則，以最新的 mtime 計算。
  - **刪除順序**：先刪 payload，最後刪 `.json`，所以中斷後留下的殘組會在下一次清理時處理掉。
  - **meta 無法解析**：只影響那一組上傳（改用 24 h 規則），不會讓整次清理停下。
- 測試：`software/python/tests/test_ppu_bootstrap_upload_retention.py`，共 16 項。HTTP 整合測試沿用
  `test_ppu_bootstrap_request_auth.py` 已驗證身分的真實服務 fixture。

## 8. Z2 實機驗收（2026-11-30）

| 步驟 | 結果 |
|---|---|
| 部署 | Kit run 46341755773（source `7b473ff3`），用 `plasmactl deploy z2-ps` 部署 Runtime `0.2.1-7b473ff370b5`，PASS |
| Bootstrap 重啟 | Runtime 部署只更新磁碟上的 `/opt/plasma/bootstrap/ppu-bootstrap-service.py`，**不會重啟** `plasma-bootstrap`。另外執行 `systemctl restart plasma-bootstrap` 後，新程式碼才生效。 |
| 第 1 輪 B1→B3 | `fpga_load=false`，對 Set `f1750add`。新上傳 `3dee4a67…`；舊的 `93b8b41f…` 當時仍被部署紀錄引用，因此保留（R1）。B3 `succeeded`，`already_active=true`，Gen 32。 |
| 第 2 輪 B1→B3 | 新上傳 `cbbf94fa…`；`93b8b41f…` 已不被引用且超過 1 h，被刪除，journal 記錄 `plasma-bootstrap upload pruned: upload_id=93b8b41f… state=committed bytes=66624 sha256=f1750add…`。`3dee4a67…` 在 1 h 寬限期內，保留（R4）。B3 `succeeded`，Gen 32。 |
| Post-check | 服務四個都在運作；Root IMAGE（`plasma-swd-opp-cd216fca3509.bin`）；FPGA Manager `operating`；沒有 OpenOCD；Active Set 不變；沒有載入 FPGA，也沒有燒錄 DUT。 |

Z2 目前執行的是本分支（未合併）。Rollback：用 `plasmactl deploy z2-ps` 部署回 `0.2.1-60ecfb3681bc` kit，再重啟 `plasma-bootstrap`。

觀察：「Runtime 部署不會重啟 Bootstrap」是既有行為，不在本 Gate 範圍內，所以沒有修改。之後修改 Bootstrap 程式碼的部署都需要另外重啟服務。
