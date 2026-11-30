# OpenOCD runtime artifact 可重現性與 build 身分 — Gate 1

- 狀態：**Gate 1 提案，等待 owner 核准**；本 PR 目前只有文件，沒有實作。
- 日期：2026-11-30
- 基準：`main` `266ed0c79`

## 1. 問題

PR #1582 的 Z2 實機驗收中，經 Manager 的 HTTP Runtime 部署在 Coordinator **之前**就失敗了：kit 的
`plasmactl z2-ps` 執行 `install_or_reuse_openocd` 時拒絕，訊息為
`existing OpenOCD runtime content does not match the verified artifact`。

這個失敗會讓 API 紀錄卡在 `recovery_required`，Manager 隨之擋住 z2 的所有維護和 Batch；當時要靠 #1583
的 operator recovery 才能解開。

只要條件沒有改變，**每一次** HTTP Runtime 部署都會重現同樣的失敗。本機 `plasmactl deploy` 不帶 OpenOCD
artifact，所以不受影響。

## 2. 事實（2026-11-30 實測與程式碼）

### 2.1 Z2 和 kit 的 OpenOCD payload 差異

兩邊的 `runtime_id` 都是 `0.12.0-9ea7f3d647c8`：

| 檔案 | Z2（2026-10-15 build） | Kit（2026-11-28 build，run 46346687577） |
|---|---|---|
| `bin/openocd` | `70d638eb…`，banner `(2026-10-15-00:32)` | `7d1243f0…`，banner `(2026-11-28-15:36)` |
| `share/openocd/scripts/target/stm32f103xl.cfg` | **不存在** | 存在（`d6adb59a…`） |
| 其他 893 個檔案 | 相同 | 相同 |

更正：#1582 的 evidence 和 PR 描述曾寫「6 個 xilinx cfg 不同」，這是錯的。Z2 那一側的路徑在 pty SSH
擷取時被遮蔽成 `***`，sha 其實完全相同，只是路徑比對不上。本 PR 會一併更正 #1582 的 evidence。

### 2.2 根本原因

1. **Build recipe 改了，身分沒有改**。commit `8ddefc3b0`（2026-11-28）讓 build 腳本把
   `stm32f103xl.cfg` 裝進 payload，但 `release/openocd.json` 的 `runtime_id` 只由 OpenOCD 版本加原始碼
   commit 組成，沒有跟著改。結果是同一個 `runtime_id`，payload 卻不同。
2. **Binary 不可重現**，原因有三：
   - OpenOCD `src/Makefile.am` 以 `-DPKGBLDDATE="`date +%F-%R`"` 把 build 時間寫進 binary，而且不理會
     `SOURCE_DATE_EPOCH`。
   - Docker base image `ubuntu:22.04` / `arm32v7/ubuntu:22.04` 只用 tag，沒有鎖 digest。
   - `apt-get install` 沒有鎖定套件版本。
3. **CI 快取讓問題時有時無**。快取 key 包含 recipe 檔案的 hash；recipe 改變或快取被 GitHub 清掉（7 天沒用）
   時就會重新 build，產生不同的 bytes，`runtime_id` 卻不變。
4. **安裝端是正確的 fail-closed**。`openocd-runtime.py install` 發現目標目錄已存在但內容不同時拒絕，避免
   覆寫可能正在使用中的 engine。這個行為應該保留。

### 2.3 影響範圍

- **`runtime_id` 不能改**：它被 Catalog 的 provenance、software qualification、provider registry 和許多研究
  驗證器使用（`openocd_provider_registry.py`、`openocd_software_qualification.py`、
  `backend_provenance.py`、`validate_stm32f103_openocd_real_binary.py` 等），而且多數是當作「OpenOCD
  原始碼身分」。改了它會牽動整套 Catalog 證據。
- **安裝目錄等於 build prefix**：build 時 `--prefix` 就是安裝目錄，script 的預設搜尋路徑會編進 binary。
  所以安裝目錄必須在 build **之前**就確定，不能用 build 之後才算得出來的 payload hash 命名。
- **Runtime 依 evidence 找 binary**：Runtime 和 `plasmactl` 透過 `/opt/plasma/install/openocd-runtime.json`
  的 `binary` / `scripts_root` 找到 OpenOCD，不是寫死的目錄名稱。
- **Site engine 不受影響**：Site engine（`plasma_swd` 的 `0.12.0-5088db4c9154-plasma-swd-…`）是另一個
  engine，這次不會動到。
- **Bundle 不受影響**：Active Set 的 `openocd-platform-reference` package 不鎖定 OpenOCD binary。

## 3. 提案

### 3.1 Build 身分：`build_revision` 和 `install_id`（`runtime_id` 不變）

在 `release/openocd.json` 新增兩個欄位：

- `build_revision`：整數，從 2 開始。因為 `8ddefc3b0` 已經改變了 payload，所以這次直接用 2。
- `install_id`：`build_revision` 為 1 時等於 `runtime_id`（legacy）；大於 1 時為
  `<runtime_id>-b<build_revision>`。這次是 `0.12.0-9ea7f3d647c8-b2`。

以下全部改用 `install_id`：

- `install_root`：`/opt/plasma/programming-engines/openocd/<install_id>`
- Build 的 `--prefix`
- Artifact 檔名：`plasma-openocd-<install_id>-linux-<arch>.tar.gz`
- `openocd-runtime.py install` 的目標目錄

`runtime_id`、`source_commit`、`version` 都不變，Catalog 不受影響。

不同 build 會安裝到不同的目錄。新 payload 安裝在舊目錄**旁邊**，絕不覆寫，舊目錄保留以便 rollback。
evidence 改指向新的 binary。

### 3.2 Payload 鎖定與 CI drift 檢查

- **鎖定**：`release/openocd.json` 新增 `payload_sha256: {"armv7l": "…", "x86_64": "…"}`，記錄這個
  `install_id` 的預期 payload。
- **CI 檢查**：`z2-ps-release.yml` 的 OpenOCD job，不論快取是否命中，都比對 artifact 的
  `payload_sha256` 和鎖定值。不一致時明確失敗，並提示「recipe、toolchain 或來源改變了 payload，請調高
  `build_revision` 並更新鎖定值」。
- **新增 contract test**：`install_id` 的組成規則、build prefix 與 `install_root` 一致、artifact 名稱、
  鎖定值格式。

這是一個**新的 blocking CI 檢查**，見 D2。

### 3.3 可重現 build

- **固定 build 日期**：設定 `SOURCE_DATE_EPOCH` 為 OpenOCD 原始碼 commit 的時間。build 前用 `sed` 把
  `src/Makefile.am` 的 `date +%F-%R` 換成依 `SOURCE_DATE_EPOCH` 產生的固定日期；這只改 build 腳本，不
  fork OpenOCD。
- **鎖定 base image**：兩個架構的 base image 都改用 `@sha256:` digest。
- **鎖定套件**：apt 改用 `snapshot.ubuntu.com` 某個固定時間點的 snapshot（x86_64 用 `ubuntu`，armhf 用
  `ubuntu-ports`）。如果實作時確認 armhf 沒有 snapshot 可用，就記為殘留風險，只做前兩項。
- **快取 key**：`OPENOCD_TOOLCHAIN_EPOCH` 改成包含 image digest 和 snapshot 時間點。
- **驗證可重現**：`workflow_dispatch` 新增「略過快取、build 兩次並比對 payload」的選項，在本 Gate 內跑一次，
  兩個架構都要符合。

### 3.4 其他

- 安裝端的 fail-closed 行為保持不變。
- 更正 #1582 evidence 和 `bootstrap-restart-on-deploy-gate1-20261130.md` §8 中「xilinx cfg 不同」的誤判。
- 不在範圍內：清理 Z2 上舊的 OpenOCD 目錄、`plasma_swd` Site engine、Catalog 研究資料。

## 4. 驗收

### 4.1 Host-only 與 CI

1. `openocd-runtime.py`：
   - 相同 `install_id` 和 payload：直接重用。
   - 不同 `install_id`：安裝在新目錄，舊目錄完全不動，evidence 指向新的 binary。
   - 相同 `install_id` 但 payload 不同：仍然拒絕。
   - legacy 的 revision 1 維持原本的路徑。
2. Contract test 涵蓋 `install_id`、prefix、artifact 名稱和 payload 鎖定。
3. 現有 OpenOCD、`plasmactl` 和 Catalog provenance 相關測試全部通過。
4. CI 可重現性驗證：兩個架構各 build 兩次，payload sha 相同，並等於 `release/openocd.json` 的鎖定值。

### 4.2 Z2 實機（本 Gate 1 核准後即授權執行）

1. 事前確認：沒有進行中的 Batch、Reservation 或 OpenOCD。
2. **經 Manager 以 HTTP 部署**本分支的 kit。預期結果：
   - 新增 `0.12.0-9ea7f3d647c8-b2` 目錄，舊的 `0.12.0-9ea7f3d647c8` 不動。
   - evidence 指向新 binary，新目錄中有 `stm32f103xl.cfg`。
   - 部署結果為 `succeeded`。
   - 這同時是 #1582 的 HTTP 延遲重啟驗收：receipt 為 `scheduled`，約 15 秒後變成 `restarted`；用戶端
     沒有誤判，也沒有重送 POST。
3. Site 2 B1→B3（`fpga_load=false`），以及 Site 2 E/P/V 一次，確認 Runtime 和 Site engine 正常。
4. Post-check：Root、FPGA、Active Set 和 Controller 都不變。
5. Rollback：用本機 `plasmactl deploy z2-ps` 部署回 `0.2.1-7b473ff370b5`。evidence 會指回舊目錄，兩個目錄
   都保留。

## 5. 估計

- 正式碼約 +100 行：`scripts/openocd-runtime.py`、`scripts/build-openocd-runtime.sh`、
  `release/openocd.json`、`z2-ps-release.yml`。
- 測試約 +150 行。
- 文件：本文件，加上 #1582 evidence 的更正。

## 6. 請 owner 決定

| # | 問題 | 建議 |
|---|---|---|
| D1 | build 身分做法 | `build_revision` 加上 `install_id = <runtime_id>-b<N>`，`runtime_id` 不變，這次為 b2 |
| D2 | CI payload drift 檢查要不要 blocking | 要：只在 `z2-ps-release` 的 OpenOCD job 檢查；不一致時失敗並提示調高 revision |
| D3 | 可重現 build 做到哪 | `SOURCE_DATE_EPOCH` 加鎖 image digest 加 apt snapshot；armhf 沒有 snapshot 時記為殘留 |
| D4 | Z2 實機驗收 | 包含：HTTP 部署（同時完成 #1582 的 HTTP 驗收）、Site 2 B1→B3 和 E/P/V 各一次、rollback |
