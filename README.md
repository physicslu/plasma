# Plasma

Plasma 的長期定位為 **Open Programming Platform (OPP，開放式燒錄平台)**，保留 **Open Programming Framework (OPF)** 為軟體框架。使用者自備主控、可程式化 Engine 與模組化 DIB 是核准的發展方向，詳見 [ADR-0009](docs/adr/0009-open-programming-platform.md)。

目前實作仍是以 PYNQ-Z2（Z2）為硬體開發平台的多 Site IC programming system prototype；Raspberry Pi 與外接 FPGA 尚未取得資格。
一台實體燒錄設備建模為 **Plasma Programming Unit (PPU)**；每個 PPU 內含 1～8 個可獨立排程與執行工作的 **Programming Sites**。

Canonical domain hierarchy：

```text
Plasma System
└── Facility
    └── PPU
        ├── SITE 1
        ├── SITE 2
        └── ... SITE N
```

Canonical Site ID 從 **1** 開始，不存在 `SITE 0`。目前 prototype 預設啟用 SITE 1、SITE 2，其餘 Site 依 PPU configuration 決定是否啟用。

## 目前目錄

- `pl/`：Zynq Programmable Logic 的 RTL、constraints、模擬、verification 與 Vivado 建置資產。
- `software/python/`：Plasma PPU control plane、Protocol v3.3 TCP Server、CLI、Plasma Gateway、共用 Python distribution manifest 與測試。
- `controller/manager/`：Plasma Manager 原始碼與設定範例；安裝 namespace 仍為 `plasma_manager`。
- `controller/web/`：React + TypeScript Plasma Control Station Web，包括 PMode 與 EMode。
- `controller/bff/`：same-origin Console/BFF relay，轉發瀏覽器請求到 Plasma Manager。
- `controller/storage/`：Controller-local storage（Catalog SQLite 等）。
- `controller/packaging/`：Control Station 打包與安裝器（macOS / Windows / 共用工具）。
- `controller/utilities/`：安裝相關 utilities。
- `controller/integration/`：BFF / Manager 整合測試。
- `data/device-catalog/`：ICPN commercial identity、canonical metadata 與 selectable Production catalog。
- `data/ic-support/`：AI-assisted manufacturer-evidence / programming-method research artifacts；不是 production runtime authority。
- `scripts/plasmactl`：integration host 的更新、測試、systemd reconciliation、重啟與服務管理入口。
- `docs/`：architecture、development 與 deployment 文件。

## Current engineering workstreams

Plasma 目前將工程活動明確分成三條獨立 workstream：

| Workstream | 回答的問題 | 主要 authority |
|---|---|---|
| **SW/PPU** | Plasma 產品現在實際能執行什麼？ | software/PS/PL/runtime/package/release |
| **ICPN** | User 可以選哪些 exact commercial IC？ | commercial identity / canonical catalog |
| **AI IC Support** | 從 manufacturer evidence 可以研究出什麼燒錄知識／方法？ | evidence / semantic extraction / candidate programming method |

另有 **REPO** domain 專門處理 documentation、terminology、security 與 CI boundary governance。

核心邊界：

```text
ICPN admitted
    != AI programming method researched
    != OpenOCD supported
    != PPU implemented
    != Socket available
    != electrical / HIL qualified
```

因此 ICPN 數量是 selectable inventory；OpenOCD、PPU、Socket、electrical、HIL/physical programming 是每顆 IC 的 capability / qualification status，不是 catalog admission 的同義詞。

Canonical workstream ownership contract：[`WORKSTREAMS.md`](WORKSTREAMS.md)。
Machine-readable CI ownership registry：`.github/ci-workstreams.json`。

## Current software path

Formal Control Station path：

```text
Browser / Plasma Control Station
        |
        | same-origin Console / BFF
        v
Plasma Manager
        |
        | selected PPU routing
        v
Plasma Gateway
        |
        | Plasma Gateway API
        | Programming Asset -> normalize -> Image
        | Plasma Protocol v3.3 / PLASMA33
        v
Plasma Server
        |
        v
SiteManager / SiteWorker
        |
        v
execution route: mock_workflow | openocd | plasma_native
        |
        v  (real hardware path, Z2 PS)
PS-local OpenOCD -> UNIX WordPort / RemoteBitbang -> MMIO
        |
        v  (Z2 PL)
PL SWD image -> PMOD SWCLK/SWDIO -> DUT
```

硬體執行邊界：SWPC 只跑 Web／Controller／BFF；live OpenOCD 與 WordPort bridge 在 Z2 PS；SWD 腳位 I/O 在 Z2 PL（見 [`AGENTS.md`](AGENTS.md)、[OpenOCD architecture](docs/architecture/ic-support-openocd-plan-executor.md)）。目前 main 上的實體 PoC 是 Blue Pill SWD 路徑（[SWD retirement map](docs/development/swd-legacy-path-retirement.md)）；這不代表已完成 production 硬體資格或多 Site 實機驗證。Mock route 仍是預設的軟體驗證路徑。

Engineering Mode 的 `Programming` workspace 是 canonical single-PPU engineering programming UI。退休的 `SITE MATRIX / PPU CONTROL` Single PPU Programming frontend 不再構成第二條產品控制路徑；PPU 本身仍保留 autonomous execution、Plasma Gateway API、Job、Site 與 diagnostics backend capability。

PPU 是 autonomous execution node；deterministic programming execution 發生在 PPU，不由 Manager 取代。Manager 負責 Control Station 的 PPU registry、observation 與 managed routing ownership。

目前 Plasma Gateway 使用 Python standard-library `ThreadingHTTPServer` 與 REST polling；**不是 FastAPI，也沒有使用 WebSocket**。既有 package/module/service identifiers（例如 `plasma_web`、`gateway.py`、`plasma-web.service`）保留 compatibility，不改變 product-facing component name。

Canonical network terminology：

```text
Plasma Gateway          PPU 上的 northbound API service
Plasma Gateway API      該 service 的 REST contract
Plasma Gateway Endpoint 例如 http://192.168.2.99:18080
Default Gateway         Linux eth0 的 Layer-3 next-hop router
```

Protocol v3.3 的 canonical wire identity 是 one-based `site_id = 1..N`。Plasma 仍在開發期，current runtime 不維護退休的 zero-based Programmer/Channel compatibility model。

Programming data 分層：

```text
Web REST v3 input   -> Programming Asset
Parser/Normalizer   -> Normalized Image
Protocol v3.3       -> Image execution data
```

Programming Asset 可擴充 Image、Key、Option、Serial Number、Calibration；目前只有 `image + binary` normalizer 已實作，其餘未實作組合 fail closed。

## 文件入口

- Workstream ownership：[`WORKSTREAMS.md`](WORKSTREAMS.md)
- 全部文件與狀態索引：[`docs/README.md`](docs/README.md)
- Operator 操作指南：[`docs/operator/plasma-console-guide.md`](docs/operator/plasma-console-guide.md)
- Domain / naming / identity：[`docs/architecture/domain-naming-migration.md`](docs/architecture/domain-naming-migration.md)
- Facility / PPU / Site architecture：[`docs/architecture/ppu-facility-sites.md`](docs/architecture/ppu-facility-sites.md)
- Web REST API Contract v3：[`docs/architecture/web-rest-api-contract.md`](docs/architecture/web-rest-api-contract.md)
- Plasma Gateway 通訊與異常復原：[`docs/architecture/gateway-communication-recovery.md`](docs/architecture/gateway-communication-recovery.md)
- PPU Network Configuration：[`docs/architecture/ppu-network-configuration.md`](docs/architecture/ppu-network-configuration.md)
- Engineering Programming observability / audit contract：[`docs/architecture/engineering-programming-observability.md`](docs/architecture/engineering-programming-observability.md)
- Control Station / Manager architecture：[`docs/architecture/configuration-architecture.md`](docs/architecture/configuration-architecture.md)
- Manager contract：[`docs/development/plasma-manager.md`](docs/development/plasma-manager.md)
- 開發治理入口：[`AGENTS.md`](AGENTS.md)、[術語表](docs/glossary.md)
- PPU 部署入口（正式部署／工程部署兩條路線）：[`docs/deployment/ppu-deployment-start-here.md`](docs/deployment/ppu-deployment-start-here.md)
- Protocol v3.3：[`software/python/docs/protocol.md`](software/python/docs/protocol.md)
- Python software：[`software/python/README.md`](software/python/README.md)
- Control Station Web：[`controller/web/README.md`](controller/web/README.md)
- FPGA / PL：[`pl/README.md`](pl/README.md)
- Multi-machine development：[`docs/development/multi-machine-development-guide.md`](docs/development/multi-machine-development-guide.md)
- Integration-host deployment：[`docs/development/swpc-deployment.md`](docs/development/swpc-deployment.md)
- Render Free public Mock demo（僅 Mock 展示，不是產品佈署路徑）：[`docs/deployment/render-free-public-demo.md`](docs/deployment/render-free-public-demo.md)
- Codex Cloud：[`docs/development/codex-cloud-environment.md`](docs/development/codex-cloud-environment.md)
- Local AI / Cline / Ollama：[`docs/development/local-ai-development-guide.md`](docs/development/local-ai-development-guide.md)

## Validation boundary

Mock、CI、SWPC deployment、Windows/macOS Control Station acceptance、Vivado implementation、Z2 runtime 與 real IC programming 是不同的驗證層。任何一層 PASS 都不能被擴大解讀成尚未實際執行的下一層驗證成功。
