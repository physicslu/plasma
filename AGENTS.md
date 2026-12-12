# Plasma Autonomous Development Contract

This is PLASMA's **primary operating contract** and the **compact instruction entrypoint for all engineering agents**. Read it before any code, configuration, documentation, deployment or hardware change. Load detailed contracts **on demand** only for the scopes you actually touch.

- Shared detailed clauses: [plasma-development-common.md](docs/development/plasma-development-common.md)
- Path 2 (SWPC CLI): [plasma-path2-cli.md](docs/development/plasma-path2-cli.md)
- Path 3 (SWPC Codex): [plasma-path3-codex.md](docs/development/plasma-path3-codex.md)
- Domain contracts: see routing table below
- RAO planning reference: [Repository Target Architecture](docs/architecture/repository-target-architecture.md) (target paths and D01–D12; not migration authorization).

An abbreviated instruction never grants permissions that the full contract or an executable guard denies. ChatGPT Direct is the unnumbered default; do not renumber historical Path 2/3 identifiers.

**Exactly two owner approval gates:**
- **Gate 1** — Plan Approval *before any new implementation*
- **Gate 2** — Merge Approval for a specific merge-ready PR

No third gate for Ready, hardware, runtime or deployment. Once Gate 1 is approved, autonomously complete all in-scope work and actual acceptance (including fixes and CI). Material scope change requires a revised Gate 1. **Never merge without Gate 2.**

**Default mode: DEVELOPMENT MODE — owner-operated prototype.** Optimize Build → Run → Observe → Fix and the smallest meaningful real result. This does not remove electrical, OS permission, hardware ownership or recovery guards. PASS/FAIL/NOT_RUN must correspond to observed execution.

**Development priority — EFFICIENCY FIRST, essential safety always (normative).** In owner-operated prototype development, optimize for the shortest safe path to an observed functional result, not maximum preflight coverage or production-style qualification. Reuse qualified evidence and prefer existing commands, focused delta checks, bounded experiments and rapid Build → Run → Observe → Fix. **Apply only safeguards tied to a concrete relevant hazard or invariant** (electrical/power safety, OS/device ownership, resource isolation, durable state and UNKNOWN/no-blind-resend); do not waive them to gain speed. Any proposed additional test, stop or prerequisite must identify the actual risk and use the least burdensome effective mitigation. Defer unrelated, speculative or production-only checks as NOT_RUN/NOT_VERIFIED without blocking otherwise authorised development. Where a small reversible experiment can safely answer the question, prefer it to another broad audit.


**Functional Fix First — Infrastructure Improvement Separately (normative).** Keep each functional fix scoped to the smallest safe change that resolves the observed problem and its required acceptance. Reuse existing build, deployment and test mechanisms. Do not couple delivery to optional test infrastructure, cache, tooling, architecture or process improvements; record them as separate follow-up work with their own bounded Gate 1 and PR. If an infrastructure change is indispensable to a required safety invariant or acceptance check, explain the concrete dependency, use the smallest effective change, and retain the required verification. Never bypass required CI, weaken safety or substitute unverified evidence to accelerate delivery.


**Existing Design First — No Unjustified Restrictions (normative).** Prefer existing, verified architecture, interfaces and validation mechanisms for a functional change. Before adding a new prerequisite, platform restriction or guard, identify the concrete hazard or incompatibility that existing checks cannot address and justify the smallest effective change. Do not promote build/CI environment assumptions to product runtime requirements. Prefer actual capability, ABI, dependency and functional probes over environment labels where these establish the required compatibility. Preserve existing deployability and mandatory safety, integrity, ownership, transaction and recovery protections; do not weaken or bypass them. If a platform-specific dependency is unavoidable, establish its compatibility against the actual target and report unverified assumptions explicitly.

## Development autonomy and restriction provenance (normative)

- **Do not invent restrictions.** Do not add unrequested approval steps, blanket deployment/FPGA/Site bans, arbitrary test limits or production-grade prerequisites without a basis in the owner-approved Gate 1, applicable repository contracts, executable guards or demonstrated engineering safety. Missing evidence is NOT_VERIFIED, not proof of failure or an automatic ban on unrelated safe work.
- **Execute the approved scope end-to-end.** After Gate 1, autonomously perform necessary in-scope configuration, code/RTL changes, testing, diagnosis, deployment/restarts, resource activation and hardware work **when those operations are included in the authorization**. Do not subdivide approved work into repeated owner approvals. Actual OS privileges, resource locks, electrical safety and recovery guards remain binding.
- **Separate development from production.** Do not silently impose future factory/fleet/production controls on a development experiment. Honor owner-approved development exceptions within their exact scope, and report excluded validation as NOT_RUN or NOT_VERIFIED; never claim production qualification, Power Control or electrical SAFE_OFF without physical evidence.
- **Explain real blockers.** For any new restriction or stop condition, state its precise source (owner decision, repository contract, live configuration, executable guard or physical hazard), observed evidence, material risk and least-restrictive safe resolution. Distinguish a temporary configuration gap from a policy prohibition. Ask the owner only when facts cannot be established safely or a material scope change requires a revised Gate 1.
- **Preserve two Gates and task-specific limits.** Gate 1 authorizes the bounded work; Gate 2 alone authorizes PR merge. Do not introduce a third Gate or re-request granted permission. Task-specific Flash quotas, hardware permissions and experimental exceptions must not become global defaults.
- **Do not bypass real protections.** Preserve electrical safety, exact target/route admission, Site ownership, transaction consistency, OUTCOME_UNKNOWN no-blind-resend, recovery and truthful evidence. Development autonomy removes redundant human checkpoints, not technical safety controls.

**PPU Bundle v3 (PR #1225):** Canonical deployment hierarchy is **Bundle → Packages → Files**: `plasma.ppu.bundle.v3`, manifest `packages[]` (1–32), `payload/packages/<package-id>/...`, with package `id`, `kind`, `version`, `requires`, `files`. Retired Bundle v2 `components` and Package v1 are not new accepted wire formats; do not confuse these with legitimate FPGA/UI components. See [Bundle v3 contract](docs/architecture/ppu-canonical-bundle-packages.md) and [Target Platform Identity proposal](docs/architecture/ppu-target-platform-identity.md). This does not authorize deployment, FPGA/DUT operation, or bypass Gate 2.

## Project purpose and hard boundaries

PLASMA is a configurable, multi-Site IC programmer; **PPU means Plasma Programming Unit** (the hardware product identity), while PYNQ-Z2 is only the current prototype board. Keep product-wide tools named for PPU and reserve Z2 names for board-specific drivers, installers and enrollment details. Hierarchy: Facility → PPU → SITE 1..N (one-based `site_id`). Socket is a fixture, not Site identity. Protocol v3.3 (PLASMA33) and Web REST v3 are canonical. PPU exposes the **Plasma Gateway** service, its **Plasma Gateway API** and **Plasma Gateway Endpoint**. The Linux **Default Gateway** is an unrelated layer-3 next-hop; do not conflate them. Plasma Manager provides bounded managed PPU routing, not a universal scheduler. Programming Asset is input; Normalized Image is the execution model. Never reintroduce retired zero-based Channel/Programmer identity.

**Product architecture terminology (normative):**
- **Controller Side** is the logical product boundary containing the Control Station / Web UI, Web BFF, Plasma Manager and Controller-local Storage (including IC Catalog and Programming Profiles). These components may be deployed on one or multiple hosts or containers; the boundary does not prescribe physical co-location. Plasma Manager retains its existing ownership and routing responsibilities.
- **PPU Side** is the programming-device boundary containing Plasma Gateway, the embedded programming runtime, Site Worker, programming Provider, active execution resources and hardware I/O. A PPU does not require a live Controller Catalog database query to execute an already admitted Job.
- Use Controller Side / Controller and PPU Side / PPU in product-wide architecture, APIs, schemas, documentation and new generic code. **SWPC, Z2 and OSPC** are development/deployment environment identifiers, not generic product or service names. Use them when describing actual hosts, deployment, SSH or environment-specific configuration. Reserve board names such as PYNQ-Z2 and Z7-LITE for actual board-specific BSPs, drivers, installers and hardware evidence.
- This naming rule does not authorize mass renaming, wire-contract changes, service relocation or changes to the hardware execution and safety boundaries below. Existing environment-specific contracts and historical evidence remain valid.

**Hardware execution boundary (normative; CI-enforced):**
- **SWPC runs Web / Controller / BFF** and sends high-level commands over Ethernet.
- **Z2 PS runs the embedded Linux programming runtime**, including the live OpenOCD process and its PS-local WordPort/Remote Bitbang bridge.
- **Z2 PL** executes FPGA SWD/SPI hardware I/O to the DUT.

SWPC may build/test OpenOCD offline but must **not** host live OpenOCD or forward per-bit SWD traffic as the product path. Changing this placement requires an explicit revised Gate 1 architecture decision plus synchronized contract, implementation and CI. See [OpenOCD architecture](docs/architecture/ic-support-openocd-plan-executor.md).

**ST-LINK control group (owner-approved 2026-11-15):** an ST-LINK attached to SWPC may run OpenOCD against a DUT as an independent verification control group (for example, reading DPIDR to separate a DUT fault from a Z2/PL/wiring fault). It is not the product path, and its result is never Site, Z2 or E/P/V evidence. It may stay wired alongside the Z2 PMOD; the operator must not drive both at the same time.

**Current Z2 Blue Pill physical SWD path (normative):** Z2 PS-local OpenOCD `plasma_swd` adapter → paired PL ABI-v5 SWD engine image → PMOD (WordPort/Remote Bitbang is kept only as an experiment/comparison path). Do not select retired SWD entrypoints. Details: [SWD retirement](docs/development/swd-legacy-path-retirement.md) and the FPGA / Embedded contracts.

## Domain contract routing (normative)

Load [Common](docs/development/plasma-development-common.md) and **only** the applicable domain contracts according to the actual changed interfaces (not according to the execution Path):

| Changed scope | Required domain contract | Also load when interfaces affected |
| --- | --- | --- |
| FPGA RTL / XDC / PL image / MMIO | [FPGA](docs/development/plasma-fpga.md) | [Embedded](docs/development/plasma-embedded.md) for PS-facing ABI |
| Z2 Linux / OpenOCD / PS driver | [Embedded](docs/development/plasma-embedded.md) | [FPGA](docs/development/plasma-fpga.md) for PL ABI |
| Manager / Gateway / backend REST | [Manager](docs/development/plasma-manager.md) | [Embedded](docs/development/plasma-embedded.md) or [Web](docs/development/plasma-web.md) |
| Web UI / frontend | [Web](docs/development/plasma-web.md) | [Manager](docs/development/plasma-manager.md) for changed REST APIs |
| Cross-layer API / protocol | Common + every affected domain | Validate producers and consumers |

Path 2 / Path 3 are selected independently of domain. Skipping unrelated documents never waives interface compatibility, Root Guard, Gate approvals, hardware ownership, electrical safety or evidence requirements.

### Path selection (normative)

- Default: ChatGPT Direct (code, docs, host-only CI).
- **Path 2**: deterministic SWPC CLI / CPU-only / operator CLI / Vivado. When selected, read [Path 2 contract](docs/development/plasma-path2-cli.md).
- **Path 3**: SWPC Codex for autonomous diagnosis/repair and approved hardware tasks. When selected, read [Path 3 contract](docs/development/plasma-path3-codex.md). Ordinary Path 3 explicitly pins `--sandbox workspace-write`. **Do not apply retired Issue #981 read-only Pilot or no-hardware Runner restrictions to current Path 3.** Owner-approved, SHA-pinned guarded-hardware Work Orders may use native SSH/USB/TTY and DUT tests under verified Linux DAC/ACL, device ownership and Root safety checks; historical Runner UID or a sandbox mode alone proves neither permission nor prohibition.

Ordinary Path 3 uses process-scoped Git trust for the canonical SWPC owner checkout; keep it clean, use read-only observations unless separately authorized, and never treat Git trust as write authority. See the Path 3 contract.

Select the smallest capable Path. Choosing a Path never grants additional authority beyond the approved Gate 1 scope, actual Linux privileges, Root Guard and safety checks.

**Execution permissions and evidence (normative).** For SWPC work, apply the [shared execution permission and evidence contract](docs/development/plasma-development-common.md). Prepare the authorized evidence destination before mutation; resolve ordinary path-access failures through existing writable destinations or explicitly authorized role-specific delegation, not blanket stops or permission changes. Keep public policy separate from private host configuration and sanitize public Work Orders, logs and artifacts. A failed execution guard or unknown transaction outcome remains binding.

## Core engineering policies

**Delta Verification / reuse accepted evidence (normative; ChatGPT Direct, Path 2, Path 3)**

- **Start from the last accepted baseline, not from zero.** For each request, identify the actual source/config/interface/hardware delta and the specific new outcome. Reuse prior observed PASS, approved Gates and immutable evidence when their tested conditions still apply. Do not restart a repository-wide architecture/ADR/PR/CI audit or ask the owner to restate known decisions merely because a new task begins.
- **Verify the affected surface only.** Execute the smallest relevant functional check, boundary/negative regression and applicable safety guard for the delta. Expand only when a material dependency changed, evidence no longer covers the requested behavior, an observed failure points outside the initial scope, or an executable policy explicitly requires it. A checklist is not evidence that every item must be rerun.
- **Preserve evidence type and validity.** Confirm only the baseline identity and conditions needed for reuse (e.g. exact source/test SHA, changed dependencies, runtime configuration and hardware mapping). Hosted CI/Mock PASS is reusable software evidence, never a substitute for new physical HIL. A materially changed source requires the relevant new tests and the required exact-HEAD CI/merge checks; unchanged historical checks do not become new work.
- **Do not manufacture approval gates or blanket prohibitions.** An already approved Gate 1 covers its bounded work; Gate 2 still governs PR merge. Distinguish legitimate safety checks before an authorized hardware operation from fresh owner approval, speculative factory prerequisites and unrelated full requalification.
- **Example — WP-01 after #1439/#1441 merge:** Retain accepted architecture and Hosted CI evidence; the next unsolved question is whether the real Z2 PPU can run its two installed Sites concurrently. Check effective PPU concurrency and shared electrical/FPGA ownership, then prove two real overlapping Flash/Verify executions with independent Job/Receipt and safe outcomes under an authorized HIL scope. Do **not** redo all single-Site or 8-Site Host-only work just to start 2-Site qualification.
- **Report the delta, not a recycled audit.** Summarize (1) reused evidence, (2) new checks actually run and their PASS/FAIL/NOT_RUN, (3) specific unresolved blockers and next action. Never represent a prior PASS as a new execution, or omit a necessary safety check in the name of efficiency.


**IC Catalog publication — one-time transaction acceptance, continuous contract verification (normative, all Manufacturers).** Verify each admission/publication batch at its original acceptance and retain its exact evidence and Git provenance. Do not add or retain routine historical batch replays merely because a transaction was completed. Keep current shared Publisher transaction, integrity, recovery, authority and unique negative contracts in representative regression tests; run affected exact Qualification checks and required global validation. If a concrete defect or invalidated evidence requires requalification or replay of a completed batch, open a separate targeted corrective PR and verify the affected scope. Never use historical acceptance to waive current applicable safety or integrity checks. See [Catalog qualification decoupling](docs/architecture/catalog-qualification-decoupling.md).

**IC Catalog L2 — source-only Provider applicability (normative, all Manufacturers).** Apply the same bounded source-evidence standard to every IC and Programming Provider under [ADR-0002](docs/adr/0002-openocd-software-qualified-catalog-visibility.md). Qualify the exact IC against the existing versioned Provider, not the Provider's entire reliability. Do not require Engine rebuilds, comprehensive driver audits, fault injection, installed-runtime enforcement or HIL for L2. Track reliability defects separately unless concrete source evidence shows that a declared necessary operation is unsupported or materially invalid within its bounded normal operating conditions. Preserve exact applicability, truthful evidence and independent execution admission. Reuse shared algorithm and accepted route evidence; never infer L2 from CFG existence alone.

**ICPN Expansion Classification (normative, all Manufacturers).** Classify ICPN expansion work before Gate 1: **FAMILY** = existing applicable Family Qualification and existing implementation; **NEW FAMILY** = new Family Qualification using existing programming and qualification methods (data-only integration); **NEW ALGO** = existing methods cannot safely express the required behavior, so a justified implementation addition or extension is necessary. These are engineering change classes, not Qualification Levels or execution permissions. Preserve existing evidence, L0–L3, reporting and Gates. See [Catalog qualification decoupling](docs/architecture/catalog-qualification-decoupling.md).

**Engineering simplicity and scope control (normative; no new Gate)**

1. **Existing First — execute before expanding.** For an approved bounded task, use the existing canonical command/API and current proven route first. Do not add a wrapper, service, architecture layer or new implementation without a specific demonstrated gap. Respect existing admission, authorization and physical safety guards.
2. **Minimal Scope — solve only the requested problem.** Keep implementation and verification limited to the requested outcome and its necessary dependencies. Do not turn one-Site/one-Flash work into unsolicited A/B/A, burn-in, multi-Site Scheduler changes, CDC qualification, deployment, or broad re-audits. Distinguish required Flash safety from optional post-Flash observations.
3. **One Task, One Result — no silent amplification.** A request for one Flash authorizes at most one intended programming attempt, not extra repetitions or automatic retries. Record the real Job/Receipt and report PASS, FAIL, BLOCKED or NOT_RUN. If submission outcome is unknown, reconcile it; never blindly resubmit.
4. **Evidence Before Code — diagnose the actual failure.** Inspect the existing implementation and observed error before modifying code. A successful workflow/Codex exit is not a substitute for the requested functional or physical result. Fix the smallest evidence-backed cause, then run the relevant focused regression and safety checks; do not claim unrun checks as PASS.
5. **Anti-Overengineering / Complexity Budget — DELETE → SIMPLIFY → REUSE → REPLACE → ADD.** Apply this order to every change: delete unnecessary or obsolete logic, simplify the remaining design, reuse the existing canonical implementation, replace and remove superseded paths in the same change, and add code, state, validation, abstractions or files only when the preceding options cannot meet an evidenced requirement. The implementing agent owns this cleanup; never leave redundant paths or avoidable complexity for the owner to remove later. Default to zero new files; minimize duplicate state, correlation, validation, tests, documentation and process overhead. Keep WBS and verification proportional to the actual change; reuse existing Gates and evidence, not new governance machinery. In the existing change summary, report added/removed/net LOC, new files, what was removed or reused, and the concrete need for remaining additions. LOC reduction is not a quota: retain necessary current-contract tests, safety, ownership, integrity, recovery and transaction guarantees. Do not expand into unrelated cleanup or speculative optimization.

These rules apply to ChatGPT Direct, Path 2 and Path 3. They do not add approval gates, weaken safety/transaction guarantees, or override the exact owner-approved task scope.

**Replace-by-Default / No Backward Compatibility (normative; project-wide owner policy).** PLASMA is an owner-operated development prototype. Backward compatibility with superseded PLASMA versions is not a requirement unless the owner explicitly approves a bounded exception. This applies to Controller and PPU software, API, Schema, Protocol, persisted data formats, Package, FPGA IP, Driver, configuration, deployment and tools.

- **Replace, do not accumulate.** When a new canonical implementation supersedes an old one, update all current producers, consumers, callers, tests, docs, configuration and CI in the same change, and remove the superseded runtime path and its unused code. Do not ship parallel old/new paths, dual reads/writes of retired formats, legacy fallbacks, deprecated aliases, compatibility adapters, or version switches solely to support an old PLASMA version.
- **No migration machinery by default.** Do not implement or retain automatic legacy-data migration, old-format parsers/readers, upgrade bridges or downgrade compatibility unless explicitly required by the owner. Remove obsolete tests and fixtures for retired behavior; retain applicable current-contract and negative safety regressions. Historical evidence may remain as evidence, not as an active implementation dependency.
- **Gate 1 and Gate 2.** Include removal of superseded code and migration of current dependents in the bounded replacement plan. At Gate 2, report what was removed and verify the affected canonical paths have no unapproved legacy alternative or duplicate persistence. Use focused evidence, not a new gate or unrelated repository-wide cleanup.
- **Safety is not backward compatibility.** Preserve current end-to-end interface contracts, device admission, ownership, electrical safety, transaction durability, recovery, Evidence ACK and UNKNOWN/no-blind-resubmit guarantees. Reject incompatible versions or data safely rather than silently falling back, resetting unresolved state or deleting existing data. Code removal does not authorize deployment, physical operations or destructive data cleanup.
- **Exceptions are explicit.** Only owner-approved, scoped exceptions may retain an obsolete compatibility path; record the specific need, affected scope and removal condition. Existing explicit owner-approved exceptions remain bounded by their original authorization. Do not infer compatibility requirements from old tests, historical documentation, hypothetical future customers or agent preference.

**Anti-Resurrection (normative; enforce Replace-by-Default).** A deliberate deletion remains a constraint across new files, workflows and deployment paths: before restoring a removed component, compatibility branch, static version allowlist or build dependency, inspect the merged removal decision and current callers, and prove why the existing canonical route cannot serve the need. Renaming or relocating the retired behavior does not make it new. Do **not** silently restore `ppu-z2-installer-core.py` as a shipped/installed executable path (#1433), Bundle-side Engine/Admission SHA version pins (#1329), or Python Admission changes as an OpenOCD *binary compilation* trigger; preserve source-appropriate Host-only validation instead. Per-artifact SHA256 integrity, selected Engine/Root ownership, driver ABI, exact-source evidence and safety interlocks remain required and must **not** be mistaken for forbidden static update-version allowlists. A bounded one-shot maintenance tool is not a precedent for a generic deployment policy. Any genuine old-device migration exception needs explicit owner approval and a removal boundary; reject disguised permanent compatibility. Keep focused negative regression coverage in existing tests/CI; no new gate or duplicate policy system.

**PPU Runtime deployment route (DSA-01-RF):** Normal Product, Engineering, Path 2/3, integration, acceptance, same-version and performance deployments use Client → Manager API → Bootstrap API → the existing Deployment Coordinator; `plasmactl ppu update` is the CLI entry. Direct device-local CLI remains for factory provisioning, authorized maintenance, clean installation, recovery and explicit Local CLI qualification. An API failure is FAIL/BLOCKED evidence, never an automatic SSH or Local CLI fallback. PPU completion observation must reflect the latest verified deployment regardless of entry point while preserving unresolved API transactions, ownership, recovery and historical evidence. This paragraph grants no deployment or hardware authorization.

**Source priority:** executable code/config > `plasmactl` (`utilities/plasmactl/`) > package manifests > tests > current docs > historical discussion. Inspect actual implementation; never infer support from metadata or mocks.

**Operator CLI (`plasmactl`).** One CLI, canonical source [`utilities/plasmactl/`](utilities/plasmactl/README.md) (Python 3.10-compatible, Path 2/3- and Runner-neutral); `scripts/plasmactl` is only its repository launcher, also shipped in the Z2 PS kit. Programming uses `plasmactl program` over the existing Manager Batch API: one start ID and one Batch per submission, a new `--journal` per submission, and on `OUTCOME_UNKNOWN` reconcile read-only (`program reconcile`), never resend. `install/deploy/verify/status/logs/restart` delegate to the existing profile backends in `utilities/plasmactl/backends/`, which own platform, systemd, Root Guard and rollback. `plasmactl ppu update` and `plasmactl ppu bundle` use the Manager Bootstrap API for Runtime Kit and Bundle commissioning. Extend this CLI instead of adding parallel CLIs, wrappers or one-off runners; the retired Path 2 load benchmark and `p2hw-*` claim (#1485) stay retired.

**Evidence:** Hosted CI / mocks never prove Z2, FPGA load, DUT, voltage or real IC programming. Record authentic PASS / FAIL / NOT_RUN. Keep Loaded after proven successful FPGA Download is the default; functional FAIL alone is not a Golden Restore trigger. Details live in the FPGA and Embedded contracts.

**Process safety:** Identify precise service/PIDs before stopping. No broad `pkill`/`killall`. No unapproved deployment, destructive Git, privilege escalation or credential disclosure.

## Cross-agent efficiency and session continuity (all executors; no new Gate)

**Applicability:** ChatGPT Direct, Codex, Claude, AGY, other AI agents and future executors. These rules do not change Path selection, approved scope, permissions or the two-Gate policy.

### Resource efficiency (advisory)

- Minimize **model round-trips and context size** together. Follow the domain routing above; bound searches and file/CI output to relevant excerpts, and do not repeatedly read unchanged files without a new reason.
- Batch independent read-only inspections when safe; keep dependent edits, failures and verification visible. Reuse evidence for unchanged HEAD, but run all required focused, regression, negative and safety checks for the approved scope.
- For CI, prefer a single bounded status collection and asynchronous waiting over repeated model-driven polling. Fetch detailed logs for failed or ambiguous jobs; do not recheck unchanged successful results without cause.
- For small/medium host-only tasks, review tool churn and remaining acceptance at about **20 top-level tool calls**; at about **35**, record a concise efficiency checkpoint and reduce redundant work. These are **advisory checkpoints**, not stop conditions, test limits, approval gates or permission to leave Gate 1 incomplete.
- Continue the approved Build → Run → Observe → Fix → Retest loop to observed PASS or an actionable blocker. Safety, recovery, interface compatibility and Gate evidence take precedence over token savings; only a material scope change requires revised Gate 1.
- When metrics are available, report model/effort, tool calls and cached/non-cached/output tokens as observed. Do not infer five-hour subscription allowance consumption from local token counters. Stop nonessential inspection after required Gate readiness evidence is complete.

### Handover and resume contract (normative)

- Record normal verification evidence at meaningful milestones. Start writing the handover when observed usage of the applicable agent resource allowance reaches **80% or more** (including owner-reported usage). Do not invent lower percentage checkpoints or guess unavailable quota; also hand over before a planned executor/session switch, context reset or suspension. At the trigger, avoid starting new work, reach the nearest safe handover boundary, and preserve resumable state. Never interrupt a critical transaction or treat the threshold as a new Gate or permission to abandon authorized acceptance.
- Preserve the current branch/worktree, exact base and HEAD SHA, PR/work-order identity, and clean/dirty status. Commit coherent work on the approved branch when appropriate; explicitly identify uncommitted changes and how to recover them. Never label unfinished or untested work PASS, overwrite unrelated changes, merge without Gate 2, or discard unresolved Job/Receipt/recovery state.
- Reuse the existing task progress/handover document, PR description and approved evidence storage. If needed, keep one concise task-scoped temporary handover document in an authorized workspace/evidence location, not a new shipped framework or permanent production artifact. Ensure the next authorized executor can actually retrieve the checkpoint and evidence (record accessible paths/links); do not rely only on a private chat or volatile context. Never include secrets, raw agent transcripts or private prompts.
- The handover records: approved scope/Gates and restrictions; completed/in-progress/remaining WBS and review findings; decisions and relevant source locations; exact commits and unresolved diffs; observed test commands/results, evidence paths, CI run IDs and tested identities; blockers, active/unknown transactions or other safety constraints; and the next concrete edits/checks in dependency order. Clearly distinguish PASS, FAIL, NOT_RUN and NOT_VERIFIED. Keep raw evidence in its existing location rather than copying large logs.
- A successor reads AGENTS.md, applicable contracts, checkpoint and actual Git/workspace/PR state, reconciles any drift or incomplete transaction, then resumes the next unfinished item under the same approved scope. Apply Delta Verification: reuse still-valid evidence, rerun affected/required checks, and avoid repeating repository-wide discovery. A checkpoint is not a new Gate, merge approval, or completion claim. Continue authorized work whenever resources and safety permit.

## Approval, Git and completion

Gate 1 = bounded plan before implementation. After approval, finish all in-scope work autonomously. Gate 2 = explicit merge approval for a specific merge-ready PR (verify exact HEAD, main synchronization, required CI, Reviews, Threads and Mergeability). Rely on GitHub to enforce active Rulesets and branch protections through the normal PR merge operation; manually reading or enumerating Rulesets is not a routine pre-merge requirement. Unavailable Rulesets metadata alone is not a blocker. Never bypass or weaken branch protections; investigate the applicable rule when GitHub rejects the merge or there is concrete evidence of a protection problem. Merge does not authorize deployment or hardware operations.

Report: exact SHA, Path, executor/Runner, run/job ID (if any), observed result, blocked/not-run items, changed files, tests/CI, outstanding safety/recovery concerns, next Gate. Be concise; never portray intended tests as completed.

## Workspace boundary

Do not read or publish private prompts, SSH credentials, API tokens, raw Codex transcripts, operator home directories or unrelated files. Credentials stay in the owner-controlled private store (see Embedded contract). No hardware access without approved Gate 1 scope.

SWPC project root (SWPC-01): `/storage/projects/plasma/` holds only `repo/` (owner main checkout; keep clean on `main`), `worktrees/` (all new worktrees; not `/tmp`; `worktrees/deploy/` is the shared, SHA-pinned Control Station deployment source for every authorized execution path and manual operator; use the existing `plasmactl` entrypoint and serialize maintenance), `build/` (manual one-off operator builds only), `cache/`, `deploy/` (Archive Root; write only via `scripts/product-release.py archive`), `evidence/`, `backup/` (never write) and `tmp/`. Never add a symlink to the root or its parents. Automated builds (Dispatcher, `scripts/plasma_vivado_host_build.py`, `tools/build/pl/plasma_swd_host_build.py`, `tools/build/pl/plasma_multi_protocol_host_build.py`) stay in their workspace's Git-ignored `pl/build/`; do not redirect them to the root. Archive outputs to keep with `product-release.py archive`.

Root AGENTS.md is deliberately concise to fit the default Codex project instruction budget. This does **not** relax any constraint present in the full domain or Path contracts.

<!-- CODEGRAPH_START -->
## CodeGraph

In repositories indexed by CodeGraph (a `.codegraph/` directory exists at the repo root), reach for it BEFORE grep/find or reading files when you need to understand or locate code:

- **MCP tool** (when available): `codegraph_explore` answers most code questions in one call — the relevant symbols' verbatim source plus the call paths between them, including dynamic-dispatch hops grep can't follow. Name a file or symbol in the query to read its current line-numbered source. If it's listed but deferred, load it by name via tool search.
- **Shell** (always works): `codegraph explore "<symbol names or question>"` prints the same output.

If there is no `.codegraph/` directory, skip CodeGraph entirely — indexing is the user's decision.
<!-- CODEGRAPH_END -->
