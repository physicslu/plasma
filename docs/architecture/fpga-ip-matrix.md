# PLASMA — FPGA IP Matrix / 實機驗收矩陣

> v1.0｜2026-12-27（Asia/Taipei）  
> 唯讀盤點基準：`physicslu/plasma@7f5b10c3077c681495623720a53a7118bcd5ac99`。  
> 用途：產品架構、FPGA Image 選型、IP/PS 整合以及實機驗收排程。  
> 本文為工程索引，不是新的 release manifest、Catalog qualification 或硬體操作授權。證據依原始 SHA 與驗收範圍引用；未重跑 Build、未部署、未操作硬體。

## 1. 首要判定：已實機驗收 vs 尚未實機驗收

**目前有完整實機 IC 燒錄證據的 FPGA Image：A、B（SWD，2 Sites）。4-Site Universal 的實機暫存器驗收並不等於四顆 IC 同時燒錄驗收。**

驗收層級：
- **HIL-PASS**：已實機執行指定操作，僅限原證據的板、Image、DUT、Site、操作及版本。
- **HIL-PARTIAL**：真實硬體已測部分能力（載入、Identity、暫存器或 DPIDR 等），尚未證明完整目標。
- **HOST-PASS**：RTL/Vivado/XSim/軟體主機測試通過；不是實機驗收。
- **NOT TESTED**：有實作或設計但沒有找到對應實機證據；不代表已知失敗。
- **DEFERRED**：Owner 已延後；不可視為正式產品資格。

| Image / 功能 | 已實機驗收 | 尚未實機驗收 | 總判定 |
|---|---|---|---|
| FPGA-A：7020 SWD OPP 2-Site | Sites 1/2 E/P/V；歷史雙 Site 並行與 readback | 四 Site（Image 不具備）、完整電氣保護 | HIL-PASS，限既有 SWD 範圍 |
| FPGA-B：7020 Independent SWD 2-Site | Sites 1/2 SWD E/P/V、readback、雙 Site 並行 | 四 Site（Image 不具備）、完整電氣保護 | HIL-PASS，限既有 SWD 範圍 |
| FPGA-C：7020 Universal v3 4-Site | FPGA load、Identity、Common、Pin Router ABI 2.0、Site 2 DPIDR | E/P/V、Sites 3/4 SWD、4-Site 並行燒錄、SPI/IIC/UART 實體通訊與電氣保護 | HIL-PARTIAL；無 Programming grant |
| 7020 Universal 可程式化 SPI 工程版 | 未找到對應 Image 實機證據 | 實機 SPI SCK、read/verify、erase/program、四 Site | HOST-PASS（指定歷史 Build） |
| 7010 Universal 4-Site | 無對應實機證據 | PS DDR/MIO、開機、Image 載入、protocol/DUT、4-Site | HOST-PASS / DEFERRED |
| 7010 protocol-specific profiles | 無對應實機證據 | 同上；新版獨立 Image 仍須個別 Build/驗收 | 歷史 HOST-PASS |
| 8-Site 實體 FPGA | 無 | 所有八 Site 物理驗收、時序和資源 | 規劃，NOT TESTED |

E/P/V = Erase / Program / Verify。讀回、SAFE_OFF、電氣保護須分別判定。2026-12-27 的 520 Batch 未在本盤點中列為完成的 Evidence Lock；取得正式結果後再更新本表。Mock 64-Site 不能替代實體 PL/DUT qualification。

## 2. FPGA IP Inventory 與驗收矩陣

數量以 Universal 4-Site v3 為基準；SPI Divider 僅適用相應 v4 工程版。A/B 欄僅列出 Image 實際配置。

| IP | 來源／主要實作 | A | B | C v3 | 已實機驗收 | 未完成實機驗收 |
|---|---|---:|---:|---:|---|---|
| SWD Engine ABI v5 | [pl/rtl/swd](https://github.com/physicslu/plasma/tree/7f5b10c3077c681495623720a53a7118bcd5ac99/pl/rtl/swd) | 2 | 2 | 4 | A/B Sites 1/2 E/P/V；C Site 2 DPIDR | C Sites 3/4、四顆並行 E/P/V、完整電氣 |
| OPP Common v1 | [opp_common_axi_lite_v1.sv](https://github.com/physicslu/plasma/blob/7f5b10c3077c681495623720a53a7118bcd5ac99/pl/rtl/bus/opp_common_axi_lite_v1.sv) | 1 | 0 | 1 | A/C Identity、Common Register | 量產完整安全訊號 |
| AXI UART16550 | AMD Native IP | 0 | 0 | 4 | 歷史 Universal 寄存器 LCR/IER/SCR 及隔離 | 實體 UART frame/baud/1 Mbaud、bootloader programming |
| AXI Quad SPI | AMD Native IP | 0 | 0 | 4 | 歷史 Universal SPICR/DGIER 寄存器觀測 | SCK/CS/電氣、NOR read/verify/erase/program |
| AXI IIC | AMD Native IP | 0 | 0 | 4 | 歷史 Universal CR/GIE/PIRQ 及隔離 | 實體 IIC 通訊、EEPROM program/read/verify、實測 SCL |
| Pin Router / GPIO | [pl/rtl/site](https://github.com/physicslu/plasma/tree/7f5b10c3077c681495623720a53a7118bcd5ac99/pl/rtl/site)；ABI 2.0 | 0 | 0 | 4 | C Pin Router ABI 2.0；歷史 Universal SHADOW / 隔離 | 真實各協定 routing、所有 GPIO 外部操作、電氣 Hi-Z |
| LT02 MMIO Loopback | 診斷 IP | 1 | 0 | 1 | 歷史 Universal CRC/length 10/10 | 非 DUT programming IP；不以它宣稱外部匯流排通過 |
| AXI Interconnect | AMD，PS GP0 與各 Site fabric | 有 | 有 | 有 | A/B SWD；歷史 C identity / 寄存器 | C 真實多協定併發 / 性能 |
| AXI INTC | AMD，Universal 固定 20 slots | — | — | 1 | 歷史 Universal reset registers | Linux GIC/IRQ 實體服務及負載 |
| SPI programmable divider | [IP-4A.1](https://github.com/physicslu/plasma/blob/7f5b10c3077c681495623720a53a7118bcd5ac99/pl/projects/multi-protocol-native/spi-programmable-clock.md) | 0 | 0 | 0 | 未找到；v4 工程版每 Site 一個 | 實際 SCK、切速、DUT HIL |
| Pad Guard | Site-local digital OE/route guard | — | — | 4 | 歷史數位狀態觀測，不是電氣保護 | 外部 PERMIT/FAULT、獨立電源保護 |

注意：原 IP-2B register HIL 使用 source `c2c3c179d6cb` 的較早 Image；不能把其全數寄存器結果自動套用到 C。C 的較新實機範圍以 FPGA_LIBRARY 的 verified 清單為準（§3）。IP-2E 開發 Image 的外部 PERMIT/FAULT 被固定邏輯取代，不能感知外部 Power Fault。SAFE_OFF / PAD_OE / STATUS.SAFE 均不是 DUT 斷電或電氣保護證明。

## 3. Image Identity / 發行與實機資格

| 編號 | Exact Image ID | Source SHA | Vivado run | FPGA / Site | Programming qualification |
|---|---|---|---|---|---|
| A | z2-swd-opp-v1-cd216fca3509 | cd216fca35090b365b6f42bf39fa69a2729fb0d0 | [46276576435](https://github.com/physicslu/plasma/actions/runs/46276576435) | XC7Z020 / 2 | Factory library SWD EPV Sites 1–2 |
| B | z2-independent-swd-v5-d0add58c | d0add58c3e36ce930b812ec9eb1e37f22c95a615 | [41648270405](https://github.com/physicslu/plasma/actions/runs/41648270405) | XC7Z020 / 2 | 歷史 HIL／exact selected Bundle；不是現行預設 library 新增 grant |
| C | plasma-multi-v3-pynq-z2-4s-m15-b7b35543600d | b7b35543600dd4359f140942326fe067c7a09860 | [46898668743](https://github.com/physicslu/plasma/actions/runs/46898668743) | XC7Z020 / 4 | programming=None |
| D（工程候選） | Universal v4，完整部署 Image ID 尚未核對 | 9a7f0e9821a7489e8042f0d3854db1cb37df2189 | [47629103855](https://github.com/physicslu/plasma/actions/runs/47629103855) | XC7Z020 / 4 | Host Build / Root receipt deployment_authorized=false |
| E（工程候選） | Z7-LITE Universal，未核對正式部署 Image ID | b7b35543600dd4359f140942326fe067c7a09860 | [46901005795](https://github.com/physicslu/plasma/actions/runs/46901005795) | XC7Z010 / 4 | NOT TESTED；沒有正式資格 |

### Exact BIN/Manifest SHA-256

| Image | BIN SHA-256 | Manifest SHA-256 |
|---|---|---|
| A | `c48624ec4eaa45efb8ea508d9a93d6481bbe7bddbf0e1a5d9d790d3e33ba60e0` | `060abac302d77ae4b3355a7c17dce559c7672e5eb3762f0cfa67b70472e5b818` |
| B | `0d99ecafcb570c39217aa39723ccfcf593ae2021158599085a01436665374bc7` | `4e33fee583611f70c60d30f971cc8499c165486b4621119a6b219da6fd3f1d78` |
| C | `50b21b81bda102bd29ddb6af9da05e0b482fa88acbd51ce6047f46ecc160aef6` | `daccf44af9862f25f9b75d6ca7e175d295455db3c3d488246eda9367baafd140` |

依據：[FPGA_LIBRARY](https://github.com/physicslu/plasma/blob/7f5b10c3077c681495623720a53a7118bcd5ac99/scripts/ppu_asset_set.py)、[B exact artifact contract](https://github.com/physicslu/plasma/blob/7f5b10c3077c681495623720a53a7118bcd5ac99/pl/hil/swd_independent_image_contract.py)。A library grant 僅 E/P/V；readback 的既有 HIL 不等同新增 factory programming grant。C 已有 load/identity/Common/Pin Router ABI 2.0/Site 2 DPIDR 證據，但沒有 E/P/V grant。

## 4. Protocol Profile × FPGA Build Matrix

PR #1569，2026-12-01，source `c2c3c179d6cb`。14/14 routed builds 完成，四 Sites，setup/hold 符合該次要求。以下是歷史 Host Build，不是新版、實體 4-Site 或 7010 的驗收。

| Profile | Mask | SWD | UART | SPI | IIC | 7020 WNS/WHS ns；run | 7010 WNS/WHS ns；run | 實機 4-Site |
|---|---:|---|---|---|---|---|---|---|
| Universal | 15 | ✓ | ✓ | ✓ | ✓ | +0.485/+0.015；46585973188 | +0.172/+0.007；46587696815 | NOT TESTED（完整 E/P/V） |
| SWD Only | 1 | ✓ | — | — | — | +0.581/+0.018；46589318567 | +0.423/+0.025；46598295536 | NOT TESTED |
| UART Only | 2 | — | ✓ | — | — | +1.655/+0.042；46590838931 | +1.017/+0.022；46599644519 | NOT TESTED |
| SPI Only | 4 | — | — | ✓ | — | +1.806/+0.037；46592317603 | +1.327/+0.014；46600918629 | NOT TESTED |
| IIC Only | 8 | — | — | — | ✓ | +2.035/+0.033；46593716931 | +2.256/+0.020；46602293374 | NOT TESTED |
| SWD+UART | 3 | ✓ | ✓ | — | — | +0.263/+0.023；46594996127 | +0.008/+0.027；46603902576 | NOT TESTED |
| SWD+IIC | 9 | ✓ | — | — | ✓ | +0.518/+0.006；46596699583 | +0.244/+0.020；46605483575 | NOT TESTED |

Run URL = `https://github.com/physicslu/plasma/actions/runs/<run>`。其他 mask 的可組合性不等於實際 Build 成功。Generator 目前規格為 1/2/4 Sites，8 Sites 是產品目標，尚非這個 generator 已接受的產品配置。

## 5. Platform / Resource / Timing Matrix

| 階段 | FPGA | LUT 使用/總量 | WNS/WHS ns | FF | BRAM | BUFG | IOB | Run / 狀態 |
|---|---|---:|---|---|---|---|---|---|
| 12/01 Universal | Z010 | 87.3%（原文件百分比） | +0.172/+0.007 | 未取得 | 未取得 | 未取得 | 未取得 | 46587696815 HOST-PASS |
| 12/02 IP-2E | Z020 | 15,541/53,200 (29.2%) | +0.502/+0.020 | 未取得 | 未取得 | 未取得 | 48/125 | 46898668743 HOST-PASS |
| 12/02 IP-2E | Z010 | 15,519/17,600 (88.2%) | +0.399/+0.007 | 未取得 | 未取得 | 未取得 | 48/100 | 46901005795 HOST-PASS |
| 12/05 SPI programmable | Z020 | 16,666/53,200 (31.3%) | +0.034/+0.050 | 未取得 | 未取得 | 未取得 | 未取得 | 47463996202 HOST-PASS |
| 12/05 SPI programmable | Z010 | 16,593/17,600 (94.3%) | +0.334/+0.009 | 未取得 | 未取得 | 未取得 | 未取得 | 47466255941 HOST-PASS |
| 12/06 historical | Z010 | 16,740/17,600 (95.11%) | +0.096/+0.013 | 未取得 | 未取得 | 未取得 | 未取得 | 47619897602 HOST-PASS / DEFERRED |
| 12/06 intermediate | Z020 | 16,780/53,200 (31.5%) | +0.354/−0.001 | 未取得 | 未取得 | 未取得 | 未取得 | 47620846810 HOLD FAIL |
| 12/06 later source | Z020 | 16,780/53,200 (31.5%) | +0.682/+0.014 | 16,320/106,400 | 4 | 7 | 未取得 | 47629103855 HOST-PASS |

DSP、完整 FF/BRAM/IOB、TNS/THS 等未在已取得的摘要找到的值保留「未取得」，不可填零；後續擷取對應 artifact timing/utilization reports。所有行均為 exact source 的歷史值，不是 12/27 main 重建結果。7010 95.11% LUT 剩 860，Owner 12/06 移除 Universal acceptance，後續 protocol-specific full images 待規劃。7020 hold 修正後仍有 UART XIN CDC-11 4 endpoints、48 input/48 output external delays 未定義、RTSTAT-10 warning；未取得實體電氣資格。

| Platform | 板型 / part | Board profile | 狀態 |
|---|---|---|---|
| 7010 | Microphase Z7-LITE R11 / xc7z010clg400-1 | pl/7010/constraints/board_profile.tcl | PS7 DDR/MIO preset 未驗證；不是可直接開機的 release |
| 7020 | PYNQ-Z2 / xc7z020clg400-1 | pl/7020/constraints/board_profile.tcl | A/B 實機；Universal HIL partial |

共用 RTL、generator、IP 配置；僅 board target、pin mapping、clock 等平台資料分開。產品不維護兩份 RTL。

## 6. PS Driver / Protocol Adapter Matrix

| Protocol | 既有實作 / 路徑 | Host evidence / 限制 | 實機生產狀態 |
|---|---|---|---|
| SWD | OpenOCD native plasma_swd；software/native/swd | ABI-v5；Site-local engine | A/B 已實機驗收指定 IC/版本；C 未 E/P/V |
| IIC | [axi_iic.py](https://github.com/physicslu/plasma/blob/7f5b10c3077c681495623720a53a7118bcd5ac99/software/python/plasma_interfaces/axi_iic.py)、[eeprom_24c.py](https://github.com/physicslu/plasma/blob/7f5b10c3077c681495623720a53a7118bcd5ac99/software/python/plasma_interfaces/eeprom_24c.py)、[ppu_site_adapter_iic.py](https://github.com/physicslu/plasma/blob/7f5b10c3077c681495623720a53a7118bcd5ac99/ps/runtime/ppu_site_adapter_iic.py) | EEPROM Provider/Adapter 已有；100/400/1000 kHz 候選契約 | 未找到真實 EEPROM program/read/verify qualification |
| SPI | [ppu_site_adapter_spi.py](https://github.com/physicslu/plasma/blob/7f5b10c3077c681495623720a53a7118bcd5ac99/ps/runtime/ppu_site_adapter_spi.py) | 標準 Mode 0、3-byte address READ 03h，read/verify only；需 programmable resource | 未找到真實 NOR read/verify；無 erase/program capability |
| UART | [axi_uart.py](https://github.com/physicslu/plasma/blob/7f5b10c3077c681495623720a53a7118bcd5ac99/software/python/plasma_interfaces/axi_uart.py) | Transport/configuration 已有；IP-4C.1 未註冊 programming provider | 未找到實體 bootloader programming 或 baud qualification |
| Pin Router | software/native/pin_router/plasma_pin_router.{h,c}；plasma_interfaces/pin_router.py | ABI 2.0，same-Site resource ownership | C 部分實機資格；尚非全 protocol routing qualification |
| JTAG / ICSP | 後續協定候選 | 未核對正式已實作 engine/adapter | NOT TESTED |

Root 現有 programming admission 限 Sites 1/2，Sites 3/4 有 PL 與 register-diagnostic 資源不等於可燒錄。不得直接開放或繞過 Root／Site Worker admission 以完成 4-Site 測試。另 IIC/SPI 封鎖沒有各自 SAFE_OFF 自動驗證能力；詳見 site-safety-evidence-v1，不能用 SWD 的結果推廣。

## 7. Verification Evidence Matrix（按實機與主機分列）

| 證據 | 對應 source / run | 結果 | 實機驗收？ |
|---|---|---|---|
| A SWD Sites 1/2 E/P/V | Unified OpenOCD U2 2026-11-30 | 10/10 並行；Site 2 readback 另測 | **是**，原配置 |
| B SWD Sites 1/2 | WP07 2026-11-15；Site 1 HIL | 雙 Site／單 Site SWD 路徑 | **是**，原配置 |
| #1929 520 Batch | 2026-12-26，A/B，實體 Z2 | 520 Batch / 920 Job PASS（以原報告為準） | **是**，兩 Site |
| #1601 IP-2B | c2c3c179d6cb / 46585973188 | Universal load、Identity；LT02 10/10；Register isolation | **部分**；未燒錄 |
| #1611/#1615 C | b7b35543600d / 46898668743 | Library verified：load/identity/Common/Pin Router ABI2/Site2 DPIDR | **部分**；EPV NOT_RUN |
| #1569 Native Universal | ab6a737633b7 / 46607236548 | 18,418 checks 0 errors | **否**，XSim |
| #1569 SWD+IIC | ab6a737633b7 / 46609688170 | 16,161 checks 0 errors | **否**，XSim |
| #1611 Native Universal | b7b35543600d / 46894446294 | 16,632 checks 0 errors | **否**，XSim |
| #1611 SWD+IIC | 46896979191 | 14,992 checks 0 errors | **否**，XSim |
| Programmable SPI IP-4A.1 | 99adf4c43ad61dc011faad2a813b20fbbbfa3c27 / 47466235204 | 12,753 checks 0 errors | **否**，XSim |
| 64-Site Mock | #1956 512 Batch / 32,768 Jobs | 軟體整合 PASS（Issue #1956 報告；非 PL HIL） | **否**，不驗證 FPGA/DUT 電氣 |

## 8. 待驗收與產品路線

### A. 優先實機缺口（7020、4 Sites）

1. 先完成 A/B 同版本實機故障與安全復原驗收，不把 C 混入基準。
2. 唯讀核對 C exact Bundle/manifest、Root Site 1/2 限制、PS adapter、真實 board 與 Pin Mapping；需要改動時先 Gate 1。
3. 確認 C 的安全及 E/P/V qualification，逐 Site 實測；Site 3/4 相關 admission、安全契約與電氣條件未完成前不得操作。
4. 4-Site SWD 併發；Scaling Test 1/2/4 Sites，固定 IC、BIN、clock，量測 UPH、各 Site latency、CPU/RAM/SD I/O、SAFE_OFF、跨 Site fault isolation。
5. IIC EEPROM、SPI NOR、UART 依各自 exact IC、操作能力與 Profile 分開驗收。SPI erase/program 與 UART bootloader 缺少已驗收 Provider，先補軟體缺口而非宣告已完成。
6. 通過後才評估 4-Site × 100 Batch 長測、更新 FPGA_LIBRARY qualification（需原產品 Gate）。

### B. 7010 Cost-down

- Owner 已暫緩 Universal 7010；歷史 Build 95.11% 不等於量產可用。
- 先驗證 Z7-LITE 真實 revision、PS DDR/MIO、開機、pin constraints、電氣與 Clock。
- 如重新啟動 7010，優先評估 SWD Only、SPI Only、IIC Only 等 Profile；每一新 Image 必須 exact build、timing、DUT qualification。
- 既有 Job-driven FPGA Image Loading 支援切換架構，但實作新平台前須核對 quiesce / SAFE_OFF / identity 契約。
- 8-Site 是目標；7010/7020 是否容納八份 IP，須實際 Build、IO/Timing 與 HIL，禁止依四 Site 數值線性推定。

### C. Future IP（只列需求，不宣稱已實作）

| 模組 | 目的 | 現況 |
|---|---|---|
| Per-Site Power Control / NPOR | 多電源軌、上電順序、斷電、復位及故障 | [#1628](https://github.com/physicslu/plasma/issues/1628) TODO |
| Voltage Control / DAC | DUT VDD1/VDD2、VIO/VPP 需求 | 待電路/規格/FPGA 設計與驗收 |
| ADC / Current sensing | 實際電壓、電流、故障保護 | 待獨立盤點與設計 |
| DIB / adapter management | Adapter ID、隔離及硬體 interlock | 架構已有；實體驗收待補 |
| 8-Site expansion | 每台 8 個物理通道 | 規劃目標，尚未驗收 |

## 9. 維護規則與來源索引

每次 IP/FPGA Image 變更記錄：Date、Board/Part、Exact source SHA、Image ID、Mode/Mask/Sites、Build run、HWH/BIN/Manifest SHA-256、LUT/FF/BRAM/DSP/IOB、WNS/WHS/TNS/THS、CDC/DRC、Driver/Provider、ICPN、DUT/操作/Site、Evidence Lock、PASS/FAIL/NOT TESTED。歷史證據不覆寫；影響稽核與證據沿用分列。不可用 Smoke 或 Mock 取代實機資格。

主要來源（固定到盤點 SHA）：

- [FPGA IP Verification Plan](https://github.com/physicslu/plasma/blob/7f5b10c3077c681495623720a53a7118bcd5ac99/docs/architecture/fpga-ip-verification-plan-v1.md)：14 Build、Native XSim、#1601 HIL。
- [FPGA IP Integration Spec](https://github.com/physicslu/plasma/blob/7f5b10c3077c681495623720a53a7118bcd5ac99/docs/architecture/fpga-ip-integration-spec-v1.md)：IP、MMIO、clock、Root 限制。
- [Multi-protocol-native project](https://github.com/physicslu/plasma/tree/7f5b10c3077c681495623720a53a7118bcd5ac99/pl/projects/multi-protocol-native)：共享 generator、board profile。
- [SPI programmable clock / Owner scope](https://github.com/physicslu/plasma/blob/7f5b10c3077c681495623720a53a7118bcd5ac99/pl/projects/multi-protocol-native/spi-programmable-clock.md)：12/05–12/06 資源、timing 與 7010 延後。
- [FPGA_LIBRARY](https://github.com/physicslu/plasma/blob/7f5b10c3077c681495623720a53a7118bcd5ac99/scripts/ppu_asset_set.py)：A/C exact identities 與 qualification。
- [ADR-0004 Image Lifecycle](https://github.com/physicslu/plasma/blob/7f5b10c3077c681495623720a53a7118bcd5ac99/docs/adr/0004-fpga-image-lifecycle-and-job-driven-loading.md)。
- [Unified OpenOCD U2 HIL](https://github.com/physicslu/plasma/blob/7f5b10c3077c681495623720a53a7118bcd5ac99/docs/evidence/unified-openocd-u2-2026-11-30/README.md)。
- [WP07 two-Site HIL](https://github.com/physicslu/plasma/blob/7f5b10c3077c681495623720a53a7118bcd5ac99/docs/evidence/wp07-two-site-concurrent-hil-2026-11-15/README.md)。
- [Site 1 HIL](https://github.com/physicslu/plasma/blob/7f5b10c3077c681495623720a53a7118bcd5ac99/docs/evidence/site1-hil-la2016-2026-11-14/QUALIFICATION.md)。
- [#1929 520 Batch](https://github.com/physicslu/plasma/blob/7f5b10c3077c681495623720a53a7118bcd5ac99/docs/evidence/hw-validation-520-batch-2026-12-26/README.md)。
- [Site Safety Evidence](https://github.com/physicslu/plasma/blob/7f5b10c3077c681495623720a53a7118bcd5ac99/docs/architecture/site-safety-evidence-v1.md)。

本文只整理所取得的 repository 及 Session 證據；未下載全部 Vivado artifacts，未核對 12/27 現場機器的實際檔案，未驗證的欄位不填推測值。
