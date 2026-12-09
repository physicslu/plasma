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

`site_pin_axi` exposes a 64 KiB candidate window, no physical base assigned. Aligned 32-bit full-strobe writes only. Since IP-2D (Pin Router ABI 2.0, [contract](pin-router-abi-v2.md)), SLVERR means an access error only (undecoded/read-only offset, WSTRB, reserved bits, bad value); a well-formed write refused for dynamic safety/ownership state answers OKAY and records the refusal in RESULT 0x054. Reads are 32-bit. Offsets: 0000 magic 504D5558, 0004 version 00020000, 0010 direction, 0014 output, 0018 sampled input, 001C open-drain, 002C actual pad OE, 0030 IRQ mask, 0034 rising, 0038 falling, 003C IRQ status W1C (new edge wins), 0048 commit (write 1), 004C status bits 0 busy, 1 done, 2 error, 3 safe, 4 site busy, 5 route valid, 15:8 commit tag, 23:16 safety generation; 0054 write result receipt; 0100/0104 packed 48-bit shadow, 0140/0144 packed active route. GPIO controls and route writes are rejected (OKAY + RESULT reason) during Site busy or commit in flight; GPIO and COMMIT also without effective safety. Commit BRESP acknowledges request, not routing success; poll status until busy clears and check done/error. Fault/permit loss clears GPIO drive settings and active route, requiring fresh commit; completion status is historical, not live safety proof. IRQ observes sampled pad edges including protocol pins; masking policy belongs to caller. No Linux driver, ARM MMIO, board-level safe-off or native IP qualification is claimed. The raw AXI BFM is a bus test, not shared production PS driver sequencing; that layer remains pending.

## Phase 1 scope extension — compile-time protocol configuration (owner approved 2026-11-30)

ChatGPT Direct replaces Path 3; no Codex. Same PR #1569 and WBS. SITE_COUNT=1/2/4 (future 8 reserved, not accepted now), ENABLE_SWD/UART/SPI/IIC boolean, at least one enabled. Seven required profiles: Universal, SWD/UART/SPI/IIC Only, SWD+UART, SWD+IIC. Same RTL and build system; board-specific target inputs only. Disabled engines, AXI masters and unused clocks/IRQ paths must be omitted, not runtime-gated. GPIO/MUX per Site, Common and LT02 singleton. Fixed addresses per protocol/site (see native Tcl); missing windows remain unmapped, AXI DECERR required and no aliasing. No probing absent IP. Existing SWD-v5, Common v1 and LT02 behavior unchanged. Candidate capability convention bits 0–3 SWD/UART/SPI/IIC, SITE_PRESENT bitmap from compiled site count, READY remains zero until actual admission. GPIO/MUX 0x008 reports the same four protocol bits. Common ABI offsets unchanged. New image identity must distinguish board and compile-time config; manifest includes config, full reserved/present address map, target, exact source/build identity and hashes. No new runtime/driver/Golden changes.

WBS 1.1–1.3: validate board and config, derive fabric/clock/IRQ and enabled native cells. 1.4: reject disabled selectors and force OE off, preserve reset/fault/atomic safety. 1.5: generate only selected Sites/protocols. 1.6: exhaustive logical configuration/absence tests and representative reduced RTL tests; actual BD/HWH absence, error decode, ABI and Common capability checks. 1.7: Path 2 first try four-Site Universal on both targets, record real utilization/timing/DRC/IO; select representative reduced configurations including each single-protocol for measured comparisons where feasible. Do not invent XDC, remove safety, or label unbuilt combinations PASS. 1.8: BIT/HWH/BIN/Manifest/SHA256 evidence and Gate 2 review; no deployment/load/Z2/DUT operation. Current work is source-only; formal build NOT_RUN.

### Shared board-target BD and Path 2 candidate

The approved compile-time generator uses a two-level AXI fabric, since 4 Universal Sites plus Common/LT02/INTC total 23 leaf slaves, exceeding the single AXI Interconnect MI limit of 16. Root MI=3+SITE_COUNT and each Site MI=1+enabled protocols; INTC at 0x43500000, Common and LT02 singleton unchanged. GPIO/MUX register 0x50 provides an explicit native output lease, reset/fault clears it; caller must quiesce native IP before transitions. Board pad guard forces Hi-Z on permit loss/fault, requires two clock recovery and new route commit. No native hardware idle, electrical timing or runtime admission qualified. Board-to-DIB permit and fault inputs consume two additional PL pins per Site (56 total four-Site), not DUT pins. Board profile mapping is a candidate pending actual board/DIB confirmation. Z7-LITE DDR/MIO PS preset is unverified, engineering-only build; no PYNQ-Z2 preset reuse. Build entrypoint is tools/build/pl/plasma_multi_protocol_host_build.py, exact HEAD via Path 2 operator-cli. No code in Runtime, Linux driver, Common or LT02 modified. Manifest is engineering evidence (not Root-admissible deployment manifest); retain actual artifacts/reports and qualify separately from CI. No device operations.

### Timing closure candidate (Phase 1)

Use phase-related 50 MHz SPI AXI/reference clock together with per-Site AXI Interconnect clock conversion and SPI-domain reset. AMD PG153 Standard SPI C_SCK_RATIO=16, Multiples16=4 yields candidate fixed 781.25 kHz. Earlier 1 MHz was a provisional target; device compatibility and actual SCK still require qualification. Preserve 100 MHz SWD/root, stable ABI and raw safety gating. No blanket false paths; observe actual timing and CDC reports. SPI IOB warnings, external delays and 7010 intra-clock timing remain open.

## Clock design rule (Phase 1)

Normative policy: preserve the 100 MHz root AXI and Pin Router control clock. For a protocol clock with directly timed paths to/from the router, prefer the same clock or a phase-aligned, common-source integer division `f_ref = 100 MHz / N`, positive integer N, when the native IP and protocol requirements permit. Examples: 100/50/25/20/10 MHz are candidate clocks, not a qualified user-selectable list. The divider relation alone does not guarantee timing; generated-clock constraints, phase, duty cycle, skew, uncertainty, setup/hold, clock conversion, reset sequencing and external I/O timing must be verified. Never assume separately generated clocks are synchronous solely from their numeric frequencies.

Non-integer ratios, independent clocks or phase offsets require a documented engineering exception: rationale (e.g. UART 48 MHz XIN for baud accuracy), identify every crossing and its transfer contract, prove vendor-supported clock-domain behavior or implement appropriate CDC, and review actual routed STA/CDC/DRC before accepting the image. The earlier 100/16 MHz related-clock SPI design produced a 2.5 ns setup edge requirement and negative slack on router/OE crossings; it is evidence for this policy, not a universal prohibition of 16 MHz. No blanket false paths or unproved multicycle exceptions to suppress violations. AXI Clock Converter covers the AXI boundary only, not arbitrary pad data or control crossings. Preserve safe OE and lease behavior.

Keep internal clocks and divider configuration in reviewed FPGA build inputs, with exact effective clocks and resulting nominal protocol speed in engineering evidence/manifest. No arbitrary runtime clock knobs for end users. Any future configurable build clock must fail closed on unapproved profiles and require per-configuration evidence. Current fixed generator does not expose a user clock input. Device operating speed, error tolerance, electrical compatibility and driver behavior remain separately qualified. See [programming interface](programming-interface-spec-v1.md#clock-configuration-boundary-normative-phase-1).


## Fixed PS–PL resource contract (Option B, owner approved 2026-11-30)

This decision supersedes the provisional compact IRQ topology. Maintain one fixed base Device Tree per board/BSP, one shared Linux driver stack, one RTL/Tcl source, stable AXI addresses and interrupt indices, and capability-driven Linux device registration/removal and binding. No per-image DT file is required. The exact registration mechanism is a Linux integration deliverable; static DT alone does not prevent probing absent hardware.

### FPGA contract

Preserve SWD-v5 offsets and fixed windows, Common v1, LT02, and existing clock/routing safety. Omitted engines and AXI windows remain absent; bounded DECERR and no aliasing are required. Reserve 20 AXI INTC inputs at 0x43500000 for every SITE_COUNT=1/2/4 and nonzero mask. Hardware IRQ index = 5*(site_id-1)+offset; offsets GPIO=0, SWD=1, UART=2, SPI=3, IIC=4. Tie absent Sites and disabled protocol inputs to logic zero; never compress indices. This is an INTC input index, not a Linux virtual IRQ or GIC IRQ. Keep one stable PS parent interrupt. Verify actual GIC mapping, native interrupt polarity/trigger, SPI 50 MHz to 100 MHz crossing, masking, acknowledgement and reset; do not presume every native IRQ is level-triggered. Actual BD/HWH and interrupt tests must verify this layout. Prior compact-IRQ builds remain historical evidence, not fixed-IRQ-qualified images.

### Fixed DT and device lifecycle

The fixed base DT describes stable PS and reviewed PL resource inventory (addresses, clocks, interrupts, compatible strings and properties). Optional PL devices, including the interrupt controller when Golden/unknown images are active, must not automatically probe absent IP. Evaluate disabled OF nodes with controlled population/removal or an equivalent kernel-managed platform-device mechanism preserving OF, clocks and IRQ-domain resources for native 8250/OF, spi-xilinx and i2c-xiic. Generic sysfs bind cannot create a missing device; unbind alone does not guarantee against automatic rebind. A small shared lifecycle component may be necessary. Keep SWD native adapter and raw-MMIO ownership exclusive; identify Sites by resources, not tty/spidev/i2c enumeration order.

Reuse protected Root loader, exclusive reload fence, Site leases, Runtime quiesce and reservation/image binding. Block new admission, drain active operations and IRQ/DMA where applicable, close users, remove/unbind children while old PL still responds, then quiesce/remove PL IRQ controller as needed. Prove safe outputs and no conflicting owners before full reconfiguration. After verified load, establish Common identity, ABI, capability, SITE_PRESENT and admitted manifest consistency, initialize IRQ domain, register/bind only present devices, verify actual readiness, then admit work under existing transaction rules. No stale descriptors, absent probes, double ownership, automatic rebind during transition or blind retry after unknown load. Golden need not implement PLASMA ABI; do not probe PLASMA-only windows merely to discover it. Preserve Keep Loaded and existing protected recovery policy; fail closed on partial bind or unknown state.

### Scope and acceptance

Current create_block_design.tcl compresses irq_concat. Phase 1 work: fixed IRQ generator, 45 logical configuration checks, actual BD/HWH verification and receipt metadata, native simulation of IRQ source/mask/ack/concurrent attribution and inactive slots, affected Vivado builds with exact SHA/timing/DRC/CDC/utilization/hashes. Root guard currently restricts Site locks and admissions to 1/2 and devmem site_bitmap=3; B3 FPGA activation currently expects exactly one fpga-image Package. These were follow-up integration gaps, not authority to relax guards; IP-2A below resolves the Root manifest/resource part without opening Site 3/4 programming. Bundle selection, Root manifest/resource extension, actual fixed-DT Linux driver registration and hardware load/HIL are deferred. No changes to Golden, deployment, FPGA load, DUT operation or merge in PR #1569. Engineering manifests remain non-deployable. Linux follow-up must verify boot/Golden/unknown, transitions, absent-probe prevention, removal/re-registration, partial bind failure and recovery. Distinguish host-only, Vivado, Linux and HIL evidence.

## Native IP simulation findings and resulting design changes (2026-12-01)

V1-V3 behavioral simulation of the production BD (`simulate_native.tcl` reuses `create_project.tcl` verbatim; actual AMD UART16550, Quad SPI, IIC, AXI Interconnect, AXI INTC, clocking wizard and proc_sys_reset models; AMD Zynq-7000 VIP drives M_AXI_GP0) found defects that HWH, timing and DRC evidence cannot show:

- **PL reset stuck asserted (fixed).** `proc_sys_reset/aux_reset_in` is propagated ACTIVE_LOW (`C_AUX_RESET_HIGH=0`) but was tied to constant 0, so `peripheral_aresetn` never released and every PL AXI slave stayed in reset. All images built before commit `37dc82f89` contain this defect and are not functionally valid. `aux_reset_in` is now tied inactive high and the BD generator fails closed after `validate_bd_design` unless the propagated polarities and tie-offs are as intended.
- **SPI clock boundary (changed).** The per-Site synchronous 2:1 AXI clock converter in front of a 50 MHz SPI AXI port produced spurious write responses with lost AW in simulation. The native SPI AXI-Lite slave now runs on the 100 MHz fabric clock and keeps the phase-related 50 MHz `ext_spi_clk`; the AXI/SPI crossing uses the AMD IP's own CDC (`Async_Clk=1`, xpm_cdc). No interconnect clock conversion, `reset_spi` or 50→100 MHz IRQ crossing remains. SCK ratio and nominal 781.25 kHz are unchanged; this still follows the clock design rule (same clock for AXI, integer-related 100/2 protocol clock).
- **Driver sequencing requirement (Linux follow-up).** With `Async_Clk=1`, SRR soft reset and SPICR FIFO resets complete through CDC; a DTR write about 200 ns after the FIFO reset was silently dropped (TX_EMPTY=1, no SCK). Software must allow the reset to settle (the testbench uses 1 µs) before the first transfer.
- **Board requirement (DIB follow-up).** AXI Quad SPI tri-states SS/SCK while disabled or in reset, and the Pin Router releases native pads without a lease. SPI CS therefore needs an external pull-up (inactive) on the DIB; SCK/MOSI idle levels are undriven in those states.
- AXI IIC sets ISR[1] when a master receiver NACKs its final byte; drivers must not treat it as an address NACK on reads. AXI UART16550 resets LCR to 0x03 (8N1).

Timing closure for XC7Z020 Universal: the Site fabric SWD master port (M01) has an AMD AXI register slice when SWD is compiled, `site_pin_mux` keeps `pending_q` tracking the shadow in IDLE (behavior-equivalent; removes `site_busy` from its enable), and post-route `phys_opt_design` runs in memory only when routed setup WNS is negative. No clock, XDC, false-path or multicycle changes.

## IP-2A Host Integration (Gate 1 approved 2026-12-02)

The Universal Image becomes Root-admissible without a new Registry, Loader or SDK; OPF Core is unchanged.

- **Manifest declares, Root grants.** `pl/projects/multi-protocol-native/verify_hwh.py --build … --output` turns a verified host build (receipt hashes, HWH, BIT→BIN equality) into a deterministic FPGA-only Bundle v3 whose `plasma.fpga.image.v1` manifest lists resource *names* only. The trusted table `MMIO_RESOURCES` in `pl/hil/fpga_image_guard.py` holds every window, Site, identity word and role (SWD-v5 Sites 1–4, UART16550/Quad SPI/IIC/Pin Router per Site, INTC). Import fails on any overlap.
- **Root admission** (`fpga_image_root.py`): the release `site_bitmap` must equal the contiguous bitmap derived from the declared Site resources, and the SITE_PRESENT identity word must equal it. The identity set must match exactly. The owner window must contain SWD Site 1, and each window must lie wholly inside or outside the owner. The HWH address map must match exactly. Kernel owners and devmem VMAs are checked across every declared window, not only the owner window. Identity is read through one read-only aperture per identity-bearing window. The legacy (non-declared) path is unchanged.
- **Least privilege.** Sites 3/4, every native window and the Site 3/4 Pin Router windows have role `register-diagnostic`; since IP-2C, `pin-router-site1`/`-site2` have role `site-owner-route` (see below). `PROGRAMMING_SITES = (1, 2)` keeps Site locks, Site pages and Site admission at 1/2, so this opens no Site 3/4 programming.
- **Pin Router user-space core:** `software/native/pin_router/plasma_pin_router.{h,c}`, with injectable `read32`/`write32` and full-word access only. It covers identity/ABI/capability admission, route encode/validate (rejects 14/15, duplicates and disabled endpoints), SHADOW stage + readback, atomic COMMIT with bounded STATUS poll and ACTIVE readback, GPIO read/configure (OUT/OD before DIR), native lease acquire/release, and safe cleanup. Cleanup writes only state observed nonzero, never needs PERMIT to restore, and never enables an output. Only a transport failure or an unknown outcome (missing/foreign receipt) poisons the core; a deterministic RESULT rejection returns BUSY/LEASE_STATE/SAFETY without poison (ABI 2.0). SWD keeps SWD-v5 engine ownership and needs no native lease. The ctypes binding `plasma_interfaces/pin_router.py` serves both Cocotb (`pl/verification/test_site_pin_router_c_rtl.py`, RTL `site_pin_axi`) and the Z2 diagnostic. No second copy of the register algorithm exists.
- **Physical negative COMMIT/GPIO writes are not run on Z2.** Under ABI 1.0, PERMIT low answered SLVERR (an ARM imprecise abort). ABI 2.0 answers OKAY + RESULT SAFETY, but the Z2 diagnostic keeps its scratch/SHADOW write allowlists until IP-2C-P proves the v2 Image on hardware.

## IP-2C-H SWD + Pin Router host integration (Gate 1 approved 2026-12-02, HOST ONLY)

Capability-based SWD on the Universal Image, reusing the OpenOCD `plasma_swd` adapter, the native SWD C core and the Pin Router C library unchanged in algorithm. There is no OpenOCD core, RTL or SWD-v5 ABI change, and no Image-SHA dispatch.

- **Root grants the route.** `fpga_image_guard.site_router(release, site)` returns `(Pin Router base, SWD route)` only for Sites 1/2 of a release that declares `pin-router-site<N>`. Otherwise it returns `None` (legacy fixed-pin image). `SITE_SWD_ROUTES = {1: 0x32, 2: 0x32}` holds the PYNQ-Z2 board fact: pad0 = SWCLK and pad1 = SWDIO are the same pins as the fixed image. Site admission record/receipt `plasma.swd.ps-admission.v4` adds `pin_router_base` and `swd_route` (`none` for fixed-pin). The `/proc` census allows a cooperating Site owner only its own SWD page plus its own Router window.
- **Caller passes the route, the adapter never reads the record.** This preserves the owner decision of 2026-11-03 (commit 37e69b339). `ps/runtime/ppu_site_adapter_abi5.py` validates the receipt (exact base for the Site, 48-bit hex route) and inserts `plasma_swd route <hex>` after `plasma_swd site N`. A malformed receipt is revoked before OpenOCD starts (`ADMISSION_RECEIPT_ROUTE_INVALID`).
- **One Site lifecycle.** `software/native/swd/plasma_swd_site_route.{h,c}` is used by the PS owner and by the C+RTL simulation.
  - Engage: `recover_off` (MODE_OFF proven), then Router identity/CAP_SWD, route check (exactly one SWCLK + one SWDIO), then the idle precheck. A native lease, GPIO DIR or in-flight state is refused; a stale ACTIVE/SHADOW under MODE_OFF is cleared. It then stages SHADOW, does COMMIT, reads back ACTIVE == route, PAD_OE == 0 and NATIVE_LOCK == 0, and only then runs `fifo_admit` (NORMAL).
  - Release: MODE_OFF first, then Router `safe_cleanup`.
  - SWD never writes NATIVE_LOCK ≠ 0 or GPIO_DIR ≠ 0. The PS mapping router allowlist enforces this.
  - Faults use the existing SAFE_OFF / poisoned / uncertain paths. There is no retry and outputs are never restored.
- **B1 (closed on host by IP-2D).** Pin Router ABI 2.0 ([contract](pin-router-abi-v2.md)) answers OKAY + RESULT for dynamic safety/ownership refusals and exposes STATUS.SAFE, COMMIT_TAG and SAFETY_GEN. A safety loss during an engaged SWD session makes release report SAFETY_LOST, so the Job becomes UNKNOWN. ARM Linux / physical PERMIT evidence remains IP-2C-P.

## IP-2E — External Safety Pin Decoupling (Gate 1 approved 2026-12-02)

Implemented in PR #1611 (host-only evidence in the [verification plan](fpga-ip-verification-plan-v1.md#ip-2e-external-safety-pin-decoupling-2026-12-02-pr-1611)). Owner scope: remove external PERMIT/FAULT ports from PYNQ-Z2 and Z7-LITE development images, drive the existing internal guard inputs from constants 1/0, and keep the twelve existing pad assignments per Site, ABI 2.0, SWD-v5 ABI, reset/route/OE/ownership invariants and independently injectable RTL safety tests. No new Safety Manager or power IP in this increment. The development profile cannot sense external power faults; STATUS.SAFE is not electrical safety evidence and SAFETY_GEN does not measure external fault events. Future Power/Analog IP and independent hardware protection will supply real safety signals. Distinguish changed image identity and update all affected build/manifest/test/documentation consumers. Host-only verification: both boards, seven existing build profiles each, native V1–V3 simulation, focused regression and required CI. No deployment, hardware operation, sandbox relaxation or merge before Gate 2.


## IP-4B.1 — IIC programmable timing (Gate 1 approved 2026-12-06)

XC7Z020/PYNQ-Z2 host-only, existing AMD AXI IIC v2.1 and 100 MHz AXI.
D01–D08: PG090 review, timing profiles, PS API, scoped MMIO allowlist,
idle/ownership guard, bound Provider settings, actual native XSim, existing
CI/Gate 2 preflight. No XC7Z010 build, Codex, physical operation, deployment,
new gate, catalog promotion or merge without owner Gate 2.

PG090 (2024-12-18) [IIC parameters](https://docs.amd.com/r/en-US/pg090-axi-iic/IIC-Parameters)
and [THIGH](https://docs.amd.com/r/en-US/pg090-axi-iic/Timing-Parameter-THIGH-Register-THIGH)
define SCL timing in AXI cycles, including controller and inertial-delay overhead.
The generated default filter delays are zero; actual HWH/model inventory must be
checked. PG090 warns the nominal period can vary by up to four AXI cycles.
The initial profiles add four cycles to the nominal period and use asymmetric
fast-mode timings to avoid a nominal 50%-duty low period shorter than the
I2C tLOW minimum. Full eight-register readback is required before enable.
Candidate values (TSUSTA, TSUSTO, THDSTA, TSUDAT, TBUF, THIGH, TLOW, THDDAT):
100k (570,500,430,55,570,497,493,1);
400k (90,90,90,40,160,97,143,1);
1M (38,38,38,17,62,37,53,1).
These are provisional 100 MHz profiles, not measured SCL/physical signoff.
No extra PL clock domain or divider. Compare actual native model waveform
against mode bounds; verify repeated START, NACK, clock stretching, Site
isolation and default recovery. No relaxation of external electrical limits.

The already Root-admitted Site 1/2 session writes timing only with controller
disabled and both FIFOs empty, bus not busy. Apply every session including
legacy default 100 kHz so settings cannot leak across Jobs. Uncertain MMIO or
readback mismatch seals the session under existing UNKNOWN recovery.
Optional exact bound EEPROM Provider setting iic_clock_hz selects one of
100000/400000/1000000; omission selects 100000. It is part of the existing
Profile identity/Plan, not an independent runtime override. Device-specific
frequency and electrical applicability remain separately qualified; do not
promote IC support or modify Catalog. Initial source implementation only;
CI, actual XSim and integration evidence remain pending.


## IP-4C.1 — UART programmable configuration (Gate 1 approved 2026-12-07)

XC7Z020/PYNQ-Z2 Universal four-Site; reuse AMD AXI UART 16550 v2.0,
48 MHz external XIN and 100 MHz AXI. D01–D08: vendor register/clock review,
immutable configuration, bounded PS transport, same-Site Root/MMIO and
Pin Router session, bound settings, CDC/STA, actual AMD native V1–V3 and
routed FPGA build/CI/preflight. No XC7Z010, Codex, deployment, physical
operation, additional gate, bootloader algorithm or Catalog qualification.

[PG143 register space](https://docs.amd.com/r/en-US/pg143-axi-uart16550/Register-Space)
and [XIN](https://docs.amd.com/r/en-US/pg143-axi-uart16550/XIN-Clock):
external XIN <= AXI/2; integer divisor = 48 MHz/(16*baud). Candidate
requested baud/divisor: 9600/313, 19200/156, 38400/78, 57600/52,
115200/26, 230400/13, 500000/6, 750000/4, 1000000/3; admission
error <=2%, not a DUT electrical tolerance guarantee. Data bits 5–8,
none/odd/even parity, legal 1/1.5/2 stop bits, FIFO triggers 1/4/8/14.
No flow control or DMA. PG143 LCR stop setting changes TX duration;
RX checks only the first stop bit. Readback DLAB/DLL/DLM/LCR/FCR, use
TEMT rather than THRE alone for release, observe all destructive LSR
errors. No reconfiguration of an active session.

Production Batch binds one immutable UART Profile (same settings for every
participating PPU/Site); independent hardware rates remain engineering
coverage only. Initial UART transport source consumes exact bound fields;
no unqualified UART bootloader Provider/production Catalog registration.
Root Site 1/2 candidate UART resources are the existing 64 KiB windows,
same-Site Pin Router ABI 2, fixed route 0x5400 (pad2 TX/pad3 RX, matching
native test peers). Configure with disconnected route, then acquire
native lease. No new privileges, direct hardware invocation or Site 3/4
programming admission. Pending or unknown admission records block reload
and subsequent Site use; no blind revoke. Native FIFO simulation cannot
prove Linux polling scheduling at 1 Mbaud; physical throughput NOT_RUN.

Retain actual routed UART XIN CDC-11 findings until their structure,
independence and timing are reviewed; no blanket waiver or false path.
All new source/driver/native/routed acceptance initially NOT_RUN.
