# FPGA IP Verification Plan v1

Status: Phase 0 planning; all new implementation, build, driver and hardware tests below NOT_RUN. Existing SWD HIL is retained only for its exact prior configuration. Follow [FPGA verification guide](../development/fpga-verification-guide.md), root [AGENTS](../../AGENTS.md) and [integration spec](fpga-ip-integration-spec-v1.md).

| Phase | Deliverable and acceptance | Current status |
| --- | --- | --- |
| 0 | Owner baseline, six documentation topics, consistency/link checks, applicable hosted CI, docs-only diff | Document review / PR evidence separately reported |
| 1 | Four-Site AMD IP integration; simulation, synthesis, implementation, utilization and timing | NOT_RUN |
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
