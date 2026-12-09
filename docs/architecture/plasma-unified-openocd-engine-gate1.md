# PLASMA Unified OpenOCD Engine & Generic Engine Deployment Retirement — Gate 1 設計

- **狀態：** Owner 決策 Q1–Q6 已批准（2026-11-30）· U1 Build 已合併（#1588，§19）· U2 已合併並部署、H0–H7 Physical HIL PASS（#1590，§20）· **Final Consolidation（U3＋U4＋U6）已實作（§21，Draft PR）**
- **基準：** `origin/main` `8e6e2ff4a`（2026-11-30，含 #1582／#1583／#1584／#1586）
- **Owner 決策：** [ADR-0011](../adr/0011-unified-plasma-openocd-engine.md)
- **範圍：** 唯讀 Gap Audit、架構提案、Migration／Acceptance Plan。不修改 Production Code、不重建或發行 Engine、不改 Engine Selection、不操作 SWPC／Z2／FPGA／DUT。

PLASMA OpenOCD = OpenOCD Upstream + PLASMA Native Adapter Driver（`plasma_swd`）+ PLASMA Extension CFG（`plasma_*`）。目標是 **一套 Production Engine**，以單一 Source Tree、單一 Build Pipeline、單一 Artifact Contract 產出 x86_64 與 ARMv7 兩種 Binary。

---

## 0. 查核方法與證據等級

| 類別 | 實際查核內容 |
|---|---|
| Executable code | `scripts/build-openocd-runtime.sh`、`scripts/openocd-runtime.py`、`scripts/ppu_site_engine.py`、`ps/runtime/ppu_site_adapter_abi5.py`、`ps/runtime/ppu_site_worker_service.py`、`ps/bootstrap/ppu-bootstrap-kit.py`、`ps/bootstrap/ppu-bootstrap-deployment.py`、`tools/diagnostics/target/ppu-bootstrap-preinstall-recovery.py`、`utilities/plasmactl/backends/plasmactl-z2-ps`、`scripts/ci/{build,verify}-openocd5088-armv7.sh`、`scripts/ci/inject-plasma-openocd5088-native.py`、`software/native/swd/*`、`software/python/plasma_web/openocd_*.py` |
| Configuration | `release/openocd.json`、`release/openocd-engine-build.json`、`release/openocd-artifacts.json`、`release/openocd-qualification/*`、`data/ic-support/target/plasma_stm32f103xl.cfg` |
| CI | `z2-ps-release.yml`、`openocd-engine-reproducibility.yml`、`swd-openocd5088-armv7-candidate.yml`、`python-tests.yml`（native OpenOCD job）、`openocd-software-qualification.yml`、Catalog／device-catalog workflows |
| Upstream source | 在 scratchpad 唯讀淺層 fetch `openocd-org/openocd` 的 `9ea7f3d6` 與 `5088db4c`，比較 `configure.ac`、`tcl/`、`src/flash/nor/stm32f1x.c`、`src/jtag/drivers/linuxgpiod.c`（未建置） |
| Accepted evidence | `docs/evidence/deploy-731db3b95-hil-2026-11-30/README.md`（#1586）、`docs/development/swd-abi5-openocd-dpidr-hil-runbook.md`、`docs/architecture/swd-normal-openocd-armv7-gate1.md` |

沒有存取 Z2。凡是需要 Z2 上安裝樹內容才能確認的項目，一律標 **NOT_VERIFIED (live)**。

---

## 1. AS-IS Architecture

```
                         ┌────────────────────── CI ───────────────────────┐
release/openocd.json ──┐ │ z2-ps-release.yml / openocd-engine-reproducibility │
openocd-engine-build ──┼─┤  build-openocd-runtime.sh (v0.12.0, digest image,  │──► plasma-openocd-0.12.0-9ea7f3d647c8-<payload12>-linux-{x86_64,armv7l}.tar.gz
plasma_stm32f103xl.cfg ┘ │  SOURCE_DATE_EPOCH, strip, upstream-integrity)     │      pinned in release/openocd-artifacts.json   ← 「Generic」
                         │                                                    │
software/native/swd/* ───┤ swd-openocd5088-armv7-candidate.yml (PR only)      │──► plasma-openocd5088-armv7-candidate.tar.gz（7 天保存，「DO NOT DEPLOY」）
inject-…5088-native.py ──┤  arm32v7/ubuntu:22.04 tag, apt 未鎖, 無 strip,      │      ← 「Native」
plasma_swd_site_admission┘  tcl = 原始碼樹 tcl/ 直接複製                        │
                         └────────────────────────────────────────────────────┘
                                   │ Kit（強制）                       │ 人工 Route B side-by-side 安裝
                                   ▼                                  ▼
Z2:  plasmactl-z2-ps install/deploy                   ppu_site_engine.py install / maintenance tool
     install_or_reuse_openocd()                        /opt/plasma/programming-engines/openocd/
     /opt/plasma/programming-engines/openocd/             0.12.0-5088db4c9154-plasma-swd-<bin12>-<adm12>/
        0.12.0-9ea7f3d647c8-e4cc0a7af3680a7d/             └ plasma-engine.json
        └ plasma-runtime.json                          /etc/plasma/site-worker-engine.json（Root-owned selection）
     /opt/plasma/install/openocd-runtime.json                    │
     （hardware_runtime_ready=false）                             ▼
            │                                           Site Worker → Abi5OpenocdAdapter → bin/openocd
            ▼                                           -c "adapter driver plasma_swd" → PL ABI-v5 → PMOD → DUT
     Gateway 診斷 POST /api/engineering/diagnostics/openocd-control-plane（dummy adapter + Tcl RPC `version`）
```

### 1.1 關鍵事實

| # | 事實 | 來源 |
|---|---|---|
| A1 | Generic 是 OpenOCD **v0.12.0 release**（`9ea7f3d6`，2023-01-14）。Native 是 **`0.12.0+dev` `5088db4c`**（2026-10-21），比 v0.12.0 晚 **1763 個 commit**，且 v0.12.0 是它的 ancestor。 | upstream `git log`、`merge-base` |
| A2 | `plasma_swd` 是依 `5088db4c` 的 `struct swd_driver` API 撰寫的（與 v0.12.0 不同）。 | `docs/architecture/swd-normal-openocd-armv7-gate1.md:69-80` |
| A3 | 正式 Site Path 只執行 `/etc/plasma/site-worker-engine.json` 選定的 Engine；它只接受 `plasma_swd` ABI 5。 | `ppu_site_engine.py:52,125-155`、`ppu_site_worker_service.py:35,71` |
| A4 | Owner 文中的尾碼 `fdfb24a3f543` 是 **Admission script SHA-256 的前 12 碼**，不是 Binary digest。Native runtime_id 的組成是 `<version>-<src12>-plasma-swd-<openocd_sha12>-<admission_sha12>`。線上 binary 前綴是 `b8a7db670649`。 | `ppu_site_engine.py:278`、#1586 evidence L82 |
| A5 | Native 的 `openocd_version` 是安裝時由 operator 宣告的 `0.12.0`（`engine_fields_declared_by`），但實際 source 是 `0.12.0+dev`。 | `ppu_site_engine.py:265-275`、upstream `configure.ac:4` |
| A6 | Native artifact **不在 Runtime Kit 內**。它只能用 Route B 手動上傳後，以 `ppu_site_engine.py install`（或一次性 maintenance tool）安裝。來源是保存 7 天、標註「DO NOT DEPLOY」的 CI candidate。 | `swd-openocd5088-armv7-candidate.yml:81-87,124`、runbook §3 step 4–5 |
| A7 | Generic 是 Kit 與 `plasmactl install/deploy` 的**強制**相依：kit 組裝要求剛好一個 `plasma-openocd-*-linux-armv7l.tar.gz`；`install_or_reuse_openocd()` 會在 activate 前安裝它，並要求 `openocd-runtime.json` 存在且 `hardware_runtime_ready=false`。 | `z2-ps-release.yml` kit step、`ppu-bootstrap-kit.py:244-256,296-299`、`plasmactl-z2-ps:169-176,199-231,237,409` |
| A8 | Z2 上執行 Generic binary 的只有 Gateway 診斷端點 `openocd-control-plane`（dummy adapter + Tcl RPC）。Job、Site Worker、OPF reference provider 都不使用它。 | `plasma_web/openocd_control_plane.py:13,100`、`gateway_base.py:689-693` |
| A9 | Native 的 `tcl/` 直接複製自原始碼樹，**沒有 `plasma_stm32f103xl.cfg`**，也沒有 upstream-integrity／`plasma_` 前綴檢查。Adapter 請求 XL config 時，若 engine 未附帶，會回 `TARGET_CONFIG_NOT_FOUND`。 | `build-openocd5088-armv7.sh:37`、`ppu_site_adapter_abi5.py:79-82,277-289`；live 樹 **NOT_VERIFIED** |
| A10 | Native build 不可重現：image 用 tag、apt 未鎖定、沒有 `SOURCE_DATE_EPOCH`、沒有 strip、沒有 `make install`、toolchain epoch 需要人工遞增。它的 identity 只靠 binary／admission SHA，沒有 build-input identity。 | `build-openocd5088-armv7.sh`、`openocd5088-armv7-cache.py` |
| A11 | x86_64 + `plasma_swd` 已經在 `python-tests.yml` 建置過（只在 native 相關路徑變更時觸發），並驗證 `adapter list` 含 `plasma_swd`，且未取得 owner 時 init 會被拒絕。但沒有打包成 artifact。 | `python-tests.yml` native OpenOCD job |
| A12 | Catalog L1→L2/L3 對 Generic 只引用 **metadata**（`provider_id=openocd-upstream`、`source_commit`、`runtime_id=0.12.0-9ea7f3d647c8`），不需要部署 binary；Job admission 也不檢查這個 identity。 | 背景 caller audit（§5） |

---

## 2. Source／Build／Driver／CFG 差異表

| 項目 | Generic（`0.12.0-9ea7f3d647c8-*`） | Native（`0.12.0-5088db4c9154-plasma-swd-*`） |
|---|---|---|
| Upstream | `openocd-org/openocd` tag `v0.12.0` `9ea7f3d6` | 同一 repo，`5088db4c`（`0.12.0+dev`） |
| Source lock | `release/openocd.json`（Catalog 以 Git-blob 鎖定） | 寫死在 `build-openocd5088-armv7.sh` 與 `inject-…py`（`OPENOCD_SHA`） |
| Integration patch | 無（樹必須 clean） | `inject-plasma-openocd5088-native.py`：複製 16 個 C/H 檔，並以 `replace_once` 修改 `interface.h`、`interfaces.c`、`drivers/Makefile.am` |
| Build image | Ubuntu digest-pinned（x86_64／armv7l） | `arm32v7/ubuntu:22.04` tag（ARMv7）；python-tests 用 runner 的 ubuntu-24.04（x86_64） |
| Packages | build-essential、autoconf、automake、libtool、pkg-config、tcl、**libgpiod-dev** | gcc、g++、autoconf、automake、libtool、pkg-config、**libusb-1.0-0-dev**（x86 另有 libftdi1-dev、libhidapi-dev） |
| Configure | `--disable-werror --disable-doxygen-html --enable-dummy --enable-remote-bitbang --enable-linuxgpiod --disable-internal-libjaylink --disable-jlink` | `--disable-werror --enable-internal-jimtcl --disable-internal-libjaylink` |
| Reproducibility | `SOURCE_DATE_EPOCH`、固定 build date、strip、normalized tar、雙 runner 重現（run 46354929471） | 無 |
| Adapter registry | 0.12 default：dummy、remote_bitbang、linuxgpiod（明確啟用）；USB adapters 關閉（沒有 libusb） | 5088 的 `AC_ARG_ADAPTERS(... ,[auto])`：dummy、remote_bitbang、sysfsgpio、dmem 等自動啟用；USB1（stlink、cmsis-dap、ftdi…）因 libusb 啟用；**linuxgpiod 關閉**（沒有 libgpiod-dev）；**plasma_swd** |
| 連結函式庫 | libgpiod.so.2（Z2 上 `--version` 可執行：#1586 D3） | ARMv7 allowlist：libc／libm／libpthread／libdl／librt／libgcc_s／**libudev**／**libusb-1.0** |
| Tcl scripts | `make install` 的 upstream scripts + `target/plasma_stm32f103xl.cfg`；upstream-integrity 檢查（不得修改／遮蔽，extension 必須帶 `plasma_` 前綴） | 原始碼 `tcl/` 原樣複製；**沒有 XL extension** |
| Admission | 無 | `libexec/plasma_swd_site_admission.py`（列入 identity） |
| Artifact | v2 `runtime.json`：engine_id = `<runtime_id>-<payload_sha256[:16]>`、payload_sha256、build_inputs(_sha256)、relocatable | `candidate-evidence.json` + `openocd.sha256`；安裝後寫 `plasma-engine.json`（`plasma.ppu.openocd-engine.v1`） |
| Installer | `openocd-runtime.py install`（pre-install refusal exit 3、immutable、reuse） | `ppu_site_engine.py install`／`install-selected-admission`（Root、adopt identical、refuse differ） |
| Selection | 無（`openocd-runtime.json` 是 receipt，不是 selection） | `ppu_site_engine.py select` → `/etc/plasma/site-worker-engine.json`（Root-owned，不 fallback） |
| Arch | x86_64 + armv7l（兩者都有 pin） | ARMv7 artifact；x86_64 只做 CI build 檢查 |

### 2.1 Upstream 差異（`9ea7f3d6..5088db4c`）

| 區域 | 變更 |
|---|---|
| `tcl/target` | 339 檔：106 新增、186 修改、**7 刪除、約 40 改名**（搬到 vendor 子目錄，例如 `nrf52.cfg→nordic/nrf52.cfg`、`stm32mp15x.cfg→st/`、`ti_*→ti/`；刪除 `gd32vf103.cfg`、`rp2040-core0.cfg`、`nds32*`） |
| `tcl/interface`／`tcl/board` | 135／260 檔 |
| `src/flash/nor` | 92 檔（+19992／−6290） |
| `src/target` | 222 檔 |
| `src/jtag/drivers` | 68 檔；`linuxgpiod.c` 同時支援 libgpiod v1／v2（`HAVE_LIBGPIOD_V1`） |
| **STM32F1 相關** | `stm32f1x.c`：只有 log 格式調整、改用 `cortex_m_get_impl_part()`、新增 APM32F0（M0+）case。`tcl/target/stm32f1x.cfg`：一行 `dap create … -chain-position` → `-tap`（舊寫法仍可用，但會出現 DEPRECATED 警告） |

在 Catalog／ic-support 中，有約 20 個被刪除或改名的 cfg basename 被引用過（例如 `gd32vf103`、`gd32e23x`、`stellaris`、`nrf51/52`、`icepick`、`omap*`、`stm32mp1x`）。這些都是 metadata／research 層的引用，不在正式 Route 上。

---

## 3. Upstream Baseline 選擇（需 Owner 確認：Q1）

| 選項 | 內容 | 優點 | 代價／風險 |
|---|---|---|---|
| **B1（建議）** | 以 **`5088db4c`** 作為唯一 Baseline，並把 Generic 的 build 紀律（digest image、`SOURCE_DATE_EPOCH`、strip、upstream-integrity、XL extension、雙 runner 重現）套用上去 | 保留**全部實體 HIL 證據**對應的 source（Site 1/2 E/P/V、2-Site 400/400、5 MHz、SAFE_OFF、Job Binding）；不改 Native Driver | Generic 的 L2 軟體 qualification 證據（metadata 綁定 `0.12.0-9ea7f3d647c8`）必須在新 Engine 上**重跑**，不能自動延用；tcl 改名影響研究類 metadata；XL source lock 必須針對 `stm32f1x.cfg` 新 blob 重新鎖定 |
| B2 | 以 v0.12.0 為 Baseline，把 `plasma_swd` 移植到 0.12 的 `swd_driver` API | Catalog metadata 不變 | **需要修改 Native Driver**（本 Gate 禁止），且所有實體 HIL 必須重做；正式燒錄路徑的回歸風險最高 |
| B3 | 升到更新的 upstream | 取得最新修正 | 兩邊的證據都失效；不符合 Minimal Scope |

**理由：** Owner 要求「不得直接以較新版本取代已驗證版本」。實際上，取得 **Physical Programming Qualification** 的是 `5088db4c`；v0.12.0 只有 Host-only／QEMU 軟體證據。軟體證據可以在 Hosted CI 便宜地重跑，實體 HIL 則不行。STM32F1 的 flash driver 與 cfg 差異可以完整列舉（§2.1），而且都不改變行為；但這仍然**需要重新驗證**，不能直接宣稱等價。

---

## 4. Feature Parity Matrix

✔ = 已由 source／CI 證實；◐ = source 推論，需在 Acceptance A 以 artifact 實測；✘ = 不具備。

| 功能 | Generic | Native（現行） | Unified（提案） |
|---|---|---|---|
| 官方 Flash／Target drivers | ✔ 0.12 | ✔ 5088（超集合；1763 commits） | ✔ 5088 |
| 官方 Target／Interface／Board CFG、Tcl | ✔ 0.12 + integrity check | ◐ 5088 原樣複製，沒有 integrity check | ✔ 5088 `make install` + integrity check |
| Tcl interpreter／Tcl RPC／GDB／telnet | ✔ | ✔（Site Path 刻意 disabled） | ✔（Site argv 仍維持 disabled） |
| SWD／JTAG／DAP | ✔ | ✔ | ✔ |
| `dummy` | ✔（明確啟用） | ◐（5088 auto=yes） | ✔ 明確 `--enable-dummy` |
| `remote_bitbang` | ✔（明確啟用） | ◐（auto=yes） | ✔ 明確啟用（僅保留功能；非正式 PPU Path） |
| `linuxgpiod` | ✔ | ✘（沒有 libgpiod-dev） | ✔ 明確啟用 + libgpiod-dev（Z2 已有 libgpiod.so.2：#1586 D3） |
| USB adapters（stlink、cmsis-dap、ftdi…） | ✘ | ✔（libusb） | ✔ 保持與現行 Native 相同（libusb）；不新增 libftdi／hidapi（Z2 函式庫未驗證） |
| jlink | ✘（disabled） | ✘ | ✘（維持） |
| `plasma_swd` ABI 5 | ✘ | ✔ HIL | ✔ 不改 Driver source |
| `plasma_stm32f103xl.cfg` | ✔ | ✘（A9） | ✔ |
| PS Owner／Site lock／PL image 綁定 | — | ✔ | ✔（同 source） |
| Reproducible／content-addressed | ✔ | ✘ | ✔ |
| x86_64 artifact | ✔ | ✘（只做 CI build） | ✔ |
| Root-owned selection | — | ✔ | ✔ |

保留某個 Adapter **不等於**允許它成為 PPU 燒錄路徑。正式 Route 仍由 `SUPPORTED_DRIVER_ABI={"plasma_swd":{5}}`、Root Guard、Provider Qualification 與 Site admission 決定；本提案不改動它們。

---

## 5. Caller Dependency Matrix（Generic）

| Caller | 用法 | 類別 | 處置 |
|---|---|---|---|
| `z2-ps-release.yml` `openocd-runtime` job | 建置 Generic x86_64／armv7l、check-pin、RPC real test、validators、air-gap 安裝 | Production build + Host-only Qualification | **Migrate** → 改建 Unified |
| `z2-ps-release.yml` `z2-ps-kit` | Kit 要求剛好一個 Generic armv7l artifact | Production Runtime（強制） | **Migrate** → 改收 Unified artifact |
| `ppu-bootstrap-kit.py:244-299` | 把 `--openocd-artifact` 傳給 plasmactl | Production Runtime | **Migrate**（參數不變，內容換成 Unified） |
| `plasmactl-z2-ps` `install_or_reuse_openocd()`、`status` | 安裝 Generic、檢查 `openocd-runtime.json`、`hardware_runtime_ready=false` | Production Runtime（強制） | **Migrate**：安裝 + Root 選定 Unified；**Remove** receipt 與 `hardware_runtime_ready=false` 檢查 |
| `ppu-bootstrap-preinstall-recovery.py:60-189` | 辨識 Generic 安裝時的 refusal 字串 | Production Recovery | **Migrate**：保留 exit 3／mutation=false 類別，對應到 Unified installer 的 refusal |
| `plasma_web/openocd_control_plane.py`（Gateway 診斷） | 讀 `openocd-runtime.json`，以 dummy 執行 Generic | Host-only Qualification，但跑在正式 Z2 | **Migrate** → 改用 `load_engine()` 選定的 Unified binary（dummy、noinit） |
| `openocd-engine-reproducibility.yml`、`build-openocd-runtime.sh`、`openocd-runtime.py` | Generic build／verify／install | Production build | **Migrate**（同一份腳本，換成 Unified inputs） |
| `validate_stm32f103_openocd_real_binary.py`、`validate_nxp_kl25_runtime_readiness.py` | 以 dummy／noinit 執行 binary | Host-only Qualification | **Migrate**；把寫死的 commit 改成讀 engine manifest |
| `openocd_software_qualification.py`、`openocd_provider_registry.py`、`backend_*`、`nxp_kl25_qualification.py`、`compare_*_openocd.py`、`release/openocd-qualification/openocd-0.12.0-*.json` | 只讀 metadata／Git-blob lock | Catalog evidence | **Keep (frozen)**：L2 證據仍以 `openocd-upstream 0.12.0` 為範圍；之後另開 Gate 遷移 |
| `data/device-catalog/research/*.py`（約 25 支）、microchip workflow ref | 寫死 0.12.0／`9ea7f3d` | Research | **Keep**（不進入 deploy） |
| ST H5 workflows | 借用 `openocd-runtime.py build` 建 ST fork | Research Build | **Keep**；不得成為 deploy 相依 |
| `scripts/openocd-control-plane-armv7-acceptance.py` | 沒有任何 workflow 呼叫 | Legacy | **Remove**（Phase U4，確認沒有 caller 後） |

Native 側的現行 caller：`swd-openocd5088-armv7-candidate.yml`、`scripts/ci/*openocd5088*`、`python-tests.yml` native job、`ppu_site_engine.py install/install-selected-admission`、`plasma_site2_engine_maintenance_path2.py`（一次性工具）、`plasma_site2_*` 唯讀稽核工具。

---

## 6. TO-BE Architecture

```
release/openocd-engine-build.json  (單一 Engine Build Inputs，取代 Generic／Native 兩份)
  ├ upstream: repo, commit 5088db4c…, version "0.12.0+dev"
  ├ integration: native_sources {file: sha256}×16, patch markers（inject script 的 sha256）
  ├ build_environment: images{x86_64,armv7l}@digest, apt_packages, configure_flags, cflags
  ├ extra_scripts: {target/plasma_stm32f103xl.cfg: data/ic-support/target/…}
  └ admission: scripts/z2/plasma_swd_site_admission.py   (packaging input，不是 compile input)
          │
          ▼  build-openocd-runtime.sh（同一支，ARCH ∈ {x86_64, armv7l}）
   clean checkout → inject（驗證 patched tree = upstream + 宣告的 patch）→ configure/make install
   → strip → upstream-integrity → adapter registry 檢查 → openocd-runtime.py build
          │                         compile cache key = build_inputs_sha256（不含 admission）
          ▼
   plasma-openocd-<engine_id>-linux-<arch>.tar.gz（v3 manifest；engine_id 含 payload digest，payload 含 admission）
   release/openocd-artifacts.json 每個 arch 一筆 pin（獨立 runner 重現）
          │
          ▼  Kit（armv7l，一個）
   plasmactl install|deploy z2-ps → openocd-runtime.py install（exit 3／mutation=false）
     → /opt/plasma/programming-engines/openocd/<engine_id>/ {bin, share/openocd/scripts, libexec/admission, plasma-engine.json}
     → ppu_site_engine.py select <engine_id>（Root、Job gate、atomic；journal 記錄先前的 selection 以便 rollback）
          │
          ▼
   /etc/plasma/site-worker-engine.json → Site Worker（不變）；Gateway 診斷也讀同一個 selection
```

### 6.1 Source 與 Extension 管理

- 單一 upstream pin 寫在 `release/openocd-engine-build.json`。Native 腳本中寫死的 `OPENOCD_SHA` 改為讀取該檔。
- Integration：沿用 `inject-plasma-openocd5088-native.py`（fail-closed：clean tree、SHA 相符、markers 各出現一次）。build script 原本的「樹必須 clean」檢查要改成「`git diff` 只碰宣告的三個檔，且新增檔案 digest 等於宣告值」。官方 flash driver 不改。
- 官方 CFG／Tcl 不改、不遮蔽；extension 一律帶 `plasma_` 前綴（沿用現有 integrity check）。
- `plasma_stm32f103xl.cfg` 照原樣納入。`stm32f103-xl-target-config-source-lock-v1.json` 綁定 v0.12.0 的 `stm32f1x.cfg` blob `53e81a59`；5088 的 blob 只差一行（`-tap`），因此需要**新增** lock v2（綁 5088），v1 保留作為歷史證據。768／1024 KiB 檢查、Device ID `0x430` guard、Bank 1/2 probe、跨 Bank E/P/V/Readback 契約一字不改。

### 6.2 CPU 架構

同一份 inputs、同一支 script 產出 `x86_64` 與 `armv7l`。x86_64 的 `plasma_swd` init 只在 Host 上被拒（`PS_OWNER_ROOT_REQUIRED`／`SITE_LOCK_UNAVAILABLE`／`PL_IMAGE_NOT_LOADED`，A11 已在 CI 證實），不會碰 FPGA／MMIO／DUT。ARMv7 ldd allowlist 改成 Generic ∪ Native 的實測集合：既有 allowlist + `libgpiod.so.2`。

### 6.3 Native Driver 邊界

`software/native/swd/*`、FPGA RTL、Register Map、ABI-v5、Root Guard、MMIO lease、FPGA image binding 都不變。不重新引入 Remote Bitbang／WordPort 正式路徑。不做 shared library／HAL 重構。

---

## 7. Unified Engine Artifact Manifest（提案 v3）

在 `openocd-runtime.py` 的 v2 `runtime.json` 上擴充（Replace-by-Default：v3 取代 Native 的 `candidate-evidence.json` 與 `plasma.ppu.openocd-engine.v1`，以及 Generic v2；舊 schema 只為了 rollback 時讀取已安裝的不可變目錄而保留）：

```json
{
  "schema_version": 3,
  "role": "plasma-openocd-engine",
  "platform": "linux",
  "architecture": "armv7l",
  "openocd_version": "0.12.0+dev",
  "source_repository": "https://github.com/openocd-org/openocd.git",
  "source_commit": "5088db4c9154ca833c6d558381074b33672e127a",
  "runtime_id": "0.12.0+dev-5088db4c9154",
  "engine_id": "0.12.0+dev-5088db4c9154-<payload_sha256[:16]>",
  "payload_sha256": "<full>",
  "build_inputs": { "...": "upstream, native_sources, inject_sha256, images, apt, configure, cflags, extra_scripts" },
  "build_inputs_sha256": "<canonical>",
  "binary": "payload/bin/openocd",
  "binary_sha256": "<full>",
  "scripts_root": "payload/share/openocd/scripts",
  "upstream_scripts_sha256": "<from integrity step>",
  "plasma_extensions": {"target/plasma_stm32f103xl.cfg": "<sha256>"},
  "adapter_drivers": ["dummy", "remote_bitbang", "linuxgpiod", "plasma_swd", "..."],
  "site_driver": {"adapter_driver": "plasma_swd", "driver_abi": 5, "default_adapter_khz": 2000},
  "admission": {"path": "payload/libexec/plasma_swd_site_admission.py", "sha256": "<full>"},
  "relocatable": true,
  "build_probe": {"version_banner": "...", "shared_library_dependencies": ["..."]},
  "qualification_boundary": {"qualifies_real_ic": false, "starts_openocd_service": false}
}
```

- **Compile identity** = `build_inputs_sha256`，用來當 CI cache key。只有 upstream、native source、patch、toolchain、flags 改變時才會重新編譯。Admission 與 Python Runtime 的變更**不會**觸發重新編譯（Anti-Resurrection：#1329／AGENTS）。
- **Engine identity** = `engine_id`（payload 全量 digest，包含 binary、scripts、extension、admission）。Admission 改變時會產生新的 `engine_id`、做一次 repackage，binary bytes 不變。這對應現有 `install_selected_admission` 的語意，因此可以移除那條特別路徑。
- 原本的 `hardware_runtime_ready=false` 是「這個 binary 沒有被正式使用」的標記，對 Production Engine 不再成立，所以改由 Root-owned selection 表示「正式使用」。
- `runtime_id` 正規式要允許 `+`（`ppu_site_engine.RUNTIME_ID` 已允許；`openocd-runtime.py _validate_version` 需要放寬成 `X.Y.Z(+dev)?`，並且必須與 `--version` banner 相符）。

---

## 8. Publisher／Installer／Selection／Rollback 契約

| 面向 | 契約 |
|---|---|
| Publisher | `openocd-engine-reproducibility.yml`：兩個 arch 各自在兩個獨立 runner 上建置，比較 `payload_sha256`／`artifact_sha256`，再與 `release/openocd-artifacts.json` 比對。`z2-ps-release.yml` 只 restore 或重建同一份，並且必須 `check-pin`。**本 Gate 不發行 GitHub Release**；獨立 Engine Release 以 PR-U5 選項評估。 |
| Installer | 只保留 `openocd-runtime.py install`：sidecar、內部 hashes、payload digest、ELF arch、safe members、immutable `<engine_id>` 目錄；相同內容就 reuse，不同內容就拒絕；pre-install refusal 回 exit 3 且 mutation=false；完全離線。`ppu_site_engine.py install` 與 `install-selected-admission` **移除**。 |
| Engine manifest | 安裝後的 `<engine_id>/plasma-engine.json` = v3 manifest 的安裝視圖。`ppu_site_engine._manifest()`／`verify_installed()` 改讀它（binary、admission sha、scripts root、site_driver）。 |
| Selection | `ppu_site_engine.py select` 仍是 `/etc/plasma/site-worker-engine.json` 唯一的 writer（schema 不變）；需要 Root，並在 Runtime Job gate 下 restart。**不依目錄名稱猜測，也不 fallback。** |
| Install／Deploy 流程 | Kit 只鎖定一個 `engine_id`。`plasmactl install|deploy z2-ps`：安裝（或 reuse）→ verify → 若現有 selection ≠ Kit pin（或尚無 selection），在 activation 交易內選定 Kit pin（Q2）→ 現有 ABI 相容檢查（`_verify_control_plane`）不變。 |
| Runtime-only 升級 | Kit pin 等於現有 selection → 不安裝、不切換、不 restart Site Worker（沿用 #1582 的條件式 restart 精神）。 |
| Engine-only 升級 | 新 Kit 只有 engine pin 改變 → 走同一條交易。不新增平行 CLI。 |
| Rollback | 交易 journal 記錄先前的 selection record bytes 與 `record_sha256`。rollback 時還原舊 record，舊 engine 目錄不可變、仍然存在。`openocd-runtime.json` receipt 不再產生；保留在 Z2 上的舊檔不再被讀取。 |
| Recovery | `preinstall-recovery` 的 OpenOCD refusal 類別改對應到 Unified installer 的 refusal 字串，維持 exit 3／mutation=false 的分類。 |
| Status | `plasmactl status`：顯示 selected `engine_id`、`openocd_version`、`site_driver`、`binary_sha256[:12]`，取代「packaged only, hardware disabled」。 |
| Z2 既有目錄 | 不刪除。舊 Generic（`0.12.0-9ea7f3d647c8*`）與舊 Native 目錄保留，可供明確 rollback 或作為 evidence，但不會被任何 caller 自動選用。之後清理需另外批准。 |

---

## 9. IC Qualification Evidence Migration Plan

| 層級 | 現況 | Unified 後 |
|---|---|---|
| L1→L2 軟體 qualification（`openocd-0.12.0-*.json`、Catalog provider `openocd-upstream`） | metadata 綁定 `0.12.0-9ea7f3d647c8` | **維持不變（frozen）**，範圍仍是 v0.12.0 source。不自動提升，也不宣稱適用於 Unified。 |
| Host-only binary 驗證（STM32F103 real-binary、KL25 readiness、XL `flash banks`、Tcl RPC real） | 跑 Generic x86_64／armv7 QEMU | 改跑 **Unified** x86_64／armv7 QEMU（`adapter driver dummy` + `noinit`），產生新的 evidence（記錄 engine_id）；**不改** Catalog level |
| XL single／dual bank | lock v1（0.12） | 新增 lock v2（5088 base blob）；768／1024 KiB、0x430、Bank 1/2 probe 不變；新增 Unified 上的 dual-bank Host 驗證 |
| L3／Site HIL（STM32F103C8T6 Site 1/2） | 是在 Native 5088 上取得的 | Unified 的 binary 會改變（重現性 build、flags、strip），必須**重做 HIL**；不能以舊 HIL 宣稱 Unified 已驗證 |
| Catalog provider 切換到 Unified identity | — | **另開 Gate（PR-U6）**：重新出具 L2、處理 tcl 改名對研究 metadata 的影響、移除寫死的 `0.12.0` |

Research Build（ST H5 fork 等）維持獨立，不得成為 PPU deploy 相依。#1585（Declarative Flash Bank）維持獨立 TODO，本計畫不引入。

---

## 10. Keep／Migrate／Remove

| Keep | Migrate | Remove（實作 PR 內） |
|---|---|---|
| `software/native/swd/*`、FPGA ABI、Root Guard | `scripts/build-openocd-runtime.sh`（加入 integration 步驟、Unified inputs） | `.github/workflows/swd-openocd5088-armv7-candidate.yml` |
| `ppu_site_engine.py` select／load／list／verify | `scripts/openocd-runtime.py`（v3 manifest、version `+dev`、admission packaging） | `scripts/ci/build-openocd5088-armv7.sh`、`verify-openocd5088-armv7.sh`、`openocd5088-armv7-cache.py` + test（併入 Unified build／verify） |
| `inject-plasma-openocd5088-native.py`（改讀 pin） | `release/openocd-engine-build.json`、`release/openocd-artifacts.json` | `ppu_site_engine.py install`、`install-selected-admission` |
| `release/openocd.json`（frozen Catalog pin，Q3） | `z2-ps-release.yml`、`openocd-engine-reproducibility.yml` | `plasmactl-z2-ps` 的 `openocd-runtime.json` receipt 與 `hardware_runtime_ready` 檢查 |
| Catalog L2 evidence、Research scripts | `plasmactl-z2-ps` install／deploy／status | `scripts/openocd-control-plane-armv7-acceptance.py`（沒有 caller） |
| `plasma_stm32f103xl.cfg` | `ppu-bootstrap-preinstall-recovery.py`（refusal 字串） | Generic `0.12.0-9ea7f3d647c8` 的 artifact pin |
| `/etc/plasma/site-worker-engine.json` schema | `plasma_web/openocd_control_plane.py`（改讀 selection） | |
| | `python-tests.yml` native job（改為呼叫同一支 build script 的 x86_64 版） | |
| | ic-support validators（讀 engine manifest） | |

---

## 11. 最小實作範圍與預估 LOC

| PR | 內容 | 新檔 | 預估 +／− |
|---|---|---|---|
| **U1 Unified Build** | build script integration、v3 manifest、Unified inputs、雙 arch 重現、新 pins、XL lock v2、移除 5088 candidate workflow 與 CI 腳本 | 1（XL lock v2 JSON） | +280／−420 |
| **U2 Install + Selection + Generic deploy retirement** | installer 單一化、deploy 交易內 select（Q2）、rollback 還原 selection、移除 receipt／`hardware_runtime_ready`、status、preinstall-recovery、Gateway 診斷改讀 selection、移除 `ppu_site_engine install*` | 0 | +260／−380 |
| **U3 Software Qualification migration** | validators 改讀 manifest、在 Unified 上跑 x86_64／armv7 QEMU、XL dual-bank Host 驗證、evidence 不提升 | 0 | +120／−80 |
| **U4 Cleanup + Anti-Resurrection** | 移除沒有 caller 的 legacy、docs，加入負向測試：kit 只含一個 engine，且 registry 含 `plasma_swd` | 0 | +60／−200 |
| U5（選項） | 獨立 Engine Release publication（不在本系列） | — | — |
| U6（另開 Gate） | Catalog provider 切換到 Unified、重新出具 L2 | — | — |

U1～U4 合計約 **+720／−1080（淨 −360）**，新檔 1 個。U2 可以和 U4 合併；U3 可以併入 U1。最少 **2 個 PR**。

### 11.1 預計修改的檔案

- **修改：** `scripts/build-openocd-runtime.sh`、`scripts/openocd-runtime.py`、`scripts/ppu_site_engine.py`、`scripts/ci/inject-plasma-openocd5088-native.py`、`tools/diagnostics/target/ppu-bootstrap-preinstall-recovery.py`、`utilities/plasmactl/backends/plasmactl-z2-ps`、`software/python/plasma_web/openocd_control_plane.py`、`release/openocd-engine-build.json`、`release/openocd-artifacts.json`、`data/ic-support/validate_stm32f103_openocd_real_binary.py`、`data/ic-support/validate_nxp_kl25_runtime_readiness.py`、`.github/workflows/{z2-ps-release,openocd-engine-reproducibility,python-tests}.yml`、對應 tests（`test_openocd_runtime_artifact.py`、`test_openocd_engine_identity.py`、`test_openocd_release_cache_contract.py`、`test_ppu_site_engine.py`、`test_plasmactl_deployment_profiles.py`、`test_z2_bootstrap_deployment_call_graph.py`、`test_openocd_control_plane_diagnostic.py`、`test_swd_native_c_compilation.py`、`scripts/tests/test-openocd-ps-architecture.py`）、`docs/deployment/z2-ps-installer.md`、`docs/development/swd-abi5-openocd-dpidr-hil-runbook.md`
- **新增：** `release/openocd-qualification/stm32f103-xl-target-config-source-lock-v2.json`
- **移除：** `.github/workflows/swd-openocd5088-armv7-candidate.yml`、`scripts/ci/build-openocd5088-armv7.sh`、`scripts/ci/verify-openocd5088-armv7.sh`、`scripts/ci/openocd5088-armv7-cache.py`、`scripts/ci/tests/test_openocd5088_armv7_cache.py`、`scripts/openocd-control-plane-armv7-acceptance.py`

---

## 12. 分階段 Migration Plan

1. **U1（Host-only）** 產出 Unified artifacts 與 pins。不影響 Z2，Kit 仍帶 Generic。
2. **U2／U3（Host-only）** Kit 改帶 Unified；Install／Deploy 交易負責選定 Engine。合併前只跑 Hosted CI。
3. **Deploy + HIL（在 U2 的 Gate 1 範圍內，或另外批准）**：
   - 以 Manager HTTP 部署到 Z2。
   - 交易安裝 Unified 並選定它，舊 Native 目錄保留作為 rollback。
   - 跑 HIL matrix（§14）。
   - FAIL 時以交易 rollback 還原舊 selection，再重跑 H1 確認回到 baseline。
4. **U4** 清理。
5. **U6（另開 Gate）** Catalog provider 遷移。

每一步都可以回退：Engine 目錄不可變，selection 由交易 journal 還原，Generic／舊 Native 目錄不刪除。

---

## 13. Host-only CI Acceptance Matrix

| ID | 檢查 | 架構 |
|---|---|---|
| A1 | `adapter list` ⊇ Generic 的 registry ∪ 現行 Native 的 registry（與兩份既有 artifact 的 `adapter list` 輸出做 diff） | x86_64 + armv7 QEMU |
| A2 | `flash list`、target 註冊數 ≥ Generic；`stm32f1x` 存在 | 兩者 |
| A3 | Upstream integrity：沒有 modified／shadowed／missing；extension 只有 `plasma_*` | 兩者 |
| A4 | XL：cmp 原始檔、`-f target/plasma_stm32f103xl.cfg -c 'flash banks'` 有 2 個 bank、768／1024 檢查、0x430 guard（dummy、noinit） | 兩者 |
| A5 | `plasma_swd`：`adapter driver` 可選；未取得 owner 時 init 回 `PS_OWNER_SITE_NOT_SELECTED`；Site 1 未 admitted 時回 `PS_OWNER_*` 拒絕 | 兩者 |
| A6 | Tcl RPC real（`test_openocd_rpc_worker_real.py`） | x86_64 |
| A7 | STM32F103 real-binary／KL25 readiness validators | 兩者 |
| B1 | 獨立 runner 重現：`payload_sha256`、`artifact_sha256` 一致，且等於 pin | 兩者 |
| B2 | Source lock：upstream SHA、native 檔案 digest、inject sha 與 inputs 一致；只改 admission 時 cache hit（不重新編譯），且產生新的 `engine_id` | — |
| B3 | Relocation／air-gap 安裝（沿用 #1584 的步驟） | 兩者 |
| C1 | 無效 digest／錯誤 arch／不安全 member → exit 3、mutation=false | Host |
| C2 | ABI 不相容的 selection → `SITE_ADAPTER_ABI_INCOMPATIBLE` | Host |
| C3 | Fresh install：沒有任何預裝 engine 時，install 後 selection 等於 Kit pin，且 `load_engine()` 通過 | Host fixture |
| C4 | Runtime-only 升級：selection 不變、Site Worker 沒有 restart；Engine-only 升級：交易切換，rollback 後還原原本的 bytes | Host fixture |
| C5 | Same-release redeploy 時 reuse；中斷交易後的 recovery 會還原 selection | Host fixture |
| C6 | 負向：Kit 內 0 或 2 個 engine artifact → 拒絕；engine 缺 `plasma_swd` → 拒絕 select | Host |

## 14. Physical HIL Acceptance Matrix（後續批准範圍，本 Gate NOT_RUN）

| ID | 項目 | 判準（與既有 baseline 同條件：STM32F103C8T6、`plasma-blue-pill-cdc-v0.2.bin`、2000 kHz、同一 Profile、同一 FPGA Image） |
|---|---|---|
| H0 | Engine Selection identity | `site-worker-engine.json` 指向 Unified `engine_id`；Receipt 帶相同 `engine_selection_sha256` |
| H1 | Site 1／Site 2 DPIDR probe | `0x1BA01477` |
| H2 | Site 2 E/P/V(+R) | PASS，safe_off；時間對照 baseline **11.2 s** |
| H3 | Sites 1+2 並行 ×5 | 10/10 PASS；對照 baseline **49.7 s** |
| H4 | SAFE_OFF／Job Binding／Batch lifecycle／FPGA Image identity | 與既有 Receipt 欄位一致 |
| H5 | Native SWD 效能 | `openocd_ms` 與 Batch 時間差異落在 baseline 範圍內；若有差異，必須在相同條件下 A/B 重測後才能判定是否退化 |
| H6 | Rollback 後回歸 | 交易 rollback 回舊 Native 後，H2 PASS |
| H7 | Engine-only／Runtime-only 升級後回歸 | H2 PASS |

## 15. Risk Register

| # | 風險 | 影響 | 緩解 |
|---|---|---|---|
| R1 | Unified binary 與 HIL 過的 Native binary 不是同一份 bytes（重現性 build、strip、新增 flags） | 必須重做 HIL | §14 全套；舊 Native 目錄保留作為 rollback |
| R2 | 加入 `linuxgpiod`／`libgpiod` 後 Z2 函式庫相依改變 | Z2 上無法啟動 | Z2 已能執行 Generic（有 libgpiod.so.2，#1586 D3）；ldd allowlist 測試；H0 前先跑 `--version` |
| R3 | Catalog L2 仍以 0.12.0 為範圍，PPU 實際執行的是 5088 | 證據範圍誤讀 | 明確標註 frozen scope；U6 另開 Gate；UI 不宣稱 Unified 已取得 L2 |
| R4 | tcl 改名／刪除（約 40 個）影響研究 metadata | 研究 cfg 路徑失效 | 不在正式 Route；U6 處理 |
| R5 | XL lock 的 base blob 改變 | 證據鏈中斷 | 新增 lock v2，v1 保留 |
| R6 | Deploy 交易自動選定 Engine 被視為 fallback | 違反 No Automatic Fallback | 只會選定 Kit 明確鎖定的單一 `engine_id`，驗證失敗即拒絕，不會選其他目錄（Q2） |
| R7 | Admission 變更導致 `engine_id` 改變、Site Worker restart | 不必要的 restart | 只在 selection 真的改變時 restart，並在 Job gate 下執行 |
| R8 | `+dev` version 字串影響既有 regex 或檔名 | 安裝失敗 | U1 測試涵蓋 `RUNTIME_ID`、artifact 檔名、`check-pin` |
| R9 | A9 推論（線上 Engine 沒有 XL cfg）不正確 | 判斷錯誤 | 標示 NOT_VERIFIED (live)；部署前以唯讀方式列出 Z2 engine tree |
| R10 | ARMv7 QEMU 雙重建置的 CI 時間 | CI 變慢 | compile cache key 等於 `build_inputs_sha256`；admission 只需 repackage |

## 16. PR 切分與順序

```
U0（本 PR，docs） ─► U1 Unified Build ─► U2 Install/Select + Generic deploy retirement ─► Deploy+HIL ─► U4 Cleanup
                                     └► U3 Qualification migration（可與 U2 平行，或併入 U1）
                                                                                       U6 Catalog provider（另開 Gate）
```

## 17. 文件／ADR／TODO 更新

- 新增 [ADR-0011](../adr/0011-unified-plasma-openocd-engine.md)，記錄 Owner 決策與 gap。
- `docs/development/todo.md` 新增本計畫的條目。
- 實作時更新：`docs/deployment/z2-ps-installer.md`（engine 安裝與選定）、`docs/development/swd-abi5-openocd-dpidr-hil-runbook.md`（Route B 手動安裝退役）、`docs/architecture/openocd-versioned-provider-registry-v1.md`（frozen scope 註記）、`docs/development/plasma-embedded.md`（Engine lifecycle 一句話）。

## 18. 未解決問題（需 Owner 裁決）

| Q | 問題 | 建議 |
|---|---|---|
| Q1 | Unified Baseline 用 `5088db4c` 還是 v0.12.0 | **5088db4c**（§3） |
| Q2 | Install／Deploy 交易是否自動選定 Kit 鎖定的單一 Engine（可 rollback） | **是**。否則 fresh install 仍需要人工選定，無法達成「首次安裝即可燒錄」 |
| Q3 | `release/openocd.json` 本階段是否凍結為 Catalog provider pin（不再當 build input） | **凍結**。Unified build inputs 只放在 `openocd-engine-build.json`；Catalog 遷移由 U6 處理 |
| Q4 | Admission script 是否繼續放在 Engine payload 內（影響 `engine_id`，不觸發編譯） | **是**（沿用現行 identity 語意） |
| Q5 | Gateway `openocd-control-plane` 診斷要遷移到 selected engine，還是退役 | **遷移**（成本低，保留 Tcl RPC 自我檢查） |
| Q6 | 部署與 HIL 要納入 U2 的 Gate 1，還是另外批准 | 依 AGENTS，建議納入 U2 的 Gate 1，以便一次完成 |

---

## 19. Owner 決策與 U1 實作（2026-11-30）

### 19.1 Owner 決策

| Q | 決策 |
|---|---|
| Q1 | Baseline 採用 `5088db4c9154ca833c6d558381074b33672e127a`，標示為 `0.12.0+dev`。 |
| Q2 | 部署時自動選定 Runtime Kit 明確鎖定的 Engine（U2 實作）。 |
| Q3 | `release/openocd.json` 凍結為歷史 Catalog／Qualification Source Authority，不作為 Production Engine 的 Runtime Version Authority。 |
| Q4 | Admission 納入 Engine Artifact。Admission 變更只重新封裝，不重新編譯。 |
| Q5 | Gateway `openocd-control-plane` 改用選定的 Unified Engine，維持 dummy／noinit 範圍（U2 實作）。 |
| Q6 | Deployment、Selection、Rollback 與實體 HIL 一起納入 U2 Gate 1。 |

### 19.2 U1 契約（已實作）

| 項目 | 實作 |
|---|---|
| Build inputs | `release/plasma-openocd-engine.json`（`plasma.openocd.unified-engine-inputs.v1`）。分為：`upstream`（commit、`0.12.0+dev`、jimtcl gitlink `d5243a25…`）、`native_driver`、`compile`（與 Generic 相同的 digest-pinned Jammy images）、`packaging`（XL CFG、Admission）、`qualification`。 |
| Compile identity | `openocd-runtime.py engine-inputs` 產生 `build_inputs_sha256`，內容包含：upstream、16 個 native driver 檔案的 sha256、inject script sha256、image、apt、configure、cflags、recipe sha256。這個值在建置前就能算出，同時作為 CI cache key。**packaging 欄位不納入。** |
| Compile | `scripts/build-plasma-openocd.sh`：clean checkout → 驗證 jimtcl gitlink → 以 fail-closed 方式 inject `plasma_swd` → `SOURCE_DATE_EPOCH`（upstream 本身支援 `PKGBLDDATE`）→ 固定 `/build/openocd` 路徑 → `make install` → strip → upstream scripts 完整性檢查 → 記錄 adapter／target／flash registry → Host 上 `plasma_swd` 必須拒絕 init。最後由 `seal-compile` 寫出 `compile.json`。 |
| Packaging | `scripts/package-plasma-openocd.sh` 會在 digest-pinned 的 x86_64 映像內執行 `openocd-runtime.py package-engine`，因此 gzip 位元組不受 host zlib 影響；這支腳本與編譯腳本分開，不屬於 compile identity。封裝流程：驗證 compile inputs 與目前 inputs 相符（不同則回 `OPENOCD_COMPILE_INPUTS_MISMATCH`）→ 加入 `plasma_*` extension（不可遮蔽 upstream）與 Admission → 正規化 mode → 計算 payload digest → 產出 `engine_id = 0.12.0+dev-5088db4c9154-<payload[:16]>`，寫出 v3 `runtime.json`、`.sha256` sidecar 與 detached `.manifest.json`（內含 `artifact_sha256`）。 |
| Manifest v3 | `upstream_version`、`upstream_commit`、`plasma_driver_source_identity`、`build_inputs_sha256`、`target_arch`、`binary_sha256`、`scripts_sha256`、`upstream_scripts_sha256`、`admission_sha256`、`payload_sha256`、`engine_id`、`adapter_driver`、`driver_abi`，另含 registries 與 provenance。`artifact_sha256` 只存在 detached manifest 與 pin 中。 |
| Verify | `verify` 會逐項重算：payload、binary、scripts、admission、extensions、upstream scripts（排除 extension 後）、`engine_id`、build inputs hash，以及 driver 與 ABI。 |
| Pin | `release/plasma-openocd-engine-artifacts.json`。v3 的 `check-pin` 比對 `engine_id`、`payload_sha256`、`binary_sha256`、`build_inputs_sha256`、`artifact_sha256`。 |
| Install | v3 安裝到 `<product>/programming-engines/openocd/<engine_id>/`：不可變、可搬移，相同內容會 reuse，被竄改則以 exit 3 拒絕。**不寫** `install/openocd-runtime.json`，也**不選定** Engine（U2）。 |
| Qualify | `openocd-runtime.py qualify`：在 `--network none` 的 Jammy 容器中執行，涵蓋安裝／reuse、兩個 product root 的 relocation、對照 Generic 的 adapter／target／flash registry（扣除已審查的 upstream 移除項）、dummy、`plasma_swd` 兩種 init 拒絕、STM32F103C8 geometry、XL source lock v2 與兩個 bank。 |
| CI | `.github/workflows/plasma-openocd-engine.yml`：<br>• `unit`<br>• `build`：2 arch × 2 個獨立 replica<br>• `compare`：replica 相同、cache reuse 後重新封裝的結果相同、pin 正確<br>• `qualify`：與 pinned Generic 對照（Generic 也必須先通過 `check-pin`）；x86_64 另跑 Tcl RPC worker real test |

### 19.2a U1 Artifact Identity（`release/plasma-openocd-engine-artifacts.json`）

| | x86_64 | armv7l |
|---|---|---|
| `engine_id` | `0.12.0+dev-5088db4c9154-82b1547e404c5d51` | `0.12.0+dev-5088db4c9154-34adfdc96611923b` |
| `binary_sha256` | `c0f4a639…27c2` | `d7321624…0369` |
| `build_inputs_sha256` | `9d1c5330…c713` | `6c6ae8ec…71ae` |
| `artifact_sha256` | `e58c4942…faff` | `1cbcf85c…eafe` |
| `admission_sha256` | `fdfb24a3…ed7d`（與 Z2 現行 Native Engine 的 Admission 相同） | 同左 |

Reproducibility 證據：

- 每個 arch 都由 2 個 hosted runner 獨立建置，兩次結果位元組相同（runs 46376368452、46380591624），並與 pin 一致。
- x86_64 在 SWPC Docker 上另做 2 次本機編譯；經 pinned 映像封裝後，artifact 也與 CI 位元組相同。
- 從 cache 取出的 compile 重新封裝後，結果與原 artifact 相同。
- 只改 Admission 或只改 CFG 時，會重新封裝並產生新的 `engine_id`，`binary_sha256` 與 `build_inputs_sha256` 不變。

### 19.3 CFG 改名、移除與行為變更對現行 Caller 的影響

| 類別 | 結果 |
|---|---|
| Production Route／Runtime | 只使用 `target/stm32f1x.cfg` 與 `plasma_stm32f103xl.cfg`／`stm32f103xl.cfg`（相容名稱）。`stm32f1x.cfg` 在 5088 只有一行變更（`-chain-position` → `-tap`），已由 XL lock v2 記錄。 |
| Qualification evidence（`release/openocd-qualification`、`data/ic-support`） | 未變更：`kl25.cfg`、`swj-dp.tcl`、`interface/dummy.cfg`、`board/stm32f103c8_blue_pill.cfg`。<br>有變更：`stm32f1x.cfg`（如上）、`stm32f4x.cfg`（5 行，只出現在 metadata 測試中）。<br>**`klx.cfg` 是行為變更**：5088 改為強制 `transport select swd`，並使用 `swd newdap`。5088 的 dummy adapter 只支援 jtag，因此現有 KL25 Host readiness 驗證（`interface/dummy.cfg` + `kl25.cfg`）**不能直接轉移**到 Unified Engine，需要在 U3 重新設計後另外驗證。 |
| 被刪除或改名的 upstream CFG（約 40 個改名、7 個刪除） | 在現行 repo 中只有 `data/device-catalog/research/*` 引用（如 `gd32vf103`、`gd32e23x`、`stellaris`、`nrf51/52`、`hilscher_netx*`、`omap*`、`stm32mp1x`、`ti_*`），沒有 Production Route、Runtime 或 L2 qualification evidence 引用。 |
| Driver registry（相對 Generic） | 移除：adapter `aice`；target `nds32_v2`、`nds32_v3`、`nds32_v3m`；flash `rp2040`（改名為 `rp2xxx`）。PLASMA 都沒有 caller，已列入 inputs 的 `reviewed_upstream_removals`。<br>Unified 新增 30 個 adapter（含 `plasma_swd`、st-link、cmsis-dap、ftdi 等）、target `armv8r`，以及 14 個 flash driver。 |

### 19.4 既有證據邊界

- `release/openocd.json`、XL lock v1、`openocd-0.12.0-*.json` 與 Catalog L2/L3 都沒有修改，也沒有自動轉移到 Unified Engine。
- XL lock v2 的 `non_claims.catalog_level_promoted` 為 `false`。
- Generic 的 build、pin、Kit 與部署都維持不變。U1 的修改沒有動到 Generic recipe，且在本機以修改後的 `openocd-runtime.py` 重建 Generic x86_64，仍與 pin 相同。

### 19.5 Qualification Migration Plan（U3）

1. 在 Unified Engine 上重新驗證 STM32F103：
   - Host：C8 geometry 與 XL 已在 U1 完成。
   - 實體：在 U2 的 HIL 中執行。
2. KL25：依 `klx.cfg` 的 SWD-only 變更，重新設計 Host readiness（例如不在 dummy 上選 transport，只解析設定），之後另外出具證據。
3. Catalog provider 切換到 Unified identity（另開 Gate，即 U6），不得自動提升任何 level。

---

## 20. U2 實作：Kit、Install／Deploy Selection、Rollback、Generic 部署退役（2026-11-30）

### 20.1 契約

| 項目 | 實作 |
|---|---|
| Kit | `z2-ps-release.yml` 的 `plasma-openocd-engine` job 只產出 pinned Unified ARMv7 Engine。重用順序：pinned artifact 本身（cache key = pin 的 `artifact_sha256`，不編譯、不封裝）→ 同 `build_inputs_sha256` 的 sealed compile（只重新封裝）→ 兩者都沒有才編譯。每條路徑都必須 `check-pin`；Kit job 再 `check-pin` 一次並要求剛好一個 Engine。Generic job 已移除。 |
| Installer | 只有 `openocd-runtime.py install`。PPU 端使用 `--require-unified`：Generic（v1/v2）artifact 在任何寫入前拒絕（exit 3、`mutation=false`、`OPENOCD_ENGINE_NOT_UNIFIED`）。相同 `engine_id` 已安裝且位元組相同 → reuse。v3 不寫 `install/openocd-runtime.json`。 |
| Selection authority | `ppu_site_engine.py`（`install`／`install-selected-admission` 已移除）：讀 v3 `plasma-runtime.json`（`engine_id == 目錄名`、`binary_sha256`、`admission_sha256`、driver／ABI），pre-U2 v1 `plasma-engine.json` 只為明確 rollback 保留可選，Generic（schema 2）回 `ENGINE_NOT_SITE_CAPABLE`。`selection_for_engine(engine_id)` 只處理 Kit 指名的一個 Engine，不猜目錄、不 fallback；SWCLK 沿用現有 record（首次 2000 kHz）。新增 `status`。 |
| Deploy 交易 | `plasmactl-z2-ps` 安裝後把 `engine_id` 傳給 coordinator（`--openocd-engine-id`）。coordinator 從**已驗證 Release 的 control plane**（同 commit）載入 `ppu_site_engine.py`，在 verify 階段檢查 Engine 與 Release `site_adapter` ABI（失敗 = `verify_failed`，零變更）。control plane 安裝後、Runtime activation 前，若 selection 會改變：先把 previous record 完整 bytes＋SHA-256 寫入 `deployment-engine-selection.json`（0600、同 lock、同 transaction id），再原子寫入新 record，並以 Worker 自己的 `load_engine` 驗證。Selection 不變（Runtime-only、同 Release 重部署）→ 不寫、不切換。 |
| Rollback／失敗／中斷 | Activation rollback（`on_rollback`）先還原 selection，再還原 control plane 並重啟 Worker；任何非 `runtime_active` 結局（含 installer 自身 rollback 前的例外）都還原 previous selection；中斷的交易在下一次 admission 時還原（冪等），交易仍維持 `recovery_required`，不盲目重送。 |
| 為何不寫進 `deployment.json` | pre-U2 coordinator 以 `DeploymentRecord(**journal)` 讀 journal，未知欄位即判定 unreadable；之後 rollback 到舊 Runtime 時仍需讀得懂 journal，所以 Engine 交易紀錄是同目錄的獨立檔。 |
| status／verify | `plasmactl status z2-ps` 顯示 Selected `engine_id`、版本、binary digest、driver ABI、SWCLK；`verify` 要求 selection READY（本次有安裝時要等於 Kit Engine）。 |
| Gateway 診斷 | `openocd-control-plane` 讀 `site-worker-engine.json`，重新檢查 binary digest，以 dummy＋Tcl `version` 執行 Selected Engine；沒有 selection = `INTERFACE_NOT_CONFIGURED`（不 fallback 到 receipt）。 |
| 保留 | #1584 exit 3／`mutation=false`／preinstall-recovery 分類（plasmactl 的安裝訊息字串不變）、Batch、Site Ownership、FPGA Binding、Managed Lifecycle、Root Guard。Z2 歷史 Engine 目錄不刪除。 |
| 移除 | `scripts/plasma_site2_engine_maintenance_path2.py`（一次性工具，已 pin 到退役的 Admission `c6dd05e6`，且依賴已移除的 `install-selected-admission`）。 |

### 20.2 證據

- Host-only：`test_unified_engine_deployment_transaction.py`（Fresh install、Engine-only／Runtime-only、同 Release 重部署、Artifact reuse、無效 digest／ABI／Generic／id 拒絕、selection 寫入失敗、activation rollback、control plane rollback 失敗、非預期失敗、中斷復原、journal 相容性、Generic artifact exit 3）、`test_ppu_site_engine.py`、`test_openocd_control_plane_diagnostic.py`、workflow 契約測試。
- Physical：[U2 deploy + HIL evidence](../evidence/unified-openocd-u2-2026-11-30/README.md)。

---

## 21. Final Consolidation（U3＋U4＋U6，Owner Gate 1 2026-11-30）

Owner 決策：研發階段不保留 Generic 與 Legacy Native Engine 的向下相容，直接收斂到已通過 #1590 HIL 的 Unified Engine。U5（獨立 Engine Release）暫緩；#1585 另案。

### 21.1 移除（Replace-by-Default／Anti-Resurrection）

| 類別 | 移除項目 |
|---|---|
| Generic Build | `scripts/build-openocd-runtime.sh`、`release/openocd-engine-build.json`、`release/openocd-artifacts.json`、`openocd-engine-reproducibility.yml`、engine workflow 的 Generic reference 步驟（改為 `required_target_types`／`required_flash_drivers`） |
| Legacy Native | `swd-openocd5088-armv7-candidate.yml`、`scripts/ci/{openocd5088-armv7-cache.py,build-,verify-openocd5088-armv7.sh}`、對應測試與文件、`scripts/z2/hil/abi5_openocd_dpidr/deploy_tpl.py` |
| Schema／Installer | `openocd-runtime.py` 的 `build`、Manifest v1/v2 verify／install、`install/openocd-runtime.json` receipt、`--require-unified`；非 v3 一律在寫入前拒絕（exit 3、`OPENOCD_ENGINE_NOT_UNIFIED`） |
| Selection | `ppu_site_engine.py` 的 v1 `plasma-engine.json` 解析；只選 Manifest v3 |
| 其他 | `openocd-control-plane-armv7-acceptance.py`（讀 Generic receipt，無 caller） |

保留：`inject-plasma-openocd5088-native.py`（Unified 編譯輸入）、`python-tests.yml` 的 `swd-openocd-native`（Native Driver 編譯檢查）、Z2 上的歷史 Engine 目錄與 receipt（有效 rollback 目標，不刪）。

**Rollback：** 回到 pre-Unified Runtime（例如 `731db3b95c19`）時，交易 rollback 寫回前一份 selection record 的原始 bytes，並還原該 Runtime 自己的 control plane（其 `ppu_site_engine.py` 能讀 v1）。Worker 的 `load_engine` 只看 record 與 binary／admission digest，所以 rollback 不受影響（Host-only 測試涵蓋）。手動選回 Native 需要使用舊 Kit 的工具。

### 21.2 Software Qualification Validators

| Validator | 變更 |
|---|---|
| `validate_stm32f103_openocd_real_binary.py` | `--engine-root`（已安裝的 Unified Engine 目錄）。Engine 身分取自 `plasma-runtime.json`，再對照 pins 檔確認 `engine_id`、`binary_sha256`、`payload_sha256` 一致。Banner 必須等於 manifest 的 version 與 commit。`stm32f1x.cfg` 以 XL lock v2 的 Git blob 鎖定。不再寫死 version、commit 或安裝路徑。 |
| `validate_nxp_kl25_runtime_readiness.py` | 同樣改用 `--engine-root`。CFG 以新的 KL25 Unified CFG lock（`nxp-kl25-unified-target-config-source-lock-v1.json`）驗證：鎖定 kl25、klx、swj-dp 的 blob 與 sha256，並以 0.12.0 blob 串接回 source review v2。 |
| 共用 | 新增 `data/ic-support/unified_openocd_engine.py`，處理已安裝 Engine 身分與 pin 綁定。 |

**KL25 SWD-only 處理（不改官方 CFG、不偽造能力）：** 5088 的 `klx.cfg` 強制 `transport select swd`，而 dummy adapter 只宣告 `{ jtag }`。

- 改用已編入的 `remote_bitbang` adapter。它真實宣告 `{ jtag swd }`，在 `noinit` 下從不初始化，並指向不存在的 Unix socket（`port 0`、`host /nonexistent/...`），因此即使誤觸 init 也連不到任何裝置。CI 另以 `--network none` 執行。
- dummy＋kl25 作為 negative control，必須以 transport 錯誤失敗。
- 解析結果須與 lock 契約相同：transport `swd`、target `kl25.cpu`、bank `kl25.pflash`／`kinetis`、base 0、size 0（未 probe，不宣稱 geometry）。
- Evidence 中 `adapter_initialized=false`、`swd_session_qualified=false`；KL25 維持 L1 CANDIDATE。

**CI：** `ic-support-validation.yml` 新增 `unified-engine-software-qualification` job（x86_64＋ARMv7 QEMU）。取得 Engine 的順序：

1. pinned artifact cache；
2. 沒有 artifact 時，重新封裝 sealed compile；
3. 兩者皆無則 fail，不在此 job 編譯。

接著必須通過 `check-pin`，再在 `--network none` 的 Jammy 容器中執行 install 與兩個 validator。

**重用的 U1 證據（未重跑）：**

- STM32F103 C8 single-bank geometry、XL dual-bank（lock v2）、Tcl RPC real worker、dummy、`plasma_swd` init denial、CFG integrity（`openocd-runtime.py qualify`）；
- U1 reproducibility run 46376368452；
- U2 實機 HIL。

### 21.3 Catalog Provider／Source Lock／L2

- **Provider：** `plasma-openocd`（`PLASMA OpenOCD`），version `0.12.0+dev`，commit `5088db4c…`，runtime_id `0.12.0+dev-5088db4c9154`，唯一來源是 `release/plasma-openocd-engine.json`。以下模組全部改讀這個檔案，不再讀 `release/openocd.json`：
  - `backend_source_reference.load_pinned_upstream`
  - `backend_provenance`
  - `backend_candidate_registry`
  - `openocd_provider_registry`
- **L2：** `plasma-openocd-5088db4c9154-stm32f1-source-lock-v2.json` 以 old blob → new blob 的方式審查 v1 鎖定的三個上游檔案，並記錄 `core.c`：
  - `stm32f1x.cfg`：`-chain-position` → `-tap`。
  - `stm32f1x.c`：只有 log 格式與 APM32F0 Cortex-M0+ 分支。
  - `tcl.c`：失敗時改為回報並回傳錯誤；新增 `flash read_memory`；`flash list` 改為 command handler；E/P/V/R 語意不變。

  這份 lock 只重新綁定 v1 lock。Registry 仍以凍結的 0.12.0 身分驗證歷史 packet，再把現行 Provider 換成 Unified（`historical_source_lock_id`／`historical_provider` 會保留）。SQLite L2 發佈時，packet、route authority 與 applicability 對照歷史 lock；發佈出去的 provider 與 route reference 則是現行 Unified。
- **KL25：** `nxp_kl25_qualification` 的 Provider 改為 `plasma-openocd`，並以 KL25 Unified CFG lock 綁定 Engine commit 與 0.12.0 review。
- **Microchip PIC32MX／SAML1x（Owner 裁決）：** 保留為 0.12.0 歷史研究 identity，不改寫 Production CSV。
- **研究能力：** ST H5／C5 fork 等研究驗證器維持獨立，不是產品相依。`release/openocd.json` 原樣保留為 0.12.0 研究與歷史 identity；測試確保沒有產品程式碼讀取它。

### 21.4 L3（重用 U2 HIL，Owner 裁決）

L3 v1 綁定的是 `openocd-upstream 0.12.0`，以及已退役的 `flash_cycle` Job 形狀，因此原樣保留為歷史。新的 `l3-configurations-v2.json`（schema v2）把 STM32F103C8T6 Site 2 direct-wire 的設定綁定到下列證據：

- U2 H2 job `job-20261130-120026-6c72fc61`（batch `125bbef8`）：Manager run record 與 receipt v3。檢查 E/P/V、`readback == image`、attempts 1、`safe_off_state=VERIFIED`。
- 12:00:04Z 的 `plasmactl verify`：Selection READY、`engine_id …34adfdc96611923b`、binary `d7321624…`、Runtime `ce48e5955950`、G13 `device_id`。萃取出的 JSON 與 capture（SSH pty 的 CRLF 正規化為 LF，原始 digest 一併記錄）都以 SHA256 鎖定。

`physical_compatibility.py` 改用 receipt v3 契約。Socket route 必須有 receipt 綁定的 fixture identity。`l3-family-ready-v2.json` 以新的 anchor 與 Provider 重新綁定同樣的 76 個 Family Ready ICPN（另加 1 個 anchor，合計 L3 77）。Product projection 的 engine 欄位改為 `engine_id`／`runtime_release`。

### 21.5 Upstream CFG 改名／刪除影響盤點

`9ea7f3d6..5088db4c` 的 `tcl/` 共有 248 A、15 D、391 M、127 R。

- **會執行 binary 的 validator** 只有上述兩個，都已遷移。
- **以 Git blob 鎖定上游檔案的 metadata validator：** 歷史 packet 仍鎖定 0.12.0，現行 Provider 由 v2 lock 重新綁定。
  - `openocd_software_qualification`、`nxp_kl25_qualification`：已處理。
  - Microchip：保留為歷史。
- **被刪除或改名的 CFG**（例如 gd32vf103、gd32e23x、stellaris、nrf51/52、hilscher、stm32mp1x、ti/*）只出現在 `data/device-catalog/research/*` 的研究資料中，沒有 Production Route 或 L2/L3 引用。日後若把這些研究清單提升為產品，需要先對照 5088 重新映射。
