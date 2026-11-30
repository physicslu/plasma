# FPGA IP Integration Specification v1

Status: Phase 0 planning only. Preserve [AGENTS.md](../../AGENTS.md), [PL rules](../../pl/AGENTS.md), [ADR-0006](../adr/0006-independent-swd-engine-and-future-gpio-bus.md), [ADR-0007](../adr/0007-ppu-reload-fence-per-site-locking.md) and [OPP address governance](opp-fpga-register-map-v1.md).

## Architecture

Controller -> PPU Gateway / Runtime -> Site Worker / Provider -> authorized Linux driver or native adapter -> AXI fabric -> independent Site IP -> per-pin mux / OE -> DIB -> DUT. Live protocol operations remain local to the PPU; no SWPC per-bit forwarding. OPF remains Host independent. Existing SWD-v5 native OpenOCD path, addresses 0x43C01000/0x43C02000 and board constraints are unchanged.

- Target four independent instances each of AXI UART 16550, AXI Quad SPI and AXI IIC. Preserve existing SWD implementation. Future eight Sites, not implemented now. A same-Site simultaneous SWD/UART/I2C claim requires co-resident engines, disjoint routes, actual driver instances and shared-safety coordination. Do not time-multiplex one engine and claim simultaneous operation. Adapter management I2C may need an additional controller; topology TBD.
- Do not require all 12 new engines in one image if board resources cannot support them; image partitioning must still satisfy required concurrency combinations. No changing image during an active Batch/reservation.
- Reuse AXI Interconnect, synchronized resets, board clocks and IRQ aggregation only where verified. Each Site must have independent transport state, FIFO, timeout and error confinement. Exact AXI clock, UART ref clock, SPI ref clock/ratio, I2C timing, IRQ routing, clock-domain crossing and reset sequencing TBD. No implicit reuse of a Site register window.
- Preserve global 16 MiB logical planning budget and preferred 64 KiB family allocation from OPP map; no new actual physical address or register offset frozen here. Verify PS Address Editor, HWH and device tree, including native IP aperture sizes. Common identity/capability and absent-IP behavior remain independent of vendor registers.
- Per-pin mux and GPIO/OE logic may be PLASMA-owned; no custom UART/SPI/I2C protocol controller in this phase. External level shifters and pull-ups must support I2C stretch and SWD turnaround. Configuration/reset defaults must not depend on Linux initialization for safety.

## Linux and build

Candidate drivers: UART 8250/OF integration, Xilinx SPI controller driver (spi-xilinx), AXI IIC driver (i2c-xiic). Check exact target kernel configuration, compatible strings, IRQs, reg/clock resources, tty/spidev/i2c-dev access, supported settings and actual device naming. Bind resources to stable one-based Site IDs using verified metadata, not enumeration order. Do not use raw MMIO in parallel with kernel ownership; preserve native SWD lease. Do not assume a generic spidev runtime speed request changes fixed hardware SCK. Host-only PoC can use mocks without claiming installed support.

New image family/board target follows [isolated FPGA build](../adr/0004-project-isolated-fpga-build-path2-operator-cli.md), source-pinned Vivado Tcl, exact part, IP VLNV/config and tool version, BIT/HWH/BIN pair and manifest evidence. No retired F1-B build path. PYNQ-Z2 reference and XC7Z010/Z7-LITE candidate must be distinguished; board pin availability and bank constraints TBD. Build only when separately in approved scope. Synthesis, implementation, utilization, timing and DRC are part of Integration, not a separate benchmark phase.

## Image lifecycle

Use existing Image/Manifest and verified single Active Asset Set, Root Guard, Golden recovery, PPU reload fence and Site leases. Reservation captures image identity/session/boot/hash, subsequent jobs compare it; no active-Batch image change. Missing/mismatched image or ownership refuses admission and follows existing recovery behavior. Keep Loaded semantics unchanged. Capability metadata alone never proves a physical engine.

No changes to RTL, Runtime, device tree, manifest schema, SWD addresses or live hardware in Phase 0.

## Phase 1 — owner-approved execution scope (2026-11-29)

Status: Gate 1 approved; implementation and build NOT_RUN at initial PR creation. Baseline PR #1567 / main `b0ce3ff4934a6bc7323cfe7a95004baa9a748869`. Path 3 Codex implements and validates source; formal Vivado host build uses ADR-0004 Path 2 `operator-cli` with exact candidate SHA and reviewed project-owned Python build entrypoint. No deployment, Z2/FPGA/DUT operation or Gate 2 merge authorized.

WBS 1.1–1.8: (1) current source/board/IP inventory, (2) AXI allocation and clocks/reset/IRQ, (3) single-Site AMD native UART16550/Quad SPI/IIC then four independent instances each, (4) per-pin GPIO/mux/atomic commit/IOBUF/OE and safe ownership, (5) four-Site integration retaining SWD-v5 Site 1/2 ABI and addresses and extending Site 3/4, (6) cocotb/RTL and host regression including concurrency, (7) reproducible XC7Z020 and XC7Z010 board projects and formal synthesis/implementation/timing/DRC/utilization, (8) paired BIT/HWH/BIN/manifest/hash evidence, exact-HEAD CI and Draft PR review.

Confirm actual PYNQ-Z2 and Zest Z7-LITE board revisions/pin inventory before XDC; no substitution of unrelated similarly named boards. Candidate addresses, clocks, routing encoding and IRQ topology remain provisional until verified. Preserve Common candidate 0x43C03000; do not alias new SWD Sites to it. If board pin exposure or resources are insufficient, report the actual constraint, separately distinguish internal integration from physically routed builds, and do not fabricate constraints or claim four-Site physical support. Do not treat simulated or host builds as electrical qualification. Linux driver/OPF integration and physical HIL remain later phases. Record exact build commands, observed results, scope-specific blockers and remaining work in this PR.

### Single-Site routing reference (ChatGPT Direct)

`pl/rtl/site/site_pin_mux.sv` is an isolated synchronous routing core, not an AXI slave or board top. Twelve 4-bit selectors: 0 disabled, 1 GPIO, 2–13 unique endpoints (SWCLK, SWDIO, TX, RX, RTS, CTS, SCK, MOSI, MISO, CS, SCL, SDA), 14–15 invalid. These are internal encodings, not a frozen PS ABI. Commit snapshots the full route, disables all output during BREAK/APPLY, and refuses duplicates, invalid selectors or active Site changes. Fault/permit loss disables output and clears configuration on the next clock; permit/fault must satisfy synchronous control contract, and external independent OE safety remains required. GPIO direction/data/open-drain inputs are not yet AXI registers; GPIO inputs use a two-stage sampler. Protocol input timing/CDC belongs to each actual engine integration. No actual AMD IP, SWD-v5 modification, board XDC, IRQ or physical build in this increment. Host lint and Cocotb workflow added; record observed results separately.

### AXI routing candidate ABI (host-only)

`site_pin_axi` exposes a 64 KiB candidate window, no physical base assigned. Aligned 32-bit full-strobe writes only; other writes or undefined offsets return SLVERR. Reads are 32-bit. Offsets: 0000 magic 504D5558, 0004 version 00010000, 0010 direction, 0014 output, 0018 sampled input, 001C open-drain, 002C actual pad OE, 0030 IRQ mask, 0034 rising, 0038 falling, 003C IRQ status W1C (new edge wins), 0048 commit (write 1), 004C status bits 0 busy, 1 done, 2 error; 0100/0104 packed 48-bit shadow, 0140/0144 packed active route. GPIO controls and route writes are rejected during Site busy or commit in flight. Commit BRESP acknowledges request, not routing success; poll status until busy clears and check done/error. Fault/permit loss clears GPIO drive settings and active route, requiring fresh commit; completion status is historical, not live safety proof. IRQ observes sampled pad edges including protocol pins; masking policy belongs to caller. No Linux driver, ARM MMIO, board-level safe-off or native IP qualification is claimed. The raw AXI BFM is a bus test, not shared production PS driver sequencing; that layer remains pending.
