# FPGA IP Verification Plan v1

Status: Phase 0 planning; all new implementation, build, driver and hardware tests below NOT_RUN. Existing SWD HIL is retained only for its exact prior configuration. Follow [FPGA verification guide](../development/fpga-verification-guide.md), root [AGENTS](../../AGENTS.md) and [integration spec](fpga-ip-integration-spec-v1.md).

| Phase | Deliverable and acceptance | Current status |
| --- | --- | --- |
| 0 | Owner baseline, six documentation topics, consistency/link checks, applicable hosted CI, docs-only diff | Document review / PR evidence separately reported |
| 1 | Four-Site AMD IP integration; simulation, synthesis, implementation, utilization and timing | Build matrix 14/14 and native IP simulation V1-V3 observed (see Phase 1 evidence below); HIL NOT_RUN |
| 2 | Linux driver/device-tree integration, stable Site mapping, actual settings and independent access | NOT_RUN |
| 3 | OPF transport capability and existing Plan/Worker integration, positive/negative mock tests | NOT_RUN |
| 4 | Authorized physical loopback and DUT programming, concurrency, electrical and fault evidence | NOT_RUN |

No standalone resource benchmark phase. Eight-Site scalability is future design intent, not a Phase 1 implementation or acceptance claim.

## Focused checks by layer

| Area | Required evidence |
| --- | --- |
| Source/config | Exact source SHA, board/part, Vivado version, native IP versions/parameters, license and reproducible build entrypoint |
| PL behavior | Per-pin mux legal/illegal assignments, one output owner, break-before-make, Hi-Z/reset/OE, I2C open-drain and stretch, independent Site isolation; simulation with actual IP models where available |
| UART | Frame settings, measured baud/tolerance, 1 Mbps candidate RX stress on four Sites, FIFO overrun/error propagation, timeout and cancellation |
| SPI | Measured fixed SCK, modes, data/CS timing, FIFO and transaction boundaries, nIRQ if used, reject incompatible profile |
| I2C | Address/ACK/NACK, repeated START, actual clock and tLOW/tHIGH, SCL stretch, stuck bus and bounded recovery, independent management vs DUT bus if claimed |
| Build | Actual LUT/FF/BRAM/DSP, package/bank and external pin budgets, WNS/TNS/WHS/THS, clock/CDC, DRC and unconstrained-path report; evidence on selected board(s), no extrapolation as signoff |
| Linux | Exact kernel/config/DT, driver bind, permissions, stable Site mapping, supported settings; fixed SPI speed readback vs measured SCK; no raw-MMIO/kernel owner conflict |
| OPF | Existing Profile/Capability/Plan and Job Binding positive/negative checks, no alternate path, image identity mismatch and active-Batch switch rejection, deadlines and UNKNOWN semantics |
| Electrical | Actual cable/connector part and length, current/voltage drop at low voltage and max load, return path, translator/pull-up compatibility, power sequencing/discharge, no back-power, fault and reset safe state |
| Hardware | Adapter ID with DUT off, single-Site and four-Site concurrent loopback, SWD+UART/I2C overlap, fault isolation, exact DUT E/P/V/readback evidence as applicable, throughput and verified safe release |

Use existing tests/CI, focused delta checks and appropriate vendor simulation. Preserve native SWD-v5 prior tests and contract; no claim of SWD electrical regression without applicable evidence. A successful docs CI, source lint, synthesis or loopback alone does not establish physical IC qualification. Record PASS/FAIL/NOT_RUN separately for each stage, exact image/source and hardware configuration, actual run/job IDs, receipts and blockers. Phase 0 authorizes no RTL/Runtime modifications, deployment, FPGA load or DUT work.

### Clock design rule acceptance

For every supported image, record actual generated-clock frequencies and phase relationships, setup/hold and inter-clock path reports, CDC review and reset-domain behavior. Check each direct Pin Router crossing, not just AXI conversion. A non-integer or independent clock needs its documented exception and reviewed crossing evidence per [clock design rule](fpga-ip-integration-spec-v1.md#clock-design-rule-phase-1). Verify actual protocol speed separately from internal clock; unsupported user speed/profile settings must be rejected. For future configurable clock inputs, add negative tests for arbitrary/unapproved frequencies. Current generator fixes its clock plan; runtime clock configuration and runtime speed admission changes are out of Phase 1 scope. Host CI alone does not qualify timing or physical protocol operation.

## Phase 1 evidence (PR #1569, 2026-12-01)

All results below are host-only (Vivado host build and xsim). FPGA load, Linux driver, LA/oscilloscope and DUT HIL are NOT_RUN.

- **Build matrix 14/14** at `c2c3c179d6cb`, four Sites, Path 2 operator-cli (Issue 981 work orders), all Vivado exit 0, setup/hold met, DRC/methodology Critical/Error 0. Every artifact independently re-hashed against its receipt and hash index; HWH windows (23/15/11), fixed 20-slot INTC wiring (absent slots on `zero/dout`), Common capability/SITE_PRESENT verified.

| Profile | Z020 run / WNS / WHS (ns) | Z010 run / WNS / WHS (ns) |
| --- | --- | --- |
| Universal (15) | 46585973188 / +0.485 / +0.015 | 46587696815 / +0.172 / +0.007 |
| SWD Only (1) | 46589318567 / +0.581 / +0.018 | 46598295536 / +0.423 / +0.025 |
| UART Only (2) | 46590838931 / +1.655 / +0.042 | 46599644519 / +1.017 / +0.022 |
| SPI Only (4) | 46592317603 / +1.806 / +0.037 | 46600918629 / +1.327 / +0.014 |
| IIC Only (8) | 46593716931 / +2.035 / +0.033 | 46602293374 / +2.256 / +0.020 |
| SWD+UART (3) | 46594996127 / +0.263 / +0.023 | 46603902576 / +0.008 / +0.027 |
| SWD+IIC (9) | 46596699583 / +0.518 / +0.006 | 46605483575 / +0.244 / +0.020 |

- **Native IP simulation V1-V3** at `ab6a737633b7` via Path 2 `--simulate all` (production BD, actual AMD UART16550 / Quad SPI / IIC / Interconnect / INTC / clocking / reset models, Zynq-7000 VIP on M_AXI_GP0, independent UART, SPI NOR and I2C EEPROM + clock-stretch peers): four-Site Universal run 46607236548, 18418 checks, 0 errors; four-Site SWD+IIC run 46609688170, 16161 checks, 0 errors. Covers Common/LT02/GPIO/SWD-v5 identity, UART 8N1/8E1/parity/framing/loopback, SPI modes 0-3 and NOR erase/program/read/WREN rejection, IIC write/repeated-START read/NACK recovery/clock stretch, four-Site concurrent traffic and isolation, all 20 fixed IRQ slots with mask/ACK/level re-latch and simultaneous attribution, lease/SWD ownership, atomic commit, disabled selectors, absent-window read/write DECERR, fault/permit injection and PL reset.
- **CDC disposition:** SPI 100↔50 MHz crossings safely timed or inside the AMD IP's xpm_cdc; INTC marks only SPI slots asynchronous (2-FF). UART: 4 CDC-11 endpoints per Universal image are the AMD UART16550 sampling the 48 MHz XIN clock net as data with its own false path (`GENERATING_EXTERNAL_XIN.XIN`, run 46611201930 `cdc_details.rpt`); vendor design, no project waiver.
- **Open (not waived):** missing external I/O delays (56 in / 48 out, DIB timing unknown); 12 PLIO-6 + 12 REQP-1617 SPI IOB warnings behind the Pin Router; 4 LUTAR-1 pad-guard async clears; Z010 SWD+UART +0.008 ns and Z010 Universal 87.3% LUT margins; Z7-LITE PS DDR/MIO preset unverified; SPI reset settle requirement and DIB SPI CS pull-up; measured SCK/baud/SCL NOT_RUN.

## IP-2E External Safety Pin Decoupling (2026-12-02, PR #1611)

Host-only, source `b7b35543600d`, Path 2 operator-cli (Issue 981). Change: no `siteN_permit`/`siteN_fault` ports or XDC pulls; `site_pad_guard` permit_i/fault_i tied to BD constants `one`/`zero`; IMAGE_ID namespace `plasma-multi-v3`. Delta verification: PR #1609 evidence reused for the other 12 profiles (unchanged RTL/clocking; only the per-Site tie-off and port list differ). FPGA load, DUT and electrical evidence NOT_RUN.

| Image | Run | WNS / WHS (ns) | IOB | LUT | Notes |
| --- | --- | --- | --- | --- | --- |
| Z020 four-Site Universal | 46898668743 | +0.502 / +0.020 | 48/125 | 15541 (29.2%) | DRC/methodology Critical/Error 0 |
| Z010 four-Site Universal | 46901005795 | +0.399 / +0.007 | 48/100 | 15519 (88.2%) | DRC/methodology Critical/Error 0; one ULMTCS-2 warning |

- Observed in both: Vivado exit 0; BIT/HWH/BIN re-hashed equal to the manifest; HWH external ports only `site1..4_pads`; every `pad_siteN` permit_i on `one/dout` and fault_i on `zero/dout`; io.rpt 48 pads; IMAGE_IDs `6e22c017…` (Z020) / `297ae23d…` (Z010). The four LUTAR-1 pad-guard async-clear warnings are gone (safe_raw reduces to rst_n); PLIO-6/REQP-1617 (12 each) unchanged.
- Native IP simulation V1–V3, four-Site Universal: run 46894446294, 16632 checks, 0 errors, Common identity match. Also four-Site SWD+IIC (run 46896979191, 14992 checks, 0 errors; dispatched before scope was narrowed). Safety-loss injection now forces the guard's internal `safe_raw`: forcing the constant-driven `fault_i` port forced the shared `zero/dout` net (incl. `reset_100m/mb_debug_sys_rst`) and hung AXI (run 46892053972 at `a670d3f1e`, a TB defect). Separate fault vs permit-loss injection remains in the independent RTL tests (`test_site_pad_guard`, pin router/AXI cocotb).
- Development profile senses no external power fault: STATUS.SAFE is not electrical-safety evidence and SAFETY_GEN does not count external events. Real safety signals belong to future Power/Analog IP and independent DIB protection.

## IP-2B physical Register HIL (2026-12-02, PR #1601)

Z2 PYNQ-Z2. The Universal artifact is from build source `c2c3c179d6cb` (run 46585973188), Bundle v3 `584c7ca8…`. Runtime kit `2938137ccbc8` comes from run 46787329353. Evidence is in `plasma-evidence/ip2-opf-fpga-hil-20261202/`.

- **Load (B01):** protected Root `bundle-load` via Manager B1/B2/B3 succeeded, `IDENTITY_PASS` with per-window identity (Common, SWD-v5 1–4, Pin Router 1–4). Common: IMAGE_ID `81107e08…`, BUILD_ID = source[:32], CAPABILITIES 0x0F, SITE_PRESENT 0x0F, SITE_READY 0 (not faked).
- **B02:** Common SCRATCH self-test; LT02 10/10 lengths match with CRC.
- **B03:** SWD-v5 Sites 1–4 ID `0x0005000N`, STATUS/LEVELS/MODE/CONTROL 0 (OFF). No NORMAL mode, no DUT transaction.
- **B04:** UART LCR 0x03 / IER 0, SPI SPICR 0x180 / DGIER 0, IIC CR 0 / GIE 0, INTC IER/MER 0. UART SCR and IIC RX_FIFO_PIRQ write/readback/restore. No transfer, no lease.
- **B05:** read through the production Pin Router C core (Z2 gcc 11.2 ARMv7 build, C unit PASS on armv7l): MAGIC/VERSION 0x00010000, CAP 0x0F, ACTIVE 0, PAD_OE 0, NATIVE_LOCK 0, STATUS 0, GPIO DIR/OUT/OD 0. Full 48-bit SHADOW `0xDCBA98765432` staged and read back while ACTIVE and PAD_OE stayed 0; cleanup used 2 writes. LinuxMMIO write allowlists confine all 16 written addresses to SCR/PIRQ/SHADOW.
- **B06:** a distinct value per Site in SHADOW, UART SCR and IIC PIRQ; each Site read back only its own value; all restored. This is register isolation evidence only, not a 4-Site programming claim.
- **NOT_RUN:**
  - Physical negative COMMIT/GPIO/NATIVE_LOCK writes: under ABI 1.0, PERMIT low → SLVERR → imprecise abort on ARM. ABI 2.0 (IP-2D) answers OKAY + RESULT SAFETY, evidenced on host by `test_site_pin_router_c_rtl.py` / `test_site_pin_axi_rtl.py`. ARM Linux evidence is IP-2C-P.
  - PAD_OE=0 is digital evidence only; electrical Hi-Z is NOT_VERIFIED.
  - Protocol traffic, external GPIO output, PERMIT/FAULT wiring, Site 3/4 programming, Flash write/erase.
- **Rollback (B07):**
  - FPGA Bundle `071985a3` (cd216fca3509) with `IDENTITY_PASS`.
  - Active Set `bfc22721`.
  - Runtime `3fb0d5a89e9b`.
  - Root code `f8369ba8`.
- **B08:** Blue Pill Site 2 DPIDR `0x1BA01477` through the original OpenOCD `plasma_swd` method, `SAFE_OFF_MODE_OFF_VERIFIED`, admission revoked. Z2 ends in the known-good SWD environment.
- **Findings:**
  - Local `plasmactl deploy z2-ps` failed with `CONTROL_PLANE_INSTALL_UNVERIFIED:ppu-bootstrap-deployment.py` and rolled back cleanly. The Manager HTTP deploy of the same kit succeeded. Root cause (#1603): ext4 block-bitmap corruption on the Z2 SD card (`Delayed block allocation failed ... Data will be lost` during the copy), not the deploy path; a same-release local redeploy later passed. The coordinator now reports each mismatched file's observed state (missing / symlink / digest with expected, actual and size).
  - A diagnostic importing protected Root modules wrote `__pycache__` into the tree, so Root rollback was refused with `PRIVILEGED_CODE_EXTRA_FILE_DENIED`. The tool now sets `sys.dont_write_bytecode`.
