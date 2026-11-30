# OpenOCD engine artifact：可重現、可搬移、內容導向身分 — Gate 1

- 狀態：**Gate 1 已核准（owner 2026-11-30，含三次修訂）**；已實作，進入 Gate 2 前的 CI 驗證。
- 範圍：可重現 build、artifact identity、artifact 重用、relocatability、安全部署契約，以及上游完整性與擴充
  命名。**不**做 IC Support 架構重構，**不**合併、部署或操作 SWPC、Z2、FPGA、DUT。
- 基準：`main` `266ed0c79`；PR #1584

## 1. 問題

經 Manager 的 HTTP Runtime 部署會在 Coordinator 之前失敗，訊息為
`existing OpenOCD runtime content does not match the verified artifact`。原因是同一個 `runtime_id`
`0.12.0-9ea7f3d647c8` 對應到不同的 payload。kit 的 OpenOCD 拒絕回傳 exit 2，worker 無法證明部署沒有執行，
只好記成 `recovery_required`，Manager 隨之擋住 z2 的所有維護和 Batch；當時要靠 #1583 的 operator
recovery 才能解開。

## 2. 調查（不預設來源）

### 2.1 樣本

兩份 armv7l artifact 都直接從 CI 下載原檔比對，**不**經由 Z2：

- **10/15 build**：當天的 artifact 已過期。11/16 的 artifact（run 43804797883）在 11/16–11/28 間 recipe
  不變、命中快取，內容就是 10/15 那一份 build：`bin/openocd` sha `70d638eb…`、banner `2026-10-15-00:32`，
  和 Z2 上安裝的相同。
- **11/28 build**：kit run 46346687577 內的 artifact。

### 2.2 結果

| 項目 | 結果 |
|---|---|
| Payload 檔案 | 10/15 有 894 個，11/28 有 895 個 |
| 6 個 `cpld/xilinx-*.cfg`，以及 `fpga/xilinx-dna.cfg`、`fpga/xilinx-xadc.cfg`、`target/xilinx_zynqmp.cfg` | **全部相同** |
| 新增檔案 | `target/stm32f103xl.cfg`：commit `8ddefc3b0` 改了 build recipe 加入此檔，`runtime_id` 卻沒改 |
| `bin/openocd` | 大小相同（2506028 bytes），**只有 32 個 byte 不同**，見下 |

`bin/openocd` 的 32 個不同 byte：

- **offset 384–403（20 byte）**：`.note.gnu.build-id`（SHA-1）。它由 binary 內容推算，因為下面的日期不同才跟著不同。
- **offset 1660157–1660166 與 1660389–1660398**：`PKGBLDDATE` 寫入的兩處 build 日期。OpenOCD
  `src/Makefile.am` 用 `-DPKGBLDDATE="`date +%F-%R`"` 把**編譯當下的時間**寫進 binary，而且不理會
  `SOURCE_DATE_EPOCH`。
- **其他都相同**：GCC `11.4.0-1ubuntu1~22.04.3`、`NEEDED` 動態連結庫，以及 build 路徑和 prefix。

**「6 個 xilinx cfg 不同」的真正原因**：#1582 的比對是用 pty SSH 從 Z2 擷取檔案 hash，Z2 那一側路徑中的
`xilinx` 被遮蔽成 `***`。兩邊的 sha 完全相同，但路徑字串對不上，diff 就把它們列成了「不同」。這是擷取方式
造成的假象，不是檔案內容的差異。#1582 evidence 中的這段描述已在本 PR 更正（§7）。

原始比對資料：`payload-diff.txt`、`xilinx-check.txt`、`binary-diff-analysis.txt`，保存在 owner 本機 evidence
目錄，不提交。

## 3. 設計

### 3.1 Engine 內容與上游完整性

- **上游內容保持完整**：engine 保留完整的上游 binary、driver、target / interface / board CFG 和 Tcl scripts，
  一律與 pinned commit `9ea7f3d647c8` 完全一致，不得修改或覆寫。
- **PLASMA 擴充命名**：擴充一律以 `plasma_` 開頭。`stm32f103xl.cfg` 更名為 `plasma_stm32f103xl.cfg`，
  內容不變（blob `d082f3e4…`、sha256 `d6adb59a…`），Dual-bank Flash 和 Capacity Guard 功能都不變。
- **Build 時的完整性檢查**（`UPSTREAM_INTEGRITY_FAILED`）。以下任一情況都會讓 build 失敗：
  - 安裝後的 scripts 和 source `tcl/` 逐 byte 比對有任何不同。
  - 缺少任何一個上游檔案。
  - 出現既不是上游、也不在宣告清單中的檔案。
  - 擴充名稱沒有 `plasma_` 前綴，或與上游檔案撞名。

  上游 scripts 的整體 digest 會寫進 build inputs。

### 3.2 Build inputs 與可重現 build

`release/openocd.json` 被 Catalog（NXP KL25 等）用 Git blob 鎖定為 evidence，**保持不變**，仍是原始碼身分的
來源。其他 engine build inputs 放在新檔 `release/openocd-engine-build.json`：

- base image 以平台 manifest digest 鎖定：amd64 `ubuntu@sha256:b682e313…`、armv7 `arm32v7/ubuntu@sha256:546e0b28…`
- apt 套件清單
- prefix `/opt/openocd`（固定值，與安裝目錄無關）
- configure flags
- `CFLAGS="-g -O2 -ffile-prefix-map=/build/openocd=."`
- PLASMA 擴充清單

`scripts/build-openocd-runtime.sh` 的可重現措施：

- **Build 日期**：`SOURCE_DATE_EPOCH` 設為 OpenOCD 原始碼 commit 的時間。`PKGBLDDATE` 只在 configure 產生、
  不受 git 追蹤的 `Makefile` 中改成這個日期，並在 build 中驗證原始碼樹乾淨，所以版本字串不會出現 `-dirty`。
- **固定環境**：build 目錄固定為 `/build/openocd`，並設定 `TZ=UTC` 和 `LC_ALL=C`。
- **記錄 toolchain**：把完整的 `dpkg-query` 清單記為 toolchain，`toolchain_sha256` 寫入 build inputs。
  armhf 沒有可用的 `snapshot.ubuntu.com`（`ubuntu-ports` 回 401），所以 toolchain 改變時不會悄悄 drift，
  而是讓 build inputs 和產出的 artifact 一起改變，再由 pin 檢查攔下。
- **Build provenance**：寫在 manifest 外部欄位 `build_inputs`，並以 `build_inputs_sha256` 綁定。內容包括
  source commit 與日期、image、套件、toolchain、prefix、flags、recipe 與 build-inputs 檔案的 hash、擴充 hash，
  以及上游 scripts digest。
- **ldd evidence**：去掉每個 process 都不同的載入位址。

### 3.3 Artifact identity（內容導向）

| 欄位 | 意義 |
|---|---|
| `openocd_version`、`source_commit` | 上游原始碼 |
| `runtime_id` | `0.12.0-9ea7f3d647c8`，原始碼身分，Catalog 繼續使用，**不再**作為唯一識別 |
| `architecture` | 目標架構 |
| `build_inputs_sha256` | build 身分（provenance） |
| `payload_sha256` | binary、driver、CFG、scripts 的完整內容 |
| `engine_id` | `<runtime_id>-<payload_sha256 前 16 hex>`，**內容導向**，不需要人工維護 b2、b3 之類的流水號 |
| artifact sha256 | detached sidecar |

- **相同 `engine_id` 不會對應不同內容**：安裝時會比對完整 payload。
- **驗證**：manifest v2 的 verify 會檢查 `engine_id` 等於由 payload 推算出的值、`relocatable` 為 true、
  沒有 `install_root`、`build_inputs` 和它的 hash 一致。
- **不放寬既有檢查**：sidecar、內部 hash、payload hash、ELF 架構、安全解壓、qualification boundary 都保留；
  v1 legacy 仍照原規則驗證。

### 3.4 Relocatable

- **找 scripts 的方式**：OpenOCD 0.12.0 依「執行檔路徑加上 BINDIR 到 PKGDATADIR 的相對路徑」找 scripts，
  不依賴絕對安裝目錄。呼叫端仍會用 `-s` 明確指定。
- **安裝目錄**：`programming-engines/openocd/<engine_id>`。不同內容裝在不同目錄，絕不覆寫，舊目錄（包括
  legacy `0.12.0-9ea7f3d647c8`）保留。
- **Runtime 與 `plasmactl`**：都透過 `install/openocd-runtime.json` 的 `binary` 和 `scripts_root` 找到 engine。

### 3.5 Artifact 重用與獨立生命週期

- **快取 key**：只由 engine build inputs 組成，一般的 Runtime、Control Station、Catalog 修改都不會觸發
  重新 build。
- **Pin 檢查**：`release/openocd-artifacts.json` 鎖定每個架構的 `engine_id`、`payload_sha256`、
  `build_inputs_sha256` 和 artifact sha256。`z2-ps-release` 不論快取是否命中，都會執行
  `openocd-runtime.py check-pin`；不一致或沒有 pin 都會讓 CI 失敗。所以 kit 只會帶上已驗證、不可變的 engine。
- **Engine 改變時**：任何 driver、CFG、scripts 或其他 build input 改變，都會產生新的 `engine_id` 和新的 pin。
- **獨立驗證 workflow**：`openocd-engine-reproducibility.yml` 在兩個獨立 runner 上、不用快取，對每個架構各
  build 一次，要求 artifact sha256 完全相同，且等於 pin。
- **Air-gapped 驗證**：在 `--network none` 的容器內，分別安裝到 `/opt/plasma` 和另一個 product root，再把
  engine 複製到任意目錄。三種情況下 `find target/plasma_stm32f103xl.cfg` 都必須找到 scripts。
- **不變的部分**：Full-Copy 部署和 Managed Lifecycle 契約不變。

### 3.6 Pre-install rejection contract（補齊 #1583）

| 層 | 行為 |
|---|---|
| `openocd-runtime.py install` | 在**第一次寫入之前**拒絕（驗證失敗、既有 engine 身分或內容不符）時，回傳 **exit 3**，並在 stderr 輸出 `PLASMA_PREINSTALL_REFUSAL={"component","code","mutation":false,"message"}`。寫入之後才失敗則回傳 exit 2 |
| `plasmactl-z2-ps` | 只有在本次啟用流程**沒有任何先前 mutation**（例如首次安裝時的 Python 安裝）時，才把 exit 3 往上傳；否則改成 2 |
| kit tool | 只接受結構化、`mutation:false`、component 在允許清單內的拒絕，並以 `KitPreinstallRefused` 回傳 exit 3；其他情況一律是 exit 2 |
| Service（不變） | exit 3 轉成 `DeploymentNotExecuted`，worker 證明 journal 和 current release 都沒變後，記成 `failed` / `kit_preinstall_refused`；**無法證明時仍維持 `recovery_required`** |

### 3.7 向下相容

- **Site adapter**：`target/plasma_stm32f103xl.cfg` 和舊名 `target/stm32f103xl.cfg` 都視為 XL route，並解析到
  engine 實際提供的那一個。所以舊 Profile 搭新 engine、新 Profile 搭舊 engine 都能執行。
- **Catalog**：production 資料沒有直接引用這個 cfg 名稱。
- **Qualification**：`openocd_software_qualification` 改為檢查新路徑；source lock 以及被 blob 鎖定的
  qualification 記錄（`release/openocd-qualification/*`、XL gap-audit 文件）只更新了路徑和 blob 引用，
  **所有 L2/L3 主張不變**。

## 4. 驗收

| 項目 | 狀態 |
|---|---|
| Host-only：identity、篡改拒絕、並存安裝與重用、exit 3 契約（openocd-runtime、plasmactl、kit）、pin、命名與完整性、XL 新舊名稱相容 | PASS（見 PR） |
| 既有 Catalog、qualification、Site worker、部署相關 regression | PASS（見 PR） |
| CI：`z2-ps-release`（pin、air-gapped、XL qualification）與可重現性 workflow | 見 PR 最新 HEAD |
| Z2、HTTP 部署、硬體 | NOT_RUN：本 Gate 不授權 |

## 5. 殘留風險

- **toolchain 隨時間改變**：armhf 沒有 apt snapshot，jammy-updates 有更新時 toolchain 可能不同，產出的 artifact
  就會和 pin 不符，CI 會明確失敗。這時需要更新 pin，產生新的 `engine_id`；不會悄悄 drift。
- **Z2 上的舊 engine**：legacy `0.12.0-9ea7f3d647c8` 目錄仍是 10/15 build，裡面還是舊名的 XL cfg。下一次部署
  新 kit 時，新 engine 會裝在旁邊；Site adapter 兩種名稱都接受。
- **Site engine 不在本 PR 範圍**：Site engine（`plasma_swd` / 5088）本來就沒有 XL cfg，XL route 在 Site
  engine 上仍會 `TARGET_CONFIG_NOT_FOUND`。
- **獨立發佈尚未啟用**：把 engine 發佈為獨立的 GitHub Release 需要 owner 另外授權。目前改由 pin、可重現
  build 和快取保證重用。

## 6. 對既有紀錄的更正

#1582 的 evidence（`docs/evidence/bootstrap-restart-2026-11-30/README.md`）和
`bootstrap-restart-on-deploy-gate1-20261130.md` §8 曾寫「6 個 xilinx cfg 不同」。正確結論是只有 `bin/openocd`
（build 日期加上 build-id）和新增的 `stm32f103xl.cfg` 不同，見 §2。
