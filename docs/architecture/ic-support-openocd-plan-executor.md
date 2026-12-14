# IC Support OpenOCD Compiled-Plan Executor

Status: **Current normative OpenOCD PS placement (§2) and Site power/reset safety (§11).** The software-only compiled-plan executor described in §1 and §3–§10, §12–§13 (Phase 3.8) is **retired** and kept as historical record.

> **Retired by S5 (2026-11-08):** `OpenOCDPlanCompiler`, `OpenOCDPlanExecutor`, `KL25OpenOCDPlanCompiler` and the `OpenOCDInterface` software-validation branch were deleted from the PPU Runtime. The only Runtime OpenOCD path is the C-3 Site Worker driven by the verified Bundle v3 Profile; IC Catalog / admission data is never a Runtime dependency. Historical STM32 admission evidence is reproduced by `data/ic-support/benchmarks/stm32f103c/stm32f103c_vendor_neutral_admission_historical_replay.py`. See the [deletion-first roadmap](plasma-core-convergence-and-deletion-first-roadmap.md).

## 1. Purpose

Plasma validates the software boundary between a canonical `OpenOCDExecutionPlan` and an external OpenOCD-like process without enabling production hardware execution.

The chain is:

```text
Exact ICPN
  -> ResolvedICSupport
  -> Programming Profile + Memory Geometry
  -> OpenOCDPlanCompiler
  -> canonical OpenOCDExecutionPlan
  -> OpenOCDPlanExecutor
  -> explicitly injected software-validation process launcher
  -> fake OpenOCD process in CI
```

The production hardware gate remains closed.

The NXP `MKL25Z128VLK4` post-review candidate uses the same isolated executor with a dedicated compiler and fake process. It does not enter the production catalog or routing allowlist. Its manufacturer-reviewed canonical fields, operation admission, and pinned OpenOCD backend evidence are separate prerequisites, and all three must agree before a KL25 plan can cross the fake-process boundary.

## 2. Current system boundary: PS only

The current IC Support execution path stops at the programmer's **PS software layer**. The compiled-plan executor is PS/OpenOCD work.

The intended near-term physical path is:

```text
Plasma PS runtime
  -> OpenOCD compiled-plan executor
  -> OpenOCD process
  -> debug/programming adapter
  -> target IC
```

The FPGA PL is **not** part of this *software-only compiled-plan executor acceptance*. No current executor acceptance criterion depends on PL logic, PL registers, a PL programming engine, or PS-to-PL command transport.

### Mandatory deployment boundary: Z2 PS owns live OpenOCD

For PLASMA's **physical Z2 SWD path**, the OpenOCD programming process belongs to
**Z2 PS (embedded Linux)**, not the SWPC integration workstation. The
[current physical SWD selection](../development/swd-legacy-path-retirement.md)
uses the PS-local `plasma_swd` adapter with the paired PL ABI-v5 image.

The retained WordPort/Remote Bitbang experiment below shares the same process
placement. It is a comparison path, not the current product programming route:

```text
SWPC: Web / Controller / BFF
  -> Ethernet: high-level Job commands, progress and receipts
Z2 PS: OpenOCD -> PS-local UNIX WordPort/Remote Bitbang bridge -> MMIO
  -> AXI4-Lite
Z2 PL: FPGA SWD engine -> SWCLK/SWDIO -> target DUT
```

**SWPC OpenOCD is permitted for offline build, QEMU/mock, CI or lab-tool
qualification only; SWPC must not host live OpenOCD for physical programming.**
One exception (owner-approved 2026-11-15): an ST-LINK on SWPC may run OpenOCD
against a DUT as an independent verification control group. It is not a product
path, does not forward traffic into Z2, and its result is never Site, Z2 or E/P/V
evidence.
Do not tunnel the live Remote Bitbang socket or per-bit SWD traffic from SWPC
into Z2. A local UNIX socket is an internal Z2 PS process boundary, not an
Ethernet/API boundary. Path 2/3 SWPC development workers may deploy and
observe Z2, but they do not inherit ownership of its programmer backend.

This is a *placement/ownership invariant*, not a physical qualification claim.
Any approved comparison using remote_bitbang still needs its own ARMv7 Z2 PS
adapter validation before real DPIDR; an x86_64 SWPC build is not a substitute.
Repository-contract CI cross-checks the retained WordPort entrypoint and Z2 runtime
installer to guard placement, not to select the product adapter. Changing
placement requires a revised Gate 1 and aligned contracts, implementation and CI.

A future Plasma-native PPU path may later be:

```text
ResolvedICSupport
  -> Native PPU backend
  -> PS driver
  -> PL programming engine
  -> target IC
```

but that is a separate future phase and must not be inferred from OpenOCD readiness.

> §3–§10 below are historical (retired compiled-plan executor); they are not current Runtime behavior.

## 3. Core invariant

```text
software executor validated
    !=
hardware runtime enabled
    !=
physical programming validated
    !=
PL-native programming implemented
```

`SiteExecutionRouter` therefore continues to report the production OpenOCD route as:

```text
backend_implementation_state: plan_compiled_not_executable
hardware_runtime_ready: false
```

A real Site Job still fails before JobRegistry insertion, PPU lease reservation, SiteWorker queueing or interface execution.

## 4. No default process launcher

`OpenOCDPlanExecutor` intentionally has no default process launcher.

Constructing the executor in normal runtime code is insufficient to start a process. Calling `execute()` without an explicitly injected launcher fails closed as `INTERFACE_NOT_CONFIGURED` and reports `hardware_runtime_ready=false`.

CI explicitly injects `asyncio.create_subprocess_exec`, but redirects the executable to a fake OpenOCD Python process. The current software acceptance does not configure, invoke or probe a physical adapter or IC.

## 5. Canonical-plan verification

Before any software-validation process can launch, the executor recompiles the canonical plan from:

```text
ResolvedICSupport
+ JobRequest
+ configured target_cfg
```

and requires exact equality with the supplied structured plan.

This protects at least:

- exact ICPN identity;
- operation identity;
- Programming Profile identity;
- Memory Geometry identity;
- OpenOCD target identity;
- Main Flash base and size;
- erase/program granularity;
- operation command list;
- artifact roles, sizes and hashes.

A modified or stale plan is rejected before process launch.

## 6. Isolated artifact staging

The executor creates a fresh temporary workspace for each process execution.

Input Programming Image artifacts are:

- derived from inline `JobRequest.image` bytes only;
- checked against the plan's exact byte count;
- checked against the plan's SHA-256;
- written under an executor-generated filename, never a caller-supplied path;
- permission-restricted on POSIX hosts;
- substituted into the canonical command only after staging.

READ outputs are also assigned executor-generated paths. After the fake process exits successfully, every expected output must exist and have the exact size declared by the plan before it is returned as a named read section.

The temporary workspace is removed on success, process failure, timeout and task cancellation. Timeout and cancellation both terminate a still-running child process before returning control.

## 7. Command/process boundary

The executor uses argv-based process launch; no shell is involved.

The process argument shape remains:

```text
<executable>
-f <interface_cfg>
-f <target_cfg>
[-c "adapter serial ..."]
-c <compiled command 1>
-c <compiled command 2>
...
```

Plan artifact tokens such as `${PLASMA_IMAGE_BIN}` are replaced only with executor-owned staging paths. Unknown or unresolved Plasma artifact tokens fail closed.

`adapter_serial` is constrained to a conservative character set before it can enter an OpenOCD command string.

## 8. Fake-process CI acceptance

The regression executes a real subprocess, but the process is a fake OpenOCD Python program. It validates:

- argv construction;
- interface/target configuration placement;
- command placement as separate `-c` argv values;
- SHA-256-bound Programming Image staging;
- READ output collection;
- stdout/stderr capture;
- non-zero exit propagation;
- timeout kill behavior;
- task-cancellation kill behavior;
- missing output detection;
- wrong-size output detection;
- workspace cleanup;
- tampered-plan rejection before launch;
- invalid timeout rejection before launch;
- no-launcher fail-closed behavior.

This test proves the PS software process boundary. It does not prove that OpenOCD accepts every command against STM32F103 silicon and does not validate any PL path.

The KL25 regression applies the same limit: it checks argv construction and safe PROGRAM staging against a fake process only. It never invokes the installed OpenOCD binary, an adapter, or a target.

## 9. Direct OpenOCD interface remains non-executable

`OpenOCDInterface` does not own an alternate production subprocess path around the compiled-plan executor boundary.

Direct:

```text
erase
program
verify
read
```

remain fail-closed for production hardware use while the hardware runtime is disabled. `safe_shutdown()` does not create a latent OpenOCD subprocess ingress when no Job is admitted.

## 10. Current coverage meaning

The executable catalog/evidence baseline is:

```text
Exact ICPNs:                               286
Base Devices:                               91
Deterministic OpenOCD-mapped exact ICPNs:  286
Direct IC Support-bound exact ICPNs:         2
Unresolved Programming Profile ICPNs:      284
Evidence-backed Programming Profiles:        1
OpenOCD plan-compiled Programming Profiles:  1
OpenOCD plan-compiled exact ICPNs:            2
Software-executor-validated profiles:         1
Software-executor-validated exact ICPNs:      2
OpenOCD hardware-runtime-ready exact ICPNs:   0
Native PPU runtime-ready exact ICPNs:         0
```

The software-executor count must not be presented as physical programming support. Likewise, the 286 deterministic OpenOCD target mappings are catalog-routing evidence, not 286 executable Programming Profiles. Native PPU readiness remains a separate future PL-related metric and is not advanced by this executor.

## 11. Site power/reset safety contract

Offline programming introduces a stricter safety requirement than ordinary online debug: an already-programmed target must not be allowed to execute uncontrolled application code merely because target power was enabled in the Site socket.

Plasma therefore defines a Site-level power/reset sequencing contract independently from the execution backend.

Safety invariants:

1. Target power is OFF by default.
2. Site reset is asserted before target power is enabled.
3. Power-good must be established before reset ownership can be transferred to the execution backend.
4. Reset ownership may only be transferred to a backend path that guarantees connect-under-reset semantics.
5. On success, failure, timeout, or cancellation, the Site must reclaim/assert reset before target power is removed.
6. On cancellation while a backend operation is active, Plasma must reclaim/assert reset before cancelling the backend task/process.
7. No other Site is affected by this sequence.

Canonical sequence:

```text
SAFE / POWER OFF
  -> Site assert reset
  -> Target power ON
  -> Wait power-good
  -> Transfer reset control to execution backend
  -> Backend operation
  -> Site reclaim/assert reset
  -> Target power OFF
  -> SAFE
```

Cancellation sequence:

```text
Backend operation active
  -> cancellation requested
  -> Site reclaim/assert reset
  -> cancel backend task/process
  -> Target power OFF
  -> SAFE
```

`transfer_reset_control_to_backend()` is an ownership handoff, not permission to let the target execute. For a future OpenOCD runtime, the implementation must prove that the SWD/SRST path can acquire the target under reset before the Site releases its own reset hold.

The software contract is represented by `SiteSafetyControl` and `SiteSafetySequencer`. CI covers success, operation failure, cancellation ordering, power-good failure, invalid timeout, and best-effort power-off when reset reclaim itself fails.

This does **not** enable real DUT power, NRST/SRST, PL control signals, or physical OpenOCD execution. The production route remains:

```text
hardware_runtime_ready = false
```

A future hardware implementation is expected to provide independent per-Site equivalents of:

```text
TARGET_PWR_EN
TARGET_RESET_N / SRST
TARGET_PWR_GOOD
```

Target voltage sense, current sense/current limit, and controlled discharge should be treated as recommended hardware-safety additions rather than assumptions embedded in the current software contract.

When real OpenOCD runtime support is later enabled, unnecessary interactive services should remain disabled by default. GDB and Telnet are not required for normal offline programming; any automation interface must be explicitly scoped and locally restricted.

## 12. Next hardware gate

A later separately approved hardware phase may evaluate whether this **PS/OpenOCD** executor can be promoted to real OpenOCD runtime use. That phase must independently validate at least:

- installed OpenOCD version and scripts on the PS-side runtime host;
- adapter/interface configuration;
- target detection;
- connect-under-reset and reset-ownership handoff behavior;
- per-Site target power control and power-good handling;
- erase/program/verify/read behavior on known STM32F103 hardware;
- cleanup/reset/power behavior after success, failure, timeout and cancellation;
- evidence retention for the physical test.

No PL involvement is required for the OpenOCD process itself, but PL may be used to implement the Site-level power/reset safety controls if that is the chosen hardware architecture.

Until that gate passes, `hardware_runtime_ready` remains false.

## 13. Non-goals

The current software executor contract does not:

- infer Programming Profiles for the 284 unresolved production exact ICPNs;
- make production OpenOCD Jobs hardware-executable;
- run a real OpenOCD binary against hardware;
- access a debug adapter, Z2, FPGA or IC;
- implement or validate PS-to-PL programming transport;
- implement the Plasma Native PPU driver or PL programming engine;
- create PPU or Socket validation evidence;
- deploy or restart Plasma services.
