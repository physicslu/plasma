# PLASMA — Shared Development Contract

> **Normative detailed clauses.** The repository root [AGENTS.md](../../AGENTS.md) is the concise mandatory instruction entrypoint for Codex and other agents. This file holds the shared detailed clauses (programming data model, execution zones and domain contract loading); domain-specific and Path-specific clauses live in the linked [FPGA](plasma-fpga.md), [Embedded](plasma-embedded.md), [Manager](plasma-manager.md), [Web](plasma-web.md), [Path 2](plasma-path2-cli.md) and [Path 3](plasma-path3-codex.md) contracts. Apply its relevant sections before modifying affected domains, deploying, handling privileged resources, or working with hardware. In case of conflict, check the latest executable code, current root AGENTS.md and owner-approved task scope.

Gate approvals and execution authorization are governed exclusively by [AGENTS.md](../../AGENTS.md); this document adds no separate Gate policy.

**Current default operating mode: DEVELOPMENT MODE (single-owner lab).**
PLASMA is being developed by one owner; unless the owner expressly declares
qualification, release or production work, prioritize the shortest working
Build -> Run -> Observe -> Fix loop. Do not silently apply future fleet,
factory, multi-tenant or enterprise security requirements to a prototype
smoke test. See the Development Mode policy in [AGENTS.md](../../AGENTS.md) and the route-specific Path 2/3 contracts. This is an engineering priority,
not a declaration that disabled executable controls are already enabled.

**Execution routing:** ChatGPT Direct is the default; use [Path 2](plasma-path2-cli.md) for SWPC CLI or [Path 3](plasma-path3-codex.md) for SWPC Codex only when the approved task requires that executor. Path selection belongs to Gate 1.

## Programming data model

Plasma separates source data, execution instructions, and target-memory data.

```text
Programming Asset             source/input data used by a workflow
├── Image
├── Key
├── Option
├── Serial Number
└── Calibration

Programming Recipe            instructions telling the PPU what to do
                              separate control-plane concept; not an Asset

Image Asset
    |
    | parser / normalizer
    v
Normalized Image              data actually programmed to or verified
                              against target IC programmable memory
```

Canonical Asset types:

```text
image
key
option
serial_number
calibration
```

Declared Asset formats include:

```text
binary
intel_hex
srec
elf
csv
text
json
pem
```

Only `image + binary` normalization is implemented today. Unsupported type/format combinations must fail closed until a real parser/consumer is implemented and validated.

`serial_number` is a per-device identity Asset and is distinct from a security key. It may eventually come from MES, database, API, allocation service, operator input or a file. Do not give Serial Number the PPU-wide sharing semantics of an Image merely because both are Assets.

Programming Asset source identity and normalized execution identity are different:

```text
Asset SHA -> cache identity
Normalized Image SHA -> PPU Program/Verify shared-resource identity
```

## Execution zones

### Cloud / isolated software engineering

The isolated software-engineering environment may edit source, run non-hardware tests, and deliver changes on an `agent/*` branch through a pull request.

Repository entry points:

```bash
bash scripts/codex-cloud-setup.sh
bash scripts/codex-cloud-test.sh
bash scripts/codex-cloud-maintenance.sh
```

Cloud/CI validation does not prove integration-host deployment, Vivado implementation, Z2 runtime, FPGA I/O, socket/electrical behavior, or real IC programming.

### Integration / deployment host

The integration host owns deterministic cross-stack validation, shared runtime deployment, and Vivado integration.

Before modifying its workspace:

```bash
cd "$PLASMA_REPO"
git status -sb
git branch --show-current
git log -1 --oneline
git fetch origin main
```

Never overwrite unrelated user changes.

### Z2 target / hardware validation

Z2 owns embedded runtime, PS/PL integration, FPGA loading, target-interface behavior, electrical behavior, and hardware validation. In the deployed PLASMA architecture, SWPC owns **Web / Controller / BFF**; Z2 PS owns the **OpenOCD process and PS-local WordPort/Remote Bitbang bridge**; Z2 PL owns the hardware SWD/SPI interface. SWPC may build and test OpenOCD offline, but must not host live OpenOCD or forward bit-level SWD transactions to Z2. See the normative [OpenOCD PS architecture](../architecture/ic-support-openocd-plan-executor.md); existing architecture-contract CI must reject placement drift.

A passing Cloud, CI, or Mock test must never be reported as a passing Z2 or real-target test.

## Domain contract ownership and loading

This common contract is normative for **all** engineering work. Its remaining clauses cover programming data, execution zones and domain contract loading. Global Gate, Git and safety rules are owned by [AGENTS.md](../../AGENTS.md); Z2 recovery details are owned by [plasma-embedded.md](plasma-embedded.md).

Domain-specific normative detail has one owner:

| Domain | Owner document | Load when |
| --- | --- | --- |
| FPGA / PL | [plasma-fpga.md](plasma-fpga.md) | RTL, XDC, timing, bitstream, PL ABI, MMIO |
| Embedded / PPU | [plasma-embedded.md](plasma-embedded.md) | Z2 Linux, OpenOCD, PS drivers, recovery |
| Manager / backend | [plasma-manager.md](plasma-manager.md) | Manager, Gateway, Controller, backend REST, Site routing |
| Web / frontend | [plasma-web.md](plasma-web.md) | Web UI, frontend and REST client |

Read [AGENTS.md](../../AGENTS.md) first. Select Path 2 or Path 3 execution instructions **independently** of the domains touched. Cross-layer changes load all affected domains and validate changed producer/consumer interfaces; unrelated domain contracts and full-system tests are not automatic requirements. Domain documents supplement the global safety and Gate rules in AGENTS.md; they cannot override them.

## Shared engineering detail

The following normative clauses are retained verbatim from the pre-V2 root AGENTS.md, except repository-relative Markdown link locations and heading levels. Load relevant sections before affected work; root summaries do not waive any clause.

### Development autonomy and restriction provenance (normative)

- **Do not invent restrictions.** Do not add unrequested approval steps, blanket deployment/FPGA/Site bans, arbitrary test limits or production-grade prerequisites without a basis in the owner-approved Gate 1, applicable repository contracts, executable guards or demonstrated engineering safety. Missing evidence is NOT_VERIFIED, not proof of failure or an automatic ban on unrelated safe work.
- **Execute the approved scope end-to-end.** After Gate 1, autonomously perform necessary in-scope configuration, code/RTL changes, testing, diagnosis, deployment/restarts, resource activation and hardware work **when those operations are included in the authorization**. Do not subdivide approved work into repeated owner approvals. Actual OS privileges, resource locks, electrical safety and recovery guards remain binding.
- **Separate development from production.** Do not silently impose future factory/fleet/production controls on a development experiment. Honor owner-approved development exceptions within their exact scope, and report excluded validation as NOT_RUN or NOT_VERIFIED; never claim production qualification, Power Control or electrical SAFE_OFF without physical evidence.
- **Explain real blockers.** For any new restriction or stop condition, state its precise source (owner decision, repository contract, live configuration, executable guard or physical hazard), observed evidence, material risk and least-restrictive safe resolution. Distinguish a temporary configuration gap from a policy prohibition. Ask the owner only when facts cannot be established safely or a material scope change requires a revised Gate 1.
- **Preserve two Gates and task-specific limits.** Gate 1 authorizes the bounded work; Gate 2 alone authorizes PR merge. Do not introduce a third Gate or re-request granted permission. Task-specific Flash quotas, hardware permissions and experimental exceptions must not become global defaults.
- **Do not bypass real protections.** Preserve electrical safety, exact target/route admission, Site ownership, transaction consistency, OUTCOME_UNKNOWN no-blind-resend, recovery and truthful evidence. Development autonomy removes redundant human checkpoints, not technical safety controls.


**PPU Bundle v3 (PR #1225):** Canonical deployment hierarchy is **Bundle → Packages → Files**: `plasma.ppu.bundle.v3`, manifest `packages[]` (1–32), `payload/packages/<package-id>/...`, with package `id`, `kind`, `version`, `requires`, `files`. Retired Bundle v2 `components` and Package v1 are not new accepted wire formats; do not confuse these with legitimate FPGA/UI components. See [Bundle v3 contract](../architecture/ppu-canonical-bundle-packages.md) and [Target Platform Identity proposal](../architecture/ppu-target-platform-identity.md). This does not authorize deployment, FPGA/DUT operation, or bypass Gate 2.


**Product architecture terminology (normative):**
- **Controller Side** is the logical product boundary containing the Control Station / Web UI, Web BFF, Plasma Manager and Controller-local Storage (including IC Catalog and Programming Profiles). These components may be deployed on one or multiple hosts or containers; the boundary does not prescribe physical co-location. Plasma Manager retains its existing ownership and routing responsibilities.
- **PPU Side** is the programming-device boundary containing Plasma Gateway, the embedded programming runtime, Site Worker, programming Provider, active execution resources and hardware I/O. A PPU does not require a live Controller Catalog database query to execute an already admitted Job.
- Use Controller Side / Controller and PPU Side / PPU in product-wide architecture, APIs, schemas, documentation and new generic code. **SWPC, Z2 and OSPC** are development/deployment environment identifiers, not generic product or service names. Use them when describing actual hosts, deployment, SSH or environment-specific configuration. Reserve board names such as PYNQ-Z2 and Z7-LITE for actual board-specific BSPs, drivers, installers and hardware evidence.
- This naming rule does not authorize mass renaming, wire-contract changes, service relocation or changes to the hardware execution and safety boundaries below. Existing environment-specific contracts and historical evidence remain valid.


**ST-LINK control group (owner-approved 2026-11-15):** an ST-LINK attached to SWPC may run OpenOCD against a DUT as an independent verification control group (for example, reading DPIDR to separate a DUT fault from a Z2/PL/wiring fault). It is not the product path, and its result is never Site, Z2 or E/P/V evidence. It may stay wired alongside the Z2 PMOD; the operator must not drive both at the same time.

**Current Z2 Blue Pill physical SWD path (normative):** Z2 PS-local OpenOCD `plasma_swd` adapter → paired PL ABI-v5 SWD engine image → PMOD (WordPort/Remote Bitbang is kept only as an experiment/comparison path). Do not select retired SWD entrypoints. Details: [SWD retirement](../development/swd-legacy-path-retirement.md) and the FPGA / Embedded contracts.


**Delta Verification / reuse accepted evidence (normative; ChatGPT Direct, Path 2, Path 3)**

- **Start from the last accepted baseline, not from zero.** For each request, identify the actual source/config/interface/hardware delta and the specific new outcome. Reuse prior observed PASS, approved Gates and immutable evidence when their tested conditions still apply. Do not restart a repository-wide architecture/ADR/PR/CI audit or ask the owner to restate known decisions merely because a new task begins.
- **Verify the affected surface only.** Execute the smallest relevant functional check, boundary/negative regression and applicable safety guard for the delta. Expand only when a material dependency changed, evidence no longer covers the requested behavior, an observed failure points outside the initial scope, or an executable policy explicitly requires it. A checklist is not evidence that every item must be rerun.
- **Preserve evidence type and validity.** Confirm only the baseline identity and conditions needed for reuse (e.g. exact source/test SHA, changed dependencies, runtime configuration and hardware mapping). Hosted CI/Mock PASS is reusable software evidence, never a substitute for new physical HIL. A materially changed source requires the relevant new tests and the required exact-HEAD CI/merge checks; unchanged historical checks do not become new work.
- **Do not manufacture approval gates or blanket prohibitions.** An already approved Gate 1 covers its bounded work; Gate 2 still governs PR merge. Distinguish legitimate safety checks before an authorized hardware operation from fresh owner approval, speculative factory prerequisites and unrelated full requalification.
- **Example — WP-01 after #1439/#1441 merge:** Retain accepted architecture and Hosted CI evidence; the next unsolved question is whether the real Z2 PPU can run its two installed Sites concurrently. Check effective PPU concurrency and shared electrical/FPGA ownership, then prove two real overlapping Flash/Verify executions with independent Job/Receipt and safe outcomes under an authorized HIL scope. Do **not** redo all single-Site or 8-Site Host-only work just to start 2-Site qualification.
- **Report the delta, not a recycled audit.** Summarize (1) reused evidence, (2) new checks actually run and their PASS/FAIL/NOT_RUN, (3) specific unresolved blockers and next action. Never represent a prior PASS as a new execution, or omit a necessary safety check in the name of efficiency.

**Engineering simplicity and scope control (normative; no new Gate)**

1. **Existing First — execute before expanding.** For an approved bounded task, use the existing canonical command/API and current proven route first. Do not add a wrapper, service, architecture layer or new implementation without a specific demonstrated gap. Respect existing admission, authorization and physical safety guards.
2. **Minimal Scope — solve only the requested problem.** Keep implementation and verification limited to the requested outcome and its necessary dependencies. Do not turn one-Site/one-Flash work into unsolicited A/B/A, burn-in, multi-Site Scheduler changes, CDC qualification, deployment, or broad re-audits. Distinguish required Flash safety from optional post-Flash observations.
3. **One Task, One Result — no silent amplification.** A request for one Flash authorizes at most one intended programming attempt, not extra repetitions or automatic retries. Record the real Job/Receipt and report PASS, FAIL, BLOCKED or NOT_RUN. If submission outcome is unknown, reconcile it; never blindly resubmit.
4. **Evidence Before Code — diagnose the actual failure.** Inspect the existing implementation and observed error before modifying code. A successful workflow/Codex exit is not a substitute for the requested functional or physical result. Fix the smallest evidence-backed cause, then run the relevant focused regression and safety checks; do not claim unrun checks as PASS.
5. **Complexity Budget — default to zero new files.** Prefer simplifying or deleting duplicate paths over adding abstractions. For engineering changes, report added LOC, removed LOC, net LOC, new files and why each addition was necessary. Zero new files is the default target, not an excuse to omit necessary tests or safety fixes.

These rules apply to ChatGPT Direct, Path 2 and Path 3. They do not add approval gates, weaken safety/transaction guarantees, or override the exact owner-approved task scope.

**Replace-by-Default.** New versions replace old versions directly across API, Schema, Protocol, Package, FPGA IP, Driver and tools. Migrate dependents (implementation, callers, tests, docs, CI) in the same change. Do not keep Compatibility Layers or dual-track architectures merely for old tests. Exceptions require explicit owner approval.

**Anti-Resurrection (normative; enforce Replace-by-Default).** A deliberate deletion remains a constraint across new files, workflows and deployment paths: before restoring a removed component, compatibility branch, static version allowlist or build dependency, inspect the merged removal decision and current callers, and prove why the existing canonical route cannot serve the need. Renaming or relocating the retired behavior does not make it new. Do **not** silently restore `ppu-z2-installer-core.py` as a shipped/installed executable path (#1433), Bundle-side Engine/Admission SHA version pins (#1329), or Python Admission changes as an OpenOCD *binary compilation* trigger; preserve source-appropriate Host-only validation instead. Per-artifact SHA256 integrity, selected Engine/Root ownership, driver ABI, exact-source evidence and safety interlocks remain required and must **not** be mistaken for forbidden static update-version allowlists. A bounded one-shot maintenance tool is not a precedent for a generic deployment policy. Any genuine old-device migration exception needs explicit owner approval and a removal boundary; reject disguised permanent compatibility. Keep focused negative regression coverage in existing tests/CI; no new gate or duplicate policy system.


**Operator CLI (`plasmactl`).** One CLI, canonical source [`utilities/plasmactl/`](../../utilities/plasmactl/README.md) (Python 3.10-compatible, Path 2/3- and Runner-neutral); `scripts/plasmactl` is only its repository launcher, also shipped in the Z2 PS kit. Programming uses `plasmactl program` over the existing Manager Batch API: one start ID and one Batch per submission, a new `--journal` per submission, and on `OUTCOME_UNKNOWN` reconcile read-only (`program reconcile`), never resend. `install/deploy/verify/status/logs/restart` delegate to the existing profile backends in `utilities/plasmactl/backends/`, which own platform, systemd, Root Guard and rollback. `scripts/plasma_program.py` is single-PPU Bundle commissioning (B1–B3, Runtime Kit), not a production programming entry. Extend this CLI instead of adding parallel CLIs, wrappers or one-off runners; the retired Path 2 load benchmark and `p2hw-*` claim (#1485) stay retired.


### Codex token efficiency (advisory; no new Gate)

- Minimize **model round-trips and context size** together. Follow the domain routing above; bound searches and file/CI output to relevant excerpts, and do not repeatedly read unchanged files without a new reason.
- Batch independent read-only inspections when safe; keep dependent edits, failures and verification visible. Reuse evidence for unchanged HEAD, but run all required focused, regression, negative and safety checks for the approved scope.
- For CI, prefer a single bounded status collection and asynchronous waiting over repeated model-driven polling. Fetch detailed logs for failed or ambiguous jobs; do not recheck unchanged successful results without cause.
- For small/medium host-only tasks, review tool churn and remaining acceptance at about **20 top-level tool calls**; at about **35**, record a concise efficiency checkpoint and reduce redundant work. These are **advisory checkpoints**, not stop conditions, test limits, approval gates or permission to leave Gate 1 incomplete.
- Continue the approved Build → Run → Observe → Fix → Retest loop to observed PASS or an actionable blocker. Safety, recovery, interface compatibility and Gate evidence take precedence over token savings; only a material scope change requires revised Gate 1.
- When metrics are available, report model/effort, tool calls and cached/non-cached/output tokens as observed. Do not infer five-hour subscription allowance consumption from local token counters. Stop nonessential inspection after required Gate readiness evidence is complete.


