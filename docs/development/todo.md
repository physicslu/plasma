# Plasma Development Debt Register

This file tracks known executable gaps that are intentionally deferred from the current implementation scope. A Current architecture document may link here, but it must not describe these items as already implemented.

An item leaves this register only when its backend invariant, recovery semantics, tests and operator documentation are merged together. UI-only masking is not closure.

## High Priority

### Unified PLASMA OpenOCD Engine — Final Consolidation (Gate 1 2026-11-30, U3+U4+U6)

**Status:** U1 (#1588) and U2 (#1590, deployed, HIL H0–H7 PASS) merged. Final Consolidation is implemented in a Draft PR: Generic and Legacy Native product paths removed; validators, Catalog provider (`plasma-openocd` 0.12.0+dev 5088db4c), L2 source lock (v2 re-binds v1), KL25 CFG lock and L3 (v2 re-binds the U2 HIL) moved to the Unified engine. Design: [§21](../architecture/plasma-unified-openocd-engine-gate1.md), [ADR-0011](../adr/0011-unified-plasma-openocd-engine.md).

**Open / deferred:**

- U5 Independent Engine Release: deferred by the owner.
- #1585 Declarative Flash Bank Configuration: separate work.
- KL25 stays L1 CANDIDATE; its operations need real SWD/silicon evidence.
- Catalog v6.31 closure `validate` FAIL stays tracked in #1591; no CI guard is relaxed.
- Deploy is not part of this PR; the next Control Station release rebuilds its product Catalog snapshot with the new provider.

### Programming Profile v2 Phase 3 — Profile Editor + managed Profile selection (Gate 1 approved 2026-11-29)

**Status:** implemented Host-only in a Draft PR: Manager SQLite Catalog database schema v4 Profile store (revisions, conflict, soft delete, backup / restore), Manager REST + BFF, EMode Editor, PMode selection, Batch-frozen revision → effective Route → Resource Set → PPU admission → Provider, Receipt traceability; Mock CD covers save → Batch → restart. Contract: [Programming Profile v2 — Phase 3](../architecture/opf-programming-profile-v2-provider-neutral.md). **Open:** Gate 2 merge; deployment; Site HIL of a Profile-selected SWD clock / Region; multi-Region Providers, EEPROM / OTP / Option Bytes backends, Provider timeout, Site Hardware Adapter (VDD / VPP / current / NRST / BOOT / Pin Matrix) remain unimplemented and are shown UNSUPPORTED; a Manager rollback below schema v4 after a Profile was saved needs a pre-Profile database backup.

### Programming Profile v2 Phase 2 — Managed Runtime Integration (Gate 1 approved 2026-11-29)

**Status:** implemented Host-only in a Draft PR (Manager → PPU admission → C-3 Worker → ABI-v5 adapter → Receipt; default `NO_RESET`, explicit `RESET_HALT` / `RESET_RUN`). Contract: [Programming Profile v2 — Phase 2](../architecture/opf-programming-profile-v2-provider-neutral.md). **Open:** Gate 2 merge; deployment (the live Z2 Runtime still ends with `reset run`); Site HIL for NO_RESET / RESET_HALT / RESET_RUN (real OpenOCD chain abort, `verify_image` on STM32F1, post-`shutdown` target state NOT_VERIFIED); the shipped STM32F103C8T6 Route permits NO_RESET / RESET_HALT / RESET_RUN (owner Gate 1 2026-11-29; default NO_RESET); `PROGRAMMING_REQUIRED_RUN_ONCE`, `TEST_RUN`, Power Control and hardware actions remain out of scope.

### Legacy `flash_cycle` Retirement — Path 3 implementation Gate 1

**Status:** PR #1469 merged at `b3cd58d3dc86667a1b9c708ecd943ec84b8d94d7`; post-merge Python/Web regression follow-up is pending in Draft PR #1470 under the same approved Path 3 Gate 1. Legacy admission/executors are removed; clients use ordered operations and independent read. Corrective PR acceptance and separate Gate 2 remain pending. HIL/deployment NOT_RUN.

**Scope:** Replace legacy single `flash_cycle` operation throughout current Manager/PPU Gateway/Runtime/OpenOCD/Provider/Bundle/Route/CLI/Web contracts and active tests with ONE `programming` Job using ordered `operations[]` (Erase/Program/Verify); keep independent `read`. Existing EMode/PMode execution and multi-Site scheduling are the baseline.

**Required:** Inventory actual live callers and deploy tools, remove legacy alternate dispatch/admission/receipt/schema/enum/provider/adapter code and migrate still-used CLI or frontend callers to the canonical API/Job Binding. Update normative documentation and focused positive/negative tests; keep immutable historical evidence and old HIL receipts unchanged. No permanent compatibility shim or parallel execution paths. Preserve safety/authorization, stable identities, Resource Set/Job Binding/SAFE_OFF, Site isolation, `OUTCOME_UNKNOWN` no-blind-resend, cancellation/recovery and exact E/P/V/R semantics. Verify with relevant Host-only tests and GitHub CI; report exact SHA and added/removed LOC and any remaining legacy references.

**Exclusions:** Repeat implementation, default Target Finalization/`reset run` behavior changes (tracked in [opf-target-finalization-controlled-run-todo.md](../architecture/opf-target-finalization-controlled-run-todo.md)), FPGA RTL, deployment and any SWPC/Z2/DUT operation. Do not merge without explicit owner Gate 2 approval. This backlog entry is not evidence that the removal is complete.


### PLASMA M0–M4 — 安裝／執行／OpenOCD 架構精簡與八通道燒錄路線圖

**Status:** PLANNED — 2026-11-03 Owner roadmap recorded; **no Gate 1 implementation scope or Gate 2 merge approval granted by this documentation item**.

**Single source of plan:** [PLASMA M0–M4 B/C, SWD Driver and OpenOCD Roadmap](plasma-m0-m4-architecture-simplification-roadmap-2026-11-03.md).

- **M0 / P0:** PR #1280 systemd 249 kill fix is merged, but real Z2 D5 timeout/cgroup re-acceptance still requires evidence. Resume D6 Site 2 Probe and D7 seal recovery **only after D5 PASS**. Separately fix Runtime upgrade stale-process [Issue #1263](https://github.com/physicslu/plasma/issues/1263).
- **M1 / P0:** Read-only Gap Audit and target contract: **two PS always-running product processes** (`plasma-web`, `plasma-server` including C1/C2/C3), **on-demand Bootstrap** with independent recovery and on-demand per-active-Site OpenOCD. Operator selects exact MCU/Firmware first, resolves Bundle, **Prepare Once → Program Many → Release**, with pinned per-Batch/Per-Site Programming Context, cache validity, per-DUT re-Probe, global FPGA reload fence and minimal separately scoped implementation PRs. Linux user/group choice deferred; retain safety invariants.
- **M2 / P1:** Implement M1's lifecycle and Context design (Bootstrap start-on-demand, C1/C2/C3 in one `plasma-server` process, per-active-Site OpenOCD with qualified Batch reuse) plus OpenOCD/Driver responsibility simplification. B3 success selects Active; FPGA Image load requires explicit authorization; no independent B4. Keep essential recovery/safety controls and special-Package isolation. No implementation is approved by this backlog entry.
- **M3 / P1:** One real STM32F103 Site 2 `Probe → Erase → Program → Verify → Readback → Result` with exact target/electrical qualification and SWPC-observable evidence.
- **M4 / P2:** C1 Per-Site Job management and C3 independent hardware operation, first two Sites concurrently, then eight-Site measured hardware HIL. FPGA image switch still PPU-wide fenced. **Owner-frozen 2026-11-15 design:** [Unified 8-Site Scheduler, Manual Repeat and Work Order Quantity v1](../architecture/unified-8site-scheduler-repeat-work-order-v1.md) / [ADR-0010](../adr/0010-unified-site-scheduler-repeat-work-order.md): one Scheduler/Repeat engine for EMode/PMode; Manual 1..10000 cycles and replacement acknowledgement; Automation whole-Work-Order PASS quota, bounded make-up, independent Site lanes, durable accounting and fixture handshake. **Implementation/Host-only/HIL remain TODO.**
- **Higher-priority dependencies from the existing TODO:** electrical programming and Site voltage/power compatibility (especially before multi-IC automation), recovery/uncertain outcomes, and authenticated physical programming. **Defer** DMA/data-plane/UI polish unless measured blocking evidence arises.

**Scope boundary:** documentation only; no source/runtime modification, PR merge, Z2/SWPC/DUT operation or implied HIL result. Do **not** change WBS counts until individually reconciled. Follow the exact Gate 1/Gate 2 boundaries in [AGENTS.md](../../AGENTS.md).

### OPF Programming Profile — Data-driven Memory Regions / Banks / Partitions

**Status:** TODO / DESIGN NOT IMPLEMENTED — recorded 2026-11-11. This backlog item is not approval to change executable contracts, deploy, or operate a PPU/DUT.

**Priority / layer:** P1 architecture follow-up — OPF Programming Profile, evidence-backed Device Memory Geometry, Provider qualification, Resource Set / Job Binding, Manager and Console.

**Current limitation:** The committed OPF `plasma.opf.programming-route.v1` Programming Profile has exactly one `flash_profile.flash_base` and `flash_profile.flash_size`. `bundle_v3.py` exposes those as one Resource Set memory window and validates READ/ERASE ranges against it. The per-Site READ merged in PR #1401 uses this single-window contract for the full default read; it does **not** implement arbitrary memory regions or partitions.

**Target design — Profile-owned declarations, no MCU-specific regions hardcoded in OPF Core / Provider / Console:**

- Model a variable-length, versioned collection of **Memory Regions** in the Programming Profile. Each declares a stable `region_id`, display name, base address, size, read/write/erase constraints, operation eligibility, optional bank/partition affiliation, and a Profile-defined default-READ selection. Region categories/names/counts must remain data-driven; never assume fixed Main Flash, Data Flash, OTP, Option Bytes, ROM, or a fixed number of banks.
- Distinguish **physical Memory Region**, **Flash Bank** (when applicable), and **logical Partition** (when declared); relationships and applicable constraints must be explicit. A logical partition must remain within an authorized parent region/bank. Handle overlap/aliases deliberately; do not infer that every memory-mapped region can be read using the same protocol.
- Preserve source-of-truth separation: authoritative manufacturer/exact-IC **Device Profile** owns memory geometry and evidence; the **Programming Profile** selects/maps that geometry into Provider-specific operations and policy. Cross-check exact ICPN, silicon/revision restrictions, geometry, evidence, Site/Provider qualification and hardware admission. A Profile field alone never elevates an operation to SUPPORTED or authorizes protected/irreversible access.
- Define an explicit, versioned `region_id` in Resource Set constraints, per-Region operation qualification and Job Binding/Receipt identity; bind each READ/ERASE/PROGRAM/VERIFY to a qualified region and exact address/length. Reject out-of-range, cross-region, overlapping/ambiguous, unsupported or protection-restricted requests **before hardware I/O**. Consider bank/partition identifiers only where needed for unambiguous authority; do not use display labels as identity.
- Make `default_read`/read policy Profile data, not Console code. Per-Site READ may execute multiple separately admitted regions without silently treating a partial result as full PASS. Keep Region-specific Binary files, SHA256, addresses/sizes, provenance and a manifest/receipt; report `PARTIAL`/FAIL accurately when one region cannot be read. Preserve independent Read Job semantics, SAFE_OFF, owner/lease guards, outcome-unknown reconciliation and **no automatic resubmission**.
- Keep the operator UX compact: one READ action per qualified Site, no raw address/length input by default. For multiple outputs, support a genuine directory-picker flow where available and a clearly disclosed ZIP/download fallback where not; never claim a chosen folder or successful save without evidence.
- Design a bounded schema migration/replacement and update all producers/consumers together (Programming Profile, Bundle v3 identity, Provider adapter, Manager, API, Console, tests and docs) under a **separate future Gate 1**. Do not retrofit new Region identity into historical immutable receipts or imply that the existing single-window implementation already supports it.

**Acceptance / Gate evidence:** First conduct a read-only design audit against manufacturer geometry and at least two representative, differently organized MCU families; document schemas and source authority. Then separately authorize Host-only positive/negative tests for multi-bank, disjoint regions, aliasing, protected/unsupported regions, boundary crossings, partial results, recovery and output integrity. Real hardware qualification is independent and must be marked NOT_RUN until measured. No WBS counts change without reconciliation.

**Dependency:** none. PR #1401 (merged) deliberately stayed scoped to a single Profile-declared Flash window.

### IC Electrical Programming Profile / Voltage Capability Database

**Status:** TODO / required before physical multi-IC programming qualification

**Layer:** Device Support / Programming Profile / Electrical Capability / Control Station / PPU hardware execution

**Reason:** The current Production ICPN catalog identifies exact commercial IC identities and programming backend routes, but it does not yet model the electrical conditions required to power and program the selected IC safely. A valid backend route is not sufficient evidence that the programmer may apply power to a physical target. Electrical operating limits and programming conditions must therefore become a first-class, evidence-backed part of the selected IC profile rather than a separate lookup table or operator memory.

Required data model:

- define an evidence-backed **Electrical Programming Profile** linked to the exact ICPN and/or an explicitly authorized equivalent device family/profile;
- model normal supply range separately from programming conditions:
  - `vdd_operating_min/max`;
  - `vdd_programming_min/max`;
  - recommended programming VDD where the manufacturer specifies one;
  - VPP requirement/range, including explicit `not_required` when authoritative;
  - I/O / debug-interface voltage requirements and level-shifter constraints;
  - required power-up / power-down sequencing;
  - reset-state requirements during power sequencing where specified;
  - per-target current limit / expected current envelope where authoritative and useful for protection;
  - any programming-specific voltage or timing exceptions;
- retain source authority, datasheet/programming-manual reference, revision, evidence location and verification status for every electrical profile;
- distinguish manufacturer absolute maximum ratings from valid operating/programming ranges; absolute maximum values must never be treated as programmable setpoints;
- never infer missing electrical values merely from another device sharing an OpenOCD target config.

Selected-IC Profile integration:

- when an operator selects an IC in the Control Station, the **same selected IC / Programming Profile view** must present its electrical requirements together with identity and backend information;
- do not force operators to consult a separate voltage database or separate configuration page;
- the selected IC profile should expose, at minimum:
  - exact ICPN / family / package;
  - Programming Backend and resolved target/profile;
  - operating VDD range;
  - permitted programming VDD range and recommended programming voltage;
  - VPP requirement;
  - debug/programming I/O voltage requirement;
  - power-sequencing requirement;
  - current-limit/protection requirement when defined;
  - evidence / verification status;
- clearly distinguish **IC operating range** from **the voltage Plasma will actually apply** to the selected Site;
- show an explicit unresolved/unsupported state when electrical evidence is incomplete instead of hiding missing values.

Execution and safety boundary:

- physical programming readiness must require both:
  1. a valid Programming Backend/Profile; and
  2. a verified Electrical Programming Profile compatible with the selected PPU/Site hardware capabilities;
- missing or conflicting electrical data must fail closed for automatic DUT power enable and physical programming;
- software-only catalog lookup, route research and control-plane diagnostics may remain available when electrical readiness is unresolved, but must not be reported as hardware-ready;
- the PPU must validate the requested Site voltage/current configuration against the selected IC electrical profile before enabling DUT power;
- future programmable power rails, level shifters and protection circuitry must expose capabilities in machine-readable form so compatibility can be evaluated rather than assumed;
- eight-Site operation must validate electrical compatibility per Site and must not assume all loaded ICs share identical voltage requirements unless the Job/Batch contract explicitly guarantees that condition.

UI / API contract:

- the backend API that resolves a selected IC must return the electrical profile and its evidence state together with the Programming Profile/backend resolution;
- Control Station must render this information in the selected-IC profile surface before execution;
- the UI must distinguish catalog/evidence values from the actual PPU/Site electrical configuration that will be applied;
- unresolved electrical readiness must be visible to the operator and must block physical execution rather than silently falling back to a default voltage.

Pilot evidence / model status (STM32F103C8T6):

- Selected IC Profile v1 now composes the frozen manufacturer baseline into the read-only
  IC Support resolver and `GET /api/devices/search` result without changing execution admission;
- IC Selector presents IC Information, Programming and PLASMA Compatibility as separate
  primary sections, with backend/runtime provenance moved to Advanced Evidence;
- missing operating/programming electrical facts fail profile resolution closed;
- exact ICPN Flash capacity is cross-checked against Catalog identity so the Blue Pill
  128-KiB OpenOCD board override cannot contaminate STM32F103C8T6's 64-KiB Device Profile;
- a manufacturer-only Device + Programming baseline is now frozen before backend inspection;
- operating VDD and memory map are owned by the Device Profile while programming VDD,
  interface behavior and Flash operations are owned by the Programming Profile;
- manufacturer-unknown SWD/JTAG clock limits remain explicitly unknown rather than being
  populated from backend defaults;
- the machine-readable manufacturer Flash sequence is compared only after freeze against
  the pinned OpenOCD implementation;
- the pilot comparison explicitly prevents the OpenOCD Blue Pill 128-KiB convenience
  override from changing the exact STM32F103C8T6 64-KiB Device Profile;
- this pilot proves the information-architecture method only; broad ST enrichment,
  PPU/Site capability matching and physical qualification remain open.

Programming Profile Information Architecture Review:

- before the physical-programming schema is finalized, perform a dedicated review of additional **software and hardware programming information** that should be presented with the selected IC;
- candidate information to evaluate includes, but is not limited to:
  - programming interface/protocol (SWD, JTAG, SWIM, SPI, UART, I2C or vendor-specific);
  - backend/provider and target/algorithm identity;
  - supported erase modes, program granularity and verify/readback behavior;
  - flash geometry, bank/page/sector organization and address ranges;
  - maximum/recommended programming/debug clock;
  - reset/connect-under-reset requirements;
  - option bytes, fuses, security/protection state and irreversible operations;
  - mass-erase restrictions and recovery semantics;
  - required adapter, socket, fixture or pin-routing constraints;
  - PPU/PL feature requirements and minimum hardware/bitstream capability;
  - per-operation timeout/retry constraints;
  - device identification/signature expectations;
  - known silicon/revision-specific programming exceptions;
- decide explicitly which information belongs to:
  1. the exact IC identity record;
  2. the Electrical Programming Profile;
  3. the Programming Profile / algorithm layer;
  4. the Programmer Backend capability;
  5. the PPU/PL/Site hardware capability;
  rather than duplicating the same fact across multiple layers;
- design the selected-IC UI as a composed profile sourced from these layers, not as one oversized flat CSV schema;
- review this information architecture with actual programming use cases before freezing field names or compatibility rules.

Architectural invariant:

> Selecting an IC must resolve one evidence-backed programming view that combines device identity, programming capability and electrical requirements, while keeping each fact owned by the correct data layer. A backend route alone is never sufficient evidence for physical-programming readiness.

Closure evidence must include schema/version contracts, authoritative source evidence, API resolution, Control Station presentation, PPU-side compatibility enforcement, fail-closed negative tests, and physical validation on representative devices before this capability is marked Current.

### Security Rollout and Identity Integration

**Status:** TODO / follow-up after PRs #167-#169

**Layer:** Security/control plane

**Reason:** The core remote-write authentication and authorization boundary is implemented and is no longer technical debt. Remaining work is production rollout and identity lifecycle integration around that boundary.

Required remaining work:

- complete the production threat model before exposing write APIs outside a trusted network;
- decide and document when secure Gateway deployment becomes the canonical production default while preserving standalone PPU operation and rollback;
- map Cloudflare Access / OIDC identities into the existing backend Principal / Permission / Facility-PPU-Site Scope model without bypassing backend authorization;
- add permission-aware disabled/hidden execution controls throughout PMode and EMode as operator guidance, while keeping the backend as the authority;
- add human credential rotation, revocation and session-lifecycle UX;
- define centralized multi-PPU identity management through Plasma Manager without making standalone PPU authorization depend on Manager availability.

### macOS Control Station Static Asset / Font Packaging 404

**Status:** TODO / observed during installed Control Station acceptance after PR #242

**Layer:** Control Station Web runtime / Common Release Format / macOS installer

**Reason:** Real installed-Control-Station browser acceptance observed `.woff2` and related static-asset requests returning HTTP 404 from `127.0.0.1:18000`. Managed routing itself passed: the Browser remained on the Manager-owned route and did not leak direct PPU Gateway traffic. This packaging/serving defect must therefore remain a separate deployment debt item rather than being misclassified as a routing failure.

Required work:

- capture the exact missing font/static-asset URLs and map each reference back to the generated Web build output;
- determine whether the loss occurs during Web build, standalone runtime assembly, Common Release Format packaging, macOS installer staging, or installed static-file serving;
- ensure every asset referenced by installed HTML/CSS/JS is present under the immutable installed runtime with the same hashed path/name expected by the browser;
- verify CJK/local font packaging explicitly, including `.woff2` files, rather than relying only on source-tree or development-server behavior;
- extend packaged-runtime and macOS installer acceptance to request referenced static assets and fail deterministically on unexpected 404 responses;
- add an installed-browser smoke assertion that no required `/assets/...` or font request returns 404 during normal page load;
- preserve the Single Routing Owner invariant while fixing asset serving: static-asset repair must not reintroduce Browser-owned PPU/Gateway routing or direct Gateway fallback.

Closure evidence must include a rebuilt/installed macOS package and real browser Network evidence showing required static/font assets load successfully without the previously observed 404 class.

## Deferred architecture evolution

### Manager Plan Lifecycle — Batch-shared preparation, lightweight Site execution

**Status:** TODO / PERFORMANCE OPTIMIZATION — owner recorded 2026-12-04 following PR #1638. This is a deferred design/measurement task, not approval for executable changes. Keep it separate from #1638.

**Observed baseline:** #1638 discovered that a global 16-entry pending Plan cache could evict valid plans during a 64-Site Batch (20 PASS / 44 BLOCKED); the corrected per-PPU bound and no-live-eviction policy achieved 64/64 PASS, 64 attempts and 64 receipts in host-only Mock CI. The optimized Mock process fleet completed this scenario in 19.805 s. These results do not establish that Plan object construction dominates latency or RAM, and are not physical HIL evidence. Source: [PR #1638](https://github.com/physicslu/plasma/pull/1638), [Full Stack Smoke](https://github.com/physicslu/plasma/actions/runs/47247718104/job/144755146364).

**SWPC operator baseline (2026-12-04):** Owner-provided Console log for Batch `3abfd28ade25ddfd9942ecfb2657cbdb`: 8 Mock PPUs x 8 Sites, STM32F103C8T6, 64 KiB, Erase/Program/Verify, one cycle per Site, 64 PASS / 0 FAIL, 64 attempts, 0 retries. Console START 10:38:46; Time Sync observation 10:38:54; earliest/latest Job ID embedded timestamps 10:38:57/10:39:16 (19 s span, second resolution); TERMINAL 10:39:19 (33 s START-to-TERMINAL observation). The 19 s span is not a measured dispatch latency, and the 33 s UI interval is not directly comparable to the 19.805 s CI Batch interval. Exact deployed SHA, server-side stage timings, actual execution overlap, CPU/RSS and physical HIL remain unverified by this log.

**Dispatch timing / concurrency follow-up (TODO):**

- Establish correlated Batch/PPU/Site/Run/Job/Attempt timestamps using monotonic elapsed durations within each process and validated clock alignment for cross-host comparisons; distinguish UI START/acceptance, shared Batch preparation, per-Site Plan/admission, Resource Activation/Reuse and Reservation, Manager dispatch queue/request/acceptance, PPU queue/Worker execution (Erase/Program/Verify), Receipt verification, Batch settlement and UI terminal delivery. Report the critical path and overlap rather than summing concurrent stage durations.
- Quantify actual queued, submitted/in-flight, admitted and executing Jobs separately (peak and time-weighted concurrency across the fleet and per PPU); measure per-Site dispatch delay, first-to-last Job creation/submission span, time to first execution, execution overlap and tail latency. Use existing telemetry first; Job ID timestamps and 64 PASS alone do not prove simultaneous execution or establish a Manager bottleneck.
- Repeat matched 1/8/32/64-Site measurements with fixed image/operations, documented host/source/configuration, same timing boundaries, cold/warm resource state and CPU/RSS observations. Establish baseline and identify the measured bottleneck before changing scheduling or Plan lifecycle; compare equivalent receipts, no missing/duplicate Jobs, safe terminal states and preserved admission/recovery semantics. The shared Manager path must benefit Mock and physical PPUs without treating Mock evidence as physical qualification; physical measurement requires separate authorization.


**Existing architecture:** `BatchPreparation` already shares immutable request/Image/Route/Resource preparation across Site lanes, with PPU-wide Resource Activation/Reuse and Reservation. A Site attempt still constructs a distinct Plan and Start/Run/Job Binding. Do not reimplement Batch preparation or duplicate firmware content. Review `plasma_manager/programming.py` and `programming_batch.py` against the existing [Unified Scheduler contract](../architecture/unified-8site-scheduler-repeat-work-order-v1.md).

**Future design:** measure Plan construction, repeated metadata serialization, route fingerprints, PPU status/readiness queries, journal writes and cache retention before proposing a minimal lightweight per-attempt Execution Descriptor referencing the immutable Batch preparation and PPU resource/session identity. Consider internal canonical dispatch that avoids redundant intermediate Plan cache entries where justified; retain existing public Plan/Start consumers until a separately approved migration is demonstrated. Do not introduce a second scheduler, relax cache limits, or assume different Sites have identical admission/readiness/safety state.

**Preserve:** exact ICPN/Image/Profile/Resource identity, PPU-wide Active Set and Reservation fencing, Site-specific ownership/admission, unique Job/Cycle/Attempt and binding, one-time Start, TTL/invalidation, Stop/Retry and SAFE_OFF evidence, durable journal/recovery, no blind resend after UNKNOWN, and independently verified Receipts. Same Batch means same programming content, not interchangeable execution authority.

**Acceptance:** compare exact-baseline 1/8/32/64 Sites with repeat and retry; measure CPU, RSS/retention, Plan/Admission latency, PPU request counts and Batch throughput (p50/p95 where sample size supports it). Exercise concurrent disjoint PPUs, stale route/resource/lease, denied Site, failed close, cancellation, restart/UNKNOWN, duplicate Start and capacity limits. Require equivalent outcomes/receipts and measured net benefit before implementation closure. Separate Gate 1 for implementation; Gate 2 for merge. No deployment, physical HIL or WBS count changes authorized by this TODO.


### Path 2 Operation Transport Naming / Receipt Compatibility Cleanup

**Status:** TODO / deferred; no runtime code or receipt schema changes in this documentation PR.

**Current finding:** `scripts/plasma_development_stage_transport.py` still exposes `execute(stage, source_sha, project=None)`, `STAGE_NAME` and historical `PLASMA_PATH2_STAGE=` / `stage` receipt vocabulary. The active direct path already calls `execute_operation(operation, source_sha)`; these old names are **not** authorization to reintroduce Stage/Profile admission.

**Follow-up:** Inventory callers and tests, then consider a minimal operation-oriented naming/receipt migration with a compatibility strategy. Preserve SSH/sudo identity, the governance B1/B2/B3 blocking checks ([glossary](../glossary.md#b1b2b3)), current hardware receipts and Issue #1168 acceptance. Do not rename protocol fields or transport functions without verifying all consumers and installed-Z2 compatibility.

### Path 2 Legacy Project Argument Retirement

**Status:** TODO / deferred; caller inventory and regression tests required before code deletion.

**Current finding:** `execute(stage, source_sha, project=None)` still has a legacy explicit `project` branch that formats a three-argument remote command. The installed two-argument Root Entry accepts only `operation + source_sha`, so this legacy branch is not a supported live Path 2 Root contract.

**Follow-up:** Locate all reachable callers and test dependencies, delete the unused three-argument branch only after proving no active path depends on it, and retain negative tests for project/profile injection and source-SHA binding. No new Root entrypoint or hardware grant.

### Root Entry / Root Implementation Documentation and Historical-Path Audit

**Status:** TODO / follow-up across remaining documentation and archived interfaces; the current contract/index corrections are included in this draft PR but are not a whole-repository audit.

**Current finding:** `scripts/z2/plasma-path2-root-entry` executes `pl.hil.fpga_image_root`, while older documents still describe the retired (deleted) `pl.hil.path2_f1b_minimal_stage` or legacy Stage Transport as the active Root handler. Root Entry (Bash validation) and Root Implementation (Python operation execution) are distinct components of **one** protected execution chain, not two interchangeable Root executors.

**Follow-up:** Audit remaining operator instructions, archived deployment handoffs, inbound links, code comments and tests. Correct current claims; explicitly mark historical snapshots rather than rewriting forensic evidence. Never infer that new FPGA Images, programmer IPs or DUT flashing are qualified from F1-B Root operation receipts.


### F1-B Legacy Retirement — P1, after Path 2 Main Cutover

**Status:** DONE except one deferred item (2026-11-02). Layer 1 (PR #1257) runtime retired: `pl/hil/f1b.py`, `f1b_owner_once.py`, `path2_f1b_minimal_stage.py`, `path2_f1b_dev_risk.py`, `path2_z2_target_guard.py`, `approved-fpga-image.json`, `scripts/plasma-z2-smoke.sh`, `scripts/z2/plasma-z2-ssh-smoke-target.sh`, their tests, and the stale `plasma-path2-f1b-root-entry` CI path filter. Layer 2 (Vivado build cleanup PR) retired: `pl/projects/z2-fixed-unified-site1/`, `ppu-fixed-site1-f1-host.yml`, the `f1b-path3-codex-vivado-build` task and `run_licensed_f1b_task`, the path3 F1-B pipeline in `plasma_vivado_host_build.py` (`preflight`, `_run_pipeline`, `diagnostics_type`, `license_snapshot`), `plasma_path2_runtime_integration.py`, `plasma_path2_build_qualification.py`, `plasma_path2_held_provider.py`, `plasma_path2_bin_provenance.py` and their tests. **Deferred (needs a Gate 1 that includes Z2 protected-Root reinstall):** the receipt-compatibility string `"project": "pl/projects/z2-fixed-unified-site1"` emitted by `pl/hil/fpga_image_root.py` and defaulted by `scripts/plasma_development_stage_transport.py`; it names no file and selects nothing. **DONE (owner decision 2026-11-02):** `scripts/plasma_fpga_build_diagnostics.py`, which had no production caller after layer 2, was deleted. No hardware changes authorized by this entry.

**Layer:** Z2 Path 2/3 FPGA Provider / generic runtime boundaries / engineering dispatch / CI and documentation.

**Prerequisite (P0):** The main-based Path 2 two-argument cutover was merged in PR #1167 and its bounded real-Z2 Download/Test/Restore acceptance was recorded in Issue #1168. Before retiring historical F1-B components, independently verify active callers, protected source closure, FPGA lock/ownership and Golden recovery compatibility. That F1-B acceptance does **not** qualify another Programmer IP or Blue Pill Flash. Do not change installed Z2 source or trigger FPGA/DUT operations as part of this TODO update.

**P1 retirement and decoupling scope:**

- Inventory live imports/callers, fixed Work Orders, workflow path filters, tests, and protected-source dependencies before deleting or moving any F1-B file.
- ~~Retain the F1-B project Provider and safety guards~~ — **DONE/RETIRED** 2026-11-02 by owner Gate 1; the ABI v5 Root chain is the qualified reference. Immutable historical execution/recovery evidence is retained.
- **DONE (layer 2):** F1-B coupling removed from generic build/dispatch/runtime interfaces; `run_generic` with per-project `host-build.json` is the only host build engine.
- **DONE (layer 2):** archival F1-B Build/Provenance/Provider helpers deleted after proving no production caller (only their own tests imported them). `scripts/plasma_path2_persistent_lease.py` is generic and retained.
- **DONE:** stale `scripts/z2/plasma-path2-f1b-root-entry` CI path filters removed; CI keeps covering `scripts/z2/plasma-path2-root-entry`. Correct documentation still describing the merged Generic Root Entry as Draft or its completed pre-merge Z2 installation/HIL as NOT_RUN; preserve historical snapshots explicitly marked historical.

**Closure evidence:** dependency/call-site inventory; minimal reviewable refactor; relevant positive and negative Host/CI tests; no regression of project/source-SHA admission, Root Entry allowlists, FPGA lock/AXI safety, or protected Restore; current post-cutover Path 2 and existing Path 3 acceptance unaffected. Real Z2 requalification is required only if the change affects the installed protected runtime or hardware behavior and must be separately in-scope under Gate 1. Keep historical F1-B evidence and existing safeguards; no cleanup-by-filename.


### Mock Runtime Core Convergence

**Status:** TODO / medium-term architecture cleanup; no immediate runtime merge required

**Layer:** Mock Runtime / deployment profiles / test infrastructure

**Reason:** Plasma currently has two useful Mock deployment shapes with different verification purposes: the Render `render-demo-ppu` fixture models one managed PPU with eight Sites for `Console/BFF -> Manager -> Gateway -> Protocol Server` acceptance, while PMode and EMode use the Python-owned Engineering Mock topology with eight Facilities, 32 PPUs and 160 Sites for multi-PPU workflow and Batch simulation. Keeping both deployment profiles is intentional. The debt is not that two profiles exist; the risk is allowing their E/P/V/R execution semantics, Mock Flash behavior, timing/error injection, Job/Site state transitions, retry or cancellation rules to evolve independently and drift.

Required work:

- preserve a single-PPU managed-path deployment profile for Render/public-demo smoke and programming acceptance;
- preserve the factory-scale Engineering Mock topology profile for PMode/EMode multi-PPU and Batch scenarios;
- inventory duplicated or divergent Mock execution behavior across both profiles, including E/P/V/R, timing, error injection, Mock Flash, Job/Site state, retry, cancellation and readback semantics;
- converge duplicated behavior onto one shared Mock Execution Core where practical instead of forcing both deployment profiles into one runtime shape;
- keep topology construction and deployment adapters separate so single-PPU acceptance does not become coupled to the 32-PPU/160-Site factory topology;
- keep Manager as routing/management infrastructure rather than making it the Mock execution owner;
- add parity tests that prove equivalent operation/state/retry/cancellation semantics for both deployment profiles where they intentionally overlap;
- document any intentionally different behavior explicitly instead of relying on fixture-specific implementation accidents;
- consider renaming `render-demo-ppu` to a clearer managed-smoke/deployment-fixture identity only if that can be done without creating unnecessary deployment churn.

Architectural invariant:

> Plasma may have multiple Mock deployment profiles, but equivalent Mock execution semantics should have one implementation owner. Deployment shape is configuration; E/P/V/R behavior must not fork silently.

Closure evidence must show that the single-PPU managed acceptance profile and the factory-scale 32-PPU/160-Site profile still serve their separate purposes while shared execution semantics are implemented once or guarded by deterministic parity tests.

### Plasma Hardware API / OpenOCD Adapter Productization

**Status:** TODO / post-PoC architecture evolution

**Layer:** Device Support / Programmer Backend / PPU hardware execution

**Reason:** The current PoC should continue using PYNQ + Python because it maximizes learning velocity for `PS -> PL -> Site -> real IC`. After the PoC proves the end-to-end programming path, the product architecture should decouple Python Device Support and replaceable Programmer Backends from board-specific PL access. The approved direction is documented in [Device Support / Hardware Execution / OpenOCD Architecture](../architecture/device-support-hardware-openocd.md) and must remain a Plan until production implementation and hardware evidence exist.

Required work:

- keep Device Support, parsers, Device Profiles, Programming Plans and Image handling in Python so new IC support remains data/rule driven rather than C-code driven;
- define a semantic Plasma Hardware API that exposes operations such as Site power/reset, SWD/JTAG transactions, program start/cancel and status without exposing raw register addresses to Programming Logic;
- evaluate a stable `libplasma_hw.so` boundary after PoC, with Python calling it through an approved binding only where C is justified;
- use UIO as the user-space hardware resource boundary, MMIO for control/status register access, IRQ for events and DMA for Programming Image bulk transfer;
- keep raw `/dev/mem` and per-register implementation details out of the production application contract;
- design a custom OpenOCD Plasma adapter that calls the Plasma Hardware API while preserving OpenOCD as a replaceable Programmer Backend;
- avoid per-bit OpenOCD/Python MMIO bit-banging; send high-level SWD/JTAG transactions to PL protocol engines so deterministic timing and multi-Site parallelism remain in hardware;
- keep OpenOCD target/flash-algorithm knowledge separate from Plasma hardware execution so a future Plasma-native or vendor backend can use the same Hardware API;
- after PYNQ is removed from the production hardware path, make Plasma own its Python runtime version instead of coupling application Python to the PYNQ image;
- evaluate Linux FPGA Manager for production bitstream loading and remove any production dependency on Jupyter;
- add native Z2 acceptance for UIO/MMIO/IRQ/DMA behavior, memory/resource stability, PS-to-PL execution, Site I/O and real IC programming before declaring this architecture Current.

Architectural invariant:

> Device knowledge and programming orchestration remain high-level and replaceable; the Hardware API describes Plasma hardware capabilities rather than raw registers, and PL owns deterministic protocol execution.

### Z2 AXI Control/Data Plane / DMA Architecture Assessment

**Status:** TODO / deferred until Path 2 real F1-B Provider and independent cross-trigger HIL pass; no immediate RTL or driver change

**Layer:** Zynq-7000 PS/PL Hardware API / FPGA PL / firmware transfer performance / eight-Site programming

**Reason:** PYNQ-Z2 can implement AXI4-Lite register control, memory-mapped AXI4 data movement and AXI4-Stream transfers within PL, but availability is not evidence that DMA is necessary for PLASMA. Zynq-7000 PS GP/HP interfaces have AXI3-specific details; any PL AXI4/AXI4-Stream design must select a compatible Interconnect/Protocol Converter and DMA/FIFO data path rather than assuming PS directly exposes an AXI4-Stream port. Eight simultaneous Sites alone does not prove bulk-transfer bottlenecks.

Required follow-up, **after current PR #1082 Gate 1**:

- preserve the existing AXI4-Lite control/status/identity register ABI and shared Linux MMIO Hardware API rather than rebuilding the current F1-B Provider;
- measure actual PS-to-PL transfer time, CPU consumption, buffer usage, throughput and Site fairness under representative firmware/image sizes and 1/2/8 concurrent Sites; distinguish SWD/JTAG protocol wait time and DUT Flash programming bottlenecks from PS/PL data-copy cost;
- compare (A) bounded MMIO register/FIFO writes, (B) an AXI DMA memory-mapped path using Zynq HP/DDR access and (C) AXI4-Stream plus a PL-side FIFO/dispatcher; record coherency, cache maintenance, buffer ownership and IRQ/completion semantics;
- separately assess AXI3 PS-side compatibility, AXI4/AXI4-Lite IP choices, AXI4-Stream's addressless data-flow model and Xilinx AXI Interconnect/Protocol Converter boundaries;
- specify stop/quiesce/restore behavior for every DMA/Stream Master **before** FPGA Manager reconfiguration; a DMA engine and a generic UIO driver do not establish AXI idleness or isolation;
- require an evidence-backed latency/throughput threshold and end-to-end eight-Site HIL before adopting DMA. Defer implementation if simple MMIO/FIFO meets the measured throughput goal;
- reflect the selected design in the common Linux-to-PL Hardware API, Site safety/ownership contract, RTL tests and operator recovery procedure. No Production hardware readiness follows from Host-only benchmarks.

**Current scope exclusion:** This is a backlog design/performance decision. Do not add AXI DMA, modify PL bitstream, or dispatch hardware work as part of PR #1082's current Real Provider Gate 1. Existing F1-B Build and one-shot HIL evidence may be reused if exact hashes and environment bindings still match.

### Split Programming Image Data Plane

**Status:** TODO / future architecture optimization

**Layer:** Control plane / Programming data plane

**Reason:** Managed Mode currently sends Programming Asset/Image traffic through the same `Control Console -> BFF -> Manager -> PPU Gateway` routing ownership as Programming commands. This deliberately favors one trustworthy production route over premature data-plane separation. A direct or otherwise separate Image data channel should be introduced only when measured fleet bandwidth, concurrency, latency, memory pressure or reliability shows that Manager relay is a material bottleneck.

Required work before any split data plane may become canonical:

- measure Manager CPU, RAM, network utilization, Image throughput, concurrent PPU transfers, command latency and failure behavior at intended fleet scale;
- define an explicit Image data-channel contract that does not let the caller choose an arbitrary PPU URL;
- keep Manager authoritative for managed PPU identity/routing policy even if the Image bytes no longer transit Manager;
- preserve PPU identity binding, authorization, auditability, bounded transfer semantics and fail-closed behavior;
- preserve source Asset SHA-256, PPU cache identity and the Job/Batch reference to the exact Asset/Image consumed by execution;
- define retry, resume, cache, timeout and partial-transfer recovery semantics before deployment;
- prove that control commands such as status/cancel retain predictable latency while Image transfers are active.

### Loopback Coverage for a Split Image Data Plane

**Status:** TODO / mandatory companion to any future split Image data plane

**Layer:** Diagnostics / Programming data plane

**Reason:** If Programming later uses separate Control and Image data paths, a Control Path Loopback PASS alone no longer proves that the Programming Image route is healthy. Diagnostics must cover every production path that Programming depends on; otherwise Plasma could again report diagnostic PASS while Programming fails on an untested transport boundary.

Required work:

- add an Image Path diagnostic that uses the real production Programming Asset upload/cache API rather than a diagnostic-only upload route;
- verify `Console -> production Image data channel -> PPU Asset Service/Cache` with byte count, content integrity and SHA-256 evidence;
- verify that the uploaded/cached Asset identity is the same `asset_sha256` referenced by the Job or Batch that consumes it;
- preserve production authentication, PPU identity binding, timeout, retry, cache and error behavior during the diagnostic;
- report Control Path and Image Data Path evidence separately so a shallow PASS cannot be presented as complete Programming readiness;
- define complete Programming-path readiness as requiring all production-path evidence that the selected operation depends on.

Architectural invariant:

> If Programming is split into a Control Path and an Image Data Path, diagnostics must cover both production paths. Plasma must never claim complete Programming Route PASS from a Control Path Loopback alone.

## Deferred product capability

### Versioned Programming Qualification history (Owner deferred 2026-11-30)

**Status:** TODO — design and implementation deferred until the Registry identity and Catalog revision display corrections are complete. Coordinate with ADR-0011; do not overwrite historical qualifications or infer equivalence from a version string.

- Append qualification records per exact Manufacturer/ICPN and exact tested Provider version/source/Engine ID/binary digest, Programming Profile revision, PPU HW/Runtime, FPGA image, Site/Adapter/Socket hardware revision and pin-map revision as applicable. Socket part/revision and Adapter revision are independent qualification identities, not a single global PASS flag.
- Preserve historical PASS/FAIL/NOT_RUN, tested operations, date, scope and configuration-specific evidence; an untested replacement never inherits a PASS automatically. Explicitly reviewed compatibility rules may reuse unaffected evidence without granting execution.
- Keep Engineering evidence immutable and separate from the Product SQLite projection. Design the common provider-neutral model, per-record packet provenance, compatibility and admission contracts before any schema evolution. Preserve existing L2/L3 evidence, and require current selected Engine/configuration match for any new qualification claim. No migration or implementation authorized by this TODO.


### Factory Log / Engineering Job Log — six-category classification and operator audit

**Status:** TODO / owner requested 2026-11-16; documentation only, implementation NOT_RUN. **Priority:** after Engineering Repeat/burn-in functionality, unless a measured logging defect blocks Repeat HIL.

**Scope:** Reuse the existing shared PMode/EMode Operator Log UI and Manager/PPU event sources. Current `production-log-panel.tsx` infers categories from message prefixes and sends unmatched `[RUN]`, `[SITE]`, `[STEPS]`, `[RECEIPT]`, `[EVIDENCE]` to `SYS` (the main PMode producer of such lines is `factory-console-v2.tsx`; EMode already passes explicit categories); `USR` does not record normal operator commands.

Required event ownership:

- **USR:** operator IC/Image/Bundle/Site selection, E/P/V configuration, Retry/Stop/Repeat changes, Production Set commit, START/ABORT requests and log clearing. Skip cosmetic UI activity. A click records intent, never evidence that Manager accepted it.
- **NET:** Manager/Gateway/PPU connectivity, transport/observation timeout and reconnection.
- **PPU:** genuine per-Site/PPU execution, admission, hardware, fault, SAFE_OFF and sealed state based on observed evidence.
- **DAT:** Image/Bundle/Job Binding/Resource hashes and verified Readback/Receipt metadata, excluding sensitive content and firmware bytes.
- **BAT:** Manager Start/Batch acceptance, Site scheduling/Retry/Stop, terminal outcomes and unit/cycle counters.
- **SYS:** actual service/application/configuration lifecycle and system errors, not arbitrary unrecognized programming events.

Implementation principles and acceptance:

- Prefer a small structured `category` + stable `event_code` + severity/time/source/identity contract at the producer over `startsWith()` inference; correlate authoritative Manager/PPU evidence with Start/Batch/Run/Job/PPU/Site IDs. Keep one shared PMode/EMode component and no second Logger.
- Distinguish browser operator intent from Manager acceptance and PPU observed result. Deduplicate polling/reload events, preserve independent concurrent Site logs, and never turn UNKNOWN or unverified SAFE_OFF into PASS.
- Phase A: fix existing category producers, ordering, filters, download and browser log boundedness with unit and Playwright positive/negative tests covering all six categories and two-Site concurrency.
- Phase B: separately qualify the transport already specified in [web-product-modes.md §6](../architecture/web-product-modes.md#6-factory-log-contract-and-current-boundary) (PPU `JobEventLogger` → bounded read-only Gateway API → Manager → retention/search/export); do not restate it here. Current browser `Download .log` is not the full production audit ledger.
- Log clearing must not erase authoritative audit proof. Do not invent authenticated user IDs in Local Owner Mode or log secrets, raw images or arbitrary filesystem paths.
- Closure requires six categories with real producers, tested USR actions, no incorrect SYS fallback for programming evidence, EMode/PMode parity and stable identity correlation; production traceability claims require Phase B acceptance.


### Control Station Product Version / Build Identity Visibility

**Status:** TODO / product traceability follow-up

**Layer:** Control Station / release identity / operator diagnostics

**Reason:** The global header currently shows the canonical Plasma Product Version (for example `v0.2.1`) but does not identify the exact deployed build. Product Version is intentionally stable across ordinary PR merges, so using it alone makes it difficult to distinguish which commit/release is actually running on `plasma-demo`, `plasma.open4th.com`, or an installed Control Station.

Required work:

- keep `release/product.json` as the canonical Product Version source; do not bump Product Version for every merged PR;
- expose the deployed Build/Release identity separately from Product Version, preferably using the existing `<product_version>-<12-char git sha>` release identity where available;
- show a compact short Git SHA or equivalent build identifier in the global header without overloading the Product Version label;
- make the full Product Version, full Git SHA and/or full release identity available through hover/tooltip or an equivalent low-noise detail surface;
- source build identity from immutable release/build metadata rather than a manually maintained UI constant;
- keep development/demo builds explicit when no immutable product release artifact exists;
- add tests proving that Product Version and Build/Release identity remain distinct and that packaged/installed Control Station builds expose the exact build they contain;
- verify the behavior consistently across Render `plasma-demo`, `plasma.open4th.com`, Windows/macOS/Linux Control Station packages, and future production deployments.

Architectural invariant:

> Product Version expresses the released product line; Build/Release identity expresses the exact deployed revision. A PR merge alone must not imply a Product Version bump.

### UI Configuration Profiles — Save / Load

**Status:** TODO / future product capability

**Layer:** Control Station / Settings / configuration management

**Reason:** Plasma Settings will grow beyond one-off browser controls. Operators and engineers need a deterministic way to save a known-good configuration and later restore it without manually re-entering every field. This must be implemented as configuration management, not as an unversioned localStorage dump.

Required work:

- define which settings are profile-owned versus runtime/session-owned, PPU-owned, Manager-owned or security-sensitive;
- provide Settings UI actions to save a named configuration profile and load/activate an existing profile;
- define a versioned profile schema with validation, defaults and forward migration rules;
- preserve configuration ownership boundaries so loading a UI profile cannot bypass Manager routing, backend authorization or PPU-specific constraints;
- exclude secrets and credentials from portable profile data unless a separate approved secure-secret contract exists;
- define profile scope explicitly, including whether a profile is Control-Station-local, user-specific, Facility-specific, PPU-specific or portable;
- provide deterministic import/export only after schema/version/validation semantics are defined;
- show the active profile, unsaved changes and load/save failures clearly in the UI;
- add backend or durable local persistence based on the final ownership decision rather than treating browser localStorage as the canonical store;
- add tests for save/load round-trip, invalid or stale profile rejection, schema migration, partial failure and Managed/Standalone routing invariants.

### Console User Bundle Import and Visual Bundle Builder (OFE-3 / OFE-4)

**Status:** TODO / future product capability, carried over from the closed OPF Frontend post-LOM plan (PR #1377 §4.3–§4.4)

**Layer:** Control Station Console / Manager / OPF Bundle v3

**Reason:** The normal flow is now IC + Firmware + Start through Unified Programming and `plasmactl program`. Engineering users still have no Console route to bring their own complete Bundle or to assemble one. Today the Console B1/B2/B3 deployment page accepts a ready-made Bundle file, but nothing previews its contents, and Bundles are built only with repository scripts (`scripts/bluepill_bundle_v3_firmware_build.py`, `scripts/opf_platform_bundle_v3_build.py`).

Required work:

- OFE-3, user Bundle import: in the advanced Console, accept an externally built canonical `plasma.ppu.bundle.v3` ZIP. Before any install or activation, show its Packages, dependencies, Target Platform, declared capabilities and any executable/FPGA content. Keep Install, Activate and Flash as separate explicit actions.
- OFE-4, visual Bundle Builder: add, import and link Package files (Provider, Profile, Driver, FPGA, Firmware), show the package graph, then Validate → Build → Export/Download → (authorized) Deploy. Building or importing must never activate an FPGA image or start a Job by itself.
- Reuse the existing `plasma_opf.bundle_v3` writer and the existing Manager/PPU verifiers. Add no second Bundle format, ZIP writer or privileged bypass.
- An accepted upload is not B2 admission, B3 activation, Job admission or a physical Flash PASS. Experimental results never promote L2/L3 qualification.

### Built-in Mock PPU — Control Station Product Capability

**Status:** Linux M1–M3 IMPLEMENTED under owner Gate 1 (2026-11-28, D1–D7) on branch `agent/builtin-mock-ppu-20261128` (Draft PR, awaiting Gate 2; not deployed). **M4 Windows/macOS: DEFERRED** (separate future scope, below).

**Decision:** The Mock PPU is a built-in PLASMA product capability, installed with the Control Station Installer and started by default. It is not only a CI test tool.

**Architecture constraints (apply now to any change that touches Mock):**

- Keep the Mock PPU Runtime, Mock Driver, Mock Settings and Virtual Flash independently packageable.
- Mock and Physical PPUs share the one Unified Manager Programming Engine (Batch Coordinator, Admission, Job Binding, Resource Reservation). No Mock-only Batch engine, Scheduler or Manager.
- The Mock PPU must run without a Git worktree, Playwright or a CI fixture.
- Do not integrate the Mock Driver directly into the Manager Scheduler; the Manager reaches a Mock PPU through the same PPU boundary as a Physical PPU.
- Isolate Mock and Physical PPUs in device identity, execution resources and production statistics.

**Implemented (Linux, M1–M3):**

- M1 — product launcher `python -m plasma_server.mock_ppu serve` (Runtime + real PPU Bootstrap + real Gateway, stable device root, Manager registry/commission/ticket enrollment); `ppu-bootstrap-service.py` CLI takes the device paths/sockets, and `--mock-enrollment-ticket-file` arms one Engineering ticket only while UNENROLLED and only when the 0600 package target is `platform: mock`. `scripts/mock-cd.py` and `mock-cd-browser-stack.py` run the product launcher; the fixture-only Bootstrap/provisioning code is deleted.
- M2 — the Manager binds each enrolled PPU's class (`mock` / `physical` / `unknown`) from its MACed Bootstrap status (`target`), refuses Mock/non-Mock mixed Batches (`409 mixed_mock_physical_batch`) before the start is consumed, resolves Mock Routes only for Mock Batches (`data/opf/programming-routes/mock-site-simulated.json`), records `ppu_class` on Batches and Cycle History, and labels Fleet and Console statistics `MOCK`. Historical/unproven records read `unknown` (never Mock).
- M3 — `plasmactl install|deploy local-control-station` ships the PPU control plane in the release and manages `plasma-mock-ppu.service` (default on; `--no-mock-ppu` / `--mock-ppu`).

**M4 — Windows / macOS Control Station (DEFERRED; concrete platform dependencies):**

| Dependency | Where | Linux mechanism | macOS gap | Windows gap |
| --- | --- | --- | --- | --- |
| Runtime control socket peer identity | `plasma_server/runtime_control.py` (Bootstrap B3 Job-admission lease) | AF_UNIX + `SO_PEERCRED` | needs `LOCAL_PEERCRED`/`getpeereid` | AF_UNIX has no peer credentials; needs a named pipe with client identity or ACL |
| G13 controller admission socket | `scripts/ppu_controller.py` `AdmissionServer` | AF_UNIX, socket file mode 0600/0660 | POSIX perms work; verify path length (104 bytes) | needs ACL-protected named pipe or AF_UNIX + DACL |
| Bootstrap / controller state locks | `ppu-bootstrap-service.py`, `ppu_controller.py` (`fcntl.flock`) | `fcntl` | available | no `fcntl`; needs `msvcrt.locking`/LockFileEx |
| Per-PPU loopback host (Bootstrap fixed at `<host>:18081`) | `plasma_server/mock_ppu.py` (dedicated `127.0.80.1`) | all of 127/8 on `lo` | only 127.0.0.1 unless `lo0` aliases are configured | 127/8 works; firewall prompts possible |
| Process group supervision | `mock_ppu.Stack` (`start_new_session`, `killpg`) | POSIX sessions | POSIX | needs Job Objects / `CREATE_NEW_PROCESS_GROUP` |
| Device root symlinks / `O_NOFOLLOW` | `mock_ppu.provision`, Bootstrap product root `current` | symlinks | symlinks | symlink privilege; `O_NOFOLLOW` absent |
| Service lifecycle | installer | user systemd unit | launchd agent | SCM service |

Do not weaken Linux peer authentication or G13 to fit another platform; M4 needs each platform's own peer authentication behind a separate Gate 1.

### Real Provider and Physical IC Quantity Handoff

**Status:** TODO / deferred from the current 1-4 technical-debt sequence

**Layer:** Production execution

**Reason:** Current `Repeat` produces IC quantity semantics only in Mock. Repeating operations against one physically loaded target is not proof that multiple ICs were processed.

Required work:

- implement an approved authenticated real-PPU execution provider;
- introduce explicit operator/MES planned quantity and next-device handoff/acknowledgement;
- bind PASS/FAIL to one physical IC identity or traceable presentation event;
- preserve `PROCESSED IC = PASS + FAIL` and exclude infrastructure ERROR;
- validate sockets, hardware, Z2/FPGA path and real target separately from Mock.

## Low Priority — Development Observability

### Path 3 Per-response Token Attribution

**Status:** TODO / LOW PRIORITY; **not** a blocker for current PLASMA IC programming or the completed Repo-first optimization.

**Evidence:** [Path 3 Token Optimization RCA Closure](plasma-path3-token-optimization-rca-closure-2026-10-23.md).

**Specific gap:** Current `codex exec --json` receipt reports the complete Turn-level Input/Cached/Output totals, but not trustworthy per-model-Response usage counts, effective Model/Reasoning Effort, actual `AGENTS.md` loaded tokens, or attribution by tool-event and context source. Never infer response count from `item.completed`, fabricate Prompt Cache pricing, or read raw private Session/Prompt to force an estimate.

**Trigger / bounded acceptance:** Reopen only if real engineering tasks show renewed abnormal token consumption or the CLI offers a supported, non-sensitive telemetry surface. Prefer the existing Dispatcher and sanitized numeric receipts. A future separately approved Gate 1 must specify what can be measured, redaction, focused Host-only tests, and no additional SWPC, hardware or Runner access by default.

## Resolved presentation debt

### PMode / EMode Design System Convergence

Resolved by the shared Operator UI convergence work completed through PRs #170-#178 and the final repository audit performed after PR #179.

The current design-system boundary is:

```text
same operational concept
    -> shared component / presentation owner

mode-specific operational responsibility
    -> mode-specific information architecture / diagnostics
```

Shared-equivalent surfaces now have explicit common ownership:

- Programming Job uses the same `ProgrammingJobPanel` component in PMode and EMode, with `operator-ui/programming-job-controls.css` as the shared presentation owner;
- first-level Operator Panel Header / Title / Meta / Collapse presentation is owned by shared `operator-ui/operator-panel.css` primitives;
- Batch Summary and PASS / FAIL / YIELD presentation use shared `operator-ui` ownership and semantic theme tokens;
- Engineering Gateway and Mock Settings use the shared Settings UI primitives rather than independent page-local control systems;
- operator density contracts define shared panel, field, checkbox, action and status sizing for equivalent operator surfaces;
- source, browser parity and visual-regression contracts prevent equivalent PMode / EMode presentation ownership from silently splitting again.

The final audit also confirms that the remaining differences are intentional workflow boundaries rather than unresolved convergence debt:

- PMode keeps LED-first Site cards for production/operator visibility;
- EMode keeps the diagnostic Site table for engineering diagnosis;
- EMode Gateway, Facility/PPU targeting, engineering warnings and Site-selection controls remain Engineering-specific because PMode does not expose equivalent diagnostic controls;
- Engineering navigation and page composition remain mode-specific and are not required to mirror the PMode information architecture.

Therefore the convergence target is complete: Plasma has one shared design system for equivalent concepts without forcing PMode and EMode into one layout. Future presentation duplication should be tracked as a new, concrete ownership defect rather than reopening this broad convergence debt.

Relevant guardrails include:

- `software/web/tests/programming-job-control-design-system-contract.test.mjs`;
- `software/web/tests/engineering-programming-css-ownership-contract.test.mjs`;
- `software/web/tests/settings-ui-design-system-contract.test.mjs`;
- `software/web/e2e/tests/operator-panel-header-parity.spec.ts`;
- `software/web/e2e/tests/programming-job-real-stack-parity.spec.ts`.

## Resolved architecture debt

### OpenOCD Control-Plane Qualification

Resolved on main by the ARMv7 QEMU / Browser Runtime qualification sequence culminating in commit `50816ada8450d7a347be02be7c2333e4ef228a7e` and workflow run `38199283003` (Browser Runtime run #120, successful attempt 2).

Closure evidence now proves:

- the production routing chain reaches the real Plasma-owned ARMv7 OpenOCD runtime through Console / BFF / Manager / PPU Gateway / PS Runtime;
- the qualified OpenOCD `0.12.0` runtime is restored from the portable v2 cache and re-verified before use;
- the canonical ARMv7 Z2 PS kit is built and deployed through the managed runtime path;
- the live OpenOCD control plane reports `result=PASS`, `execution_capability=openocd-control-plane-only`, and `hardware_runtime_ready=false`;
- all eight managed Site diagnostics pass through the Browser / Render / SWPC QEMU route;
- direct ARMv7 eight-worker isolation and failed-Site restart evidence passes;
- the live evidence artifact `z2like-demo-browser-runtime-live-50816ada8450d7a347be02be7c2333e4ef228a7e` was uploaded successfully.

This closes the software OpenOCD control-plane milestone only. It does **not** claim physical SWD/JTAG, FPGA/PL transport, target power/reset, target detection, flash programming, physical PYNQ-Z2, or real-IC readiness.

### Dual Manager Lifecycle Ownership / State Drift

Resolved by the fixed read-only SWPC-local maintenance registry plus the post-merge Browser Runtime live qualification on commit `50816ada8450d7a347be02be7c2333e4ef228a7e`, workflow run `38199283003`.

The live acceptance contract fails unless the local maintenance Manager reports:

- `storage=config`;
- `mutable=false`;
- exactly one canonical `z2like-qemu` connection bound to the expected QEMU endpoint;
- `programming_registration_owner=public-production-control-plane`.

The same live run also proved runtime deployment, return to commissioned state, verified pairing while commissioned, and the managed OpenOCD control-plane path without requiring synchronization of a second mutable Programming Registration lifecycle.

Architectural invariant:

> Programming Registration has one authoritative owner in the public production control plane. The SWPC-local maintenance Manager owns only a fixed read-only connection registry and Platform maintenance access.

### Remote Write Authentication and Authorization

Resolved by the security boundary and integration work merged in PRs #167, #168 and #169.

The current security invariant is:

```text
authenticated Principal
    -> permission authorization
    -> Facility / PPU / Site scope authorization
    -> durable Idempotency-Key command identity
    -> auditable command admission
    -> execution
```

The implementation now provides:

- canonical backend Principal, Permission and Facility / PPU / Site Scope authorization;
- Viewer / Operator / Engineer / Admin / Service role bundles while keeping authorization permission-based rather than role-name based;
- high-entropy Bearer authentication using stored SHA-256 token digests rather than persisted plaintext credentials;
- durable SQLite command/audit state with replay protection and idempotent completed-command replay;
- stable `401/E4101`, `403/E4102`, `409/E4103` and `409/E4104` security contracts;
- secure Gateway deployment wiring with owner-only security state/configuration, restrictive process permissions and reversible systemd enable/disable behavior;
- browser transport for Authorization and Idempotency-Key that remains passive on canonical non-secure deployments;
- authenticated `GET /api/security/me` Principal / permission / scope introspection;
- Viewer / Operator / Engineer / Admin expected-profile entry flow with the backend Principal remaining authoritative;
- standalone PPU authorization that does not depend on Plasma Manager availability.

Cloudflare Access / OIDC identity bridging, permission-aware control disabling, credential lifecycle UX and centralized multi-PPU identity management are follow-up rollout work and are tracked separately above; they do not reopen the completed backend remote-write authorization invariant.

See [Remote Write Security Boundary](../architecture/remote-write-security-boundary.md).

### Backend PPU Execution Ownership / Lease

Resolved by the backend execution-ownership contract merged in PR #164.

The physical PPU now enforces:

```text
one PPU -> at most one active execution owner
```

The invariant lives at the Python/backend PPU execution boundary, supports same-owner multi-Site concurrency, exposes `E4010 PPU_BUSY` / HTTP 409 for conflicting owners, preserves ownership until terminal Job state, and is not bypassed by direct REST access. PMode/EMode navigation guards remain UX protection rather than concurrency authority.

See [PPU Execution Ownership](../architecture/ppu-execution-ownership.md).

### Persistent Batch State and Gateway Restart Recovery

Resolved by the durable Batch persistence/reconciliation contract introduced with PR #165.

The current invariant is:

```text
Gateway restart -> recover Batch identity and reconcile durable Job IDs -> no fabricated terminal result
```

The implementation persists immutable Batch input, frozen communication policy, Programming Asset material when needed, execution checkpoints and Job admission state in versioned SQLite storage. Recovery reconciles `submitting` / `accepted` Job IDs against authoritative independent-PPU state, rebuilds Site cursors from the durable Job ledger, handles restart during ABORT idempotently, retries transient recovery observation according to Gateway policy, and retains terminal Batch history for later REST lookup.

The process-coupled Engineering Mock topology cannot preserve an independent PPU Job registry across Gateway restart; non-terminal Mock work therefore becomes an infrastructure recovery ERROR rather than a fabricated manufacturing result.

See [Batch Persistence and Gateway Restart Recovery](../architecture/batch-persistence-recovery.md).

## Resolved maintenance debt

### Repo-first Path 3 Token Optimization — DONE (WBS-facing workstream)

**Status:** DONE — source optimization merged in [PR #1128](https://github.com/physicslu/plasma/pull/1128); true SWPC Path 3 old/new CPU-only 9×9 Run evidence both 81/81 PASS; this workstream's closure evidence is archived in [Token Optimization RCA Closure](plasma-path3-token-optimization-rca-closure-2026-10-23.md) (this archive document requires its own Gate 2 merge).

**Scope of DONE:** Reduced root `AGENTS.md` and redundant dispatcher prompt, retained full normative clauses and authority guards, observed Input 251,614 → 148,319 (−41.05%), non-cached 58,718 → 30,047 (−48.83%). Do **not** equate these descriptive deltas with validated causality or cost savings. Real SWPC programming hardware acceptance was not part of this task.

**WBS accounting caveat:** No authoritative WBS item ID or audited WBS item-count ledger was identified in this Repository. This is the workstream status for WBS reporting, **not** a change to a separate dashboard's count. Do not silently revise historical completed/in-progress/not-started WBS totals.

**Residual:** The independently tracked low-priority `Path 3 Per-response Token Attribution` debt above remains TODO; it does not reopen this completed remediation.

Resolved items belong in Git history rather than staying as open TODOs. In particular, do not reintroduce static test-count reports, superseded duplicate UI specifications, retired Programming Image filenames, or the misleading `gateway_legacy` module name. CI documentation integrity checks protect these boundaries.
