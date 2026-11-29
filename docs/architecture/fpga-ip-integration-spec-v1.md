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
