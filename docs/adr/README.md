# Plasma Architecture Decision Records

本目錄保存 Plasma 的 Architecture Decision Records（ADR），包含 Proposed、Accepted 與 Superseded 狀態；只有 Accepted 是現行決策。ADR 用於記錄會長期影響產品架構、runtime ownership、部署、相容性或安全邊界的決策；一般設計說明仍放在 `docs/architecture/`，部署實作與驗收說明仍放在 `docs/deployment/`。

## Status

- **Proposed** — 尚在評估，不能視為產品契約。
- **Accepted** — 已核准，後續實作與文件應遵循；若現況尚未完全符合，必須明確記錄 migration gap。
- **Superseded** — 已由後續 ADR 取代，保留作決策歷史。
- **Deprecated** — 不應再用於新設計，但尚未由單一 ADR 完整取代。

## Records

| ADR | Status | Decision |
|---|---|---|
| [ADR-0001](0001-pynq-system-python-plasma-runtime-separation.md) | Accepted | PYNQ System Python 與 Plasma PPU Python Runtime 分離；Plasma 不依賴或取代 PYNQ System Python。 |
| [ADR-0002](0002-openocd-software-qualified-catalog-visibility.md) | Accepted | 統一 Catalog Level：L0 `DISCOVERED` → L1 `PROGRAMMING_CANDIDATE` → L2 `PROGRAMMABLE` → L3 `PLASMA_VERIFIED`；L0 internal-only，Customer IC Selector 顯示 L1–L3，Job Picker 僅 L2/L3。Catalog visibility、Job selection 與 execution entitlement 分離。 |
| [ADR-0003](0003-runtime-fpga-driver-reconfiguration-boundary.md) | Superseded | Runtime FPGA Driver／UIO 選型候選與固定 Image 方向；Image 生命週期與 reload 立場已由 ADR-0004 取代，UIO／Driver 分析僅供參考。 |
| [ADR-0004](0004-fpga-image-lifecycle-and-job-driven-loading.md) | Accepted | FPGA Image＋Manifest 配對、Keep Loaded、Golden 僅於明確選擇或故障時還原；Console 決定 FPGA Package 傳送，進入燒錄流程時由 PS FPGA Hardware Manager 在 PPU 層級比對並載入所需 bitstream（DEP-B 已 Host-only 實作；實體切換 NOT_RUN）。 |

| [ADR-0004](0004-project-isolated-fpga-build-path2-operator-cli.md) | **Accepted (Owner decision; PR #1189 pending merge)** | 新 FPGA Image／Board 對應獨立可重現 Vivado Project，正式 SWPC Build 採 Path 2 `operator-cli`；F1-B 專屬 Build Engine 進入分階段退役，尚未關閉。 |

| [ADR-0005](0005-independent-swd-ip-guarded-bitbang.md) | **Superseded by ADR-0006** | 歷史 SWD Debug Bitbang 候選架構；非目前實作方向。 |
| [ADR-0007](0007-ppu-reload-fence-per-site-locking.md) | **Accepted (Owner decision; PR #1189 Draft)** | PPU Image/Reload 共享／獨占 Fence 與 per-Site 獨占鎖；保留 protected Root supervisor.lock，Host-only 驗證並行與 Reload 拒絕，不宣稱實機驗證。 |
| [ADR-0006](0006-independent-swd-engine-and-future-gpio-bus.md) | **Accepted (Owner decision; PR #1189 Draft)** | 雙獨立 SWD NORMAL Engine，移除 SWD Debug Bitbang／0x3C／0x40；只保留 OFF/NORMAL，未來 GPIO Bus 與 JTAG/SPI/UART/I²C 為獨立周邊，尚未實作。 |
| [ADR-0008](0008-local-owner-mode.md) | **Accepted policy / implementation pending (Owner decision 2026-11-09)** | PLASMA PPU 預設 Local Owner Mode：無帳號／雲端／License／人工 Token／原廠授權依賴；本機設備控制權與交易安全憑證分離，保留硬體安全／UNKNOWN 復原；P2/P1/P3 實作尚未完成。 |

| [ADR-0009](0009-open-programming-platform.md) | **Accepted policy / implementation pending (Owner decision 2026-11-14)** | PLASMA OPP 為開放式燒錄平台；保留 OPF 軟體框架，主控開放、Engine/DIB 模組化與介面標準化。現行執行契約不變。 |

| [ADR-0010](0010-unified-site-scheduler-repeat-work-order.md) | **Accepted (implementation pending)** | EMode/PMode 共用單一 Scheduler／Repeat Engine；Manual 1～10000、Automation 以全域 PASS Target Quantity 計數，per-Site 並行、安全對帳與有限補量。僅架構凍結，未實作／未 HIL。 |

| [ADR-0011](0011-unified-plasma-openocd-engine.md) | **Accepted (Owner decision 2026-11-30; implementation pending)** | 單一 PLASMA OpenOCD Engine（Upstream + `plasma_swd` + `plasma_*` CFG），套用 #1584 Artifact Lifecycle；Generic Engine 退出 PPU 部署相依。僅設計，未實作／未部署／HIL NOT_RUN。 |
| [ADR-0012](0012-controller-fastapi-rest-sse.md) | Proposed implementation (Gate 1 approved) | Controller-only FastAPI / SSE migration; production entrypoint and packaging pending. |

## Maintenance rule

新增或取代架構決策時：

1. 新增一份不可變更決策歷史意義的 ADR；重大方向改變應以新 ADR supersede 舊 ADR，而不是改寫歷史。
2. 更新本 index 的狀態與關聯。
3. 更新 `docs/README.md`，確保 documentation integrity guard 可以追蹤所有 `docs/**/*.md`。
4. 若 ADR 與現有 Current contract 或程式實作存在 gap，必須在 ADR 的 Consequences / Migration 中明確列出，不能把規劃誤寫成已完成能力。
