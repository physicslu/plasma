# PLASMA Path 2 — SWPC CLI Execution Contract

**Status: Normative route-specific contract.** Root [AGENTS.md](../../AGENTS.md) governs approvals, Git, security and evidence; [Embedded](plasma-embedded.md) governs Z2 recovery, and [Common](plasma-development-common.md) covers shared programming and execution zones. This document specifies only Path 2 differences. Do not load the Path 3 contract for ordinary Path 2 tasks.

## 1. Scope and execution boundary

Path 2 is ChatGPT → owner-authorized GitHub Actions / existing trusted Dispatcher → SWPC self-hosted Runner → reviewed deterministic native CLI/Python commands → real result and evidence. Choose it when SWPC execution is required and bounded commands suffice. ChatGPT Direct is the default for source/docs/host-only work; Path 3 is for autonomous Codex diagnosis and iterative implementation. Path 2 **does not delegate execution to Codex**. Keep existing Path 2 identifiers for receipts and compatibility.

### Deterministic Host-only observation (no Codex tokens)

Before selecting Path 3 for an exact, non-interpretive SWPC query such as
`hostname`, prefer the **existing Path 2 `cpu-only` route**. The reviewed
`scripts/plasma_host_observe.py` accepts only one of `hostname`,
`kernel-release` or `python-version`; it never launches a shell,
Codex, SSH, network or device APIs. It runs under the existing Bubblewrap
`--unshare-all` sandbox; observations describe that process's namespace,
which must not be conflated with a privileged or global machine audit.

For an owner-authenticated Issue #981 dynamic Work Order, use:
`execution_path: "path2-cli"`, `capability: "cpu-only"`,
`scope: "host-only"`, `script: "scripts/plasma_host_observe.py"`,
`argv: ["hostname"]`, `verification: "exit-code"`, and a bounded
`timeout_seconds`. Retain the normal `schema`, `objective` and
`acceptance` fields. The code is source-pinned by the existing Dispatcher;
no new workflow, task registry, runner or privilege is introduced.

Exit code 0 verifies command completion, **not the factual correctness of
stdout**: check the stored Path 2 stdout/stderr/process receipt and record
the observed hostname as evidence separately. For an exact predictable
stdout, the existing `stdout-sha256` verification remains available.
GitHub-hosted mocks only prove the routing/sandbox contract; real SWPC
observation is NOT_RUN until separately authorized and executed.

### Owner-authorized GitHub Workflow dispatch

The `workflow-dispatch` capability uses the existing `path2-cli` execution
path and Issue #981 trusted Dispatcher. Use `scope: hosted`, `pr_number: 0`,
and `source_sha` equal to the trusted event main SHA. It accepts a structured Workflow filename,
Ref, and Inputs object for reviewed build/package workflows in this repository.
This is a deterministic hosted control-plane operation, not SWPC shell
execution. The initial scope is PPU bootstrap, Z2 PS release, Controller
runtime packaging and Windows/macOS installer packaging; deployment, hardware
and the dispatcher itself are excluded.

Acceptance requires owner/event/source/digest admission, validation of the
target workflow and ref, typed bounded inputs, a trusted hosted Actions API
call with job-scoped permissions (no token to SWPC, candidate code or Codex),
one-shot replay protection, and truthful submission receipts distinct from
downstream CI completion. Ambiguous submissions are not automatically retried.
Reuse existing claims and tracking where practical. Test allowed and denied
requests, replay and API failure with mocks; no live dispatch before Gate 2
merge. Do not relax existing CPU-only/operator/Codex boundaries.

The initial allowlist accepts `ref: main` and an empty `inputs` object;
the five reviewed packaging workflows declare no inputs. A GitHub-hosted
job checks main SHA immediately before POST, but the API cannot atomically
pin a movable branch. Verify the downstream run SHA before artifact use.
HTTP 200 and 204 acknowledge submission only, not build completion.
This capability is not available on main until Gate 2 merge.

## 2. Gate 1 Work Order and source binding

Use the existing Owner-approved, bounded Work Order and trusted dispatcher. Bind the exact owner PR HEAD / source SHA, scoped commands, capability, acceptance, environment, and evidence. Issue #981 Development Dispatcher can admit the exact HEAD of an open same-repository owner PR while its trusted entrypoint remains on main. A user-supplied SHA alone does not authorize work. No per-task Workflow, Registry task ID, third approval Gate, new Runner or Stage/Profile layer is implied. After Gate 1, execute the authorized test/fix/retest loop; Gate 2 is only for merging a PR.

## 3. Capabilities and permissions

Path 2 uses the [shared Execution Identity policy](plasma-development-common.md).
The Runner remains the default. An explicit `execution_identity: owner` on
an authenticated `operator-cli` Work Order selects Owner Context for its
exact reviewed script and argv, from event main or an authenticated open
same-repository Owner PR HEAD. The selected source is prepared in the fixed
clean detached Owner operator worktree (`worktrees/operator/`), not the
Runner checkout. The trusted Dispatcher fetches the canonical main history
or the exact PR head and checks the pinned SHA before invoking the existing CLI.
The operator worktree may switch between approved clean detached sources;
never overwrite unrelated work. The specialized Control Station maintenance
and trusted Kit acceptance rules below remain main-only. Linux retains the final OS permission decision; the Dispatcher does
not maintain a separate tool privilege list.

- The existing `operator-cli` accepts the fixed
  `scripts/plasma_trusted_z2_ci_artifact.py accept` operation with
  `scope: host-only` and `artifact_source: {run_id, source_sha}` only
  with `execution_identity: owner` for an owner-authenticated main Work Order.
  Trusted Actions downloads and
  verifies the successful main Z2 release Kit. The Dispatcher verifies its
  own exact source before loading the existing Artifact helper and selects
  Owner Context for the Docker command. The fixed image
  `plasma/pynq-z2-base:3.1-60b569989161` runs once with `--rm`,
  `--network none`, read-only Kit/test mounts and only the test's added
  `NET_ADMIN` capability. The Docker socket, GitHub token, SYS_TIME and
  candidate workspace are not mounted. The existing clean-install test's
  structured JSON is validated and retained as functional evidence; raw
  container stderr is not published. This is offline software acceptance,
  never a Z2, FPGA or DUT operation. Owner delegation failure is NOT_RUN;
  a nonzero container exit is FAIL, with no automatic retry.

- `cpu-only`: intentionally OS-sandboxed, no network/hardware; accepts source-pinned Python scripts under `scripts/`.
- `operator-cli` with `scope: guarded-hardware`: exact owner-approved, source-pinned Python script **or the existing `scripts/plasmactl` Bash entrypoint** under the Work Order-selected identity and actual Linux DAC/ACL rights. `scripts/plasmactl` may invoke any currently supported Unified CLI subcommand with the exact argv provided by the authenticated Work Order; the Dispatcher does not maintain a second command or profile allowlist. This is not general shell execution; explicit Owner identity requires authenticated exact source and does not grant root, Manager/PPU authorization, or hardware ownership. The corresponding CLI backend and operating system remain responsible for their actual permission and safety checks. Existing `plasmactl` deployment preflight, clean committed source, Manager/PPU idle verification, user-systemd authority and rollback constraints still apply. For the existing SWPC `local-control-station` maintenance profile, the trusted Dispatcher uses the **already installed** non-root `sudo -n -u <service-owner>` delegation and the service owner's user-systemd bus; it does not run the Runner's private candidate checkout as gordon. These exact main-source `status/verify/deploy/logs/restart local-control-station` operations require explicit Owner identity and retain their existing source and service guards. The shared, execution-path-independent deployment source is `<project-root>/worktrees/deploy`, a detached linked Worktree owned by the Control Station service owner. The canonical `repo/` is used only as the Git object/ref source; never inspect its working-tree cleanliness or change its branch, index or working files. Only deploy may fetch origin main, verify the event-pinned SHA is on that history, create the dedicated Worktree if absent, or advance its clean detached HEAD to the pinned SHA (no downgrade or divergent history). Validate the Worktree identity, cleanliness and exact SHA before invoking the existing CLI. Other Worktrees are never touched by this maintenance profile. Status/verify/logs/restart require the existing clean deployment Worktree at the exact SHA and do not fetch or change source. `deploy/` remains the Archive Root under SWPC-01; do not place source Worktrees there. No reset, stash, clean or arbitrary checkout. The exact authenticated argv `deploy local-control-station --dev-fresh-state` is an explicit owner opt-in for the existing development archive/idle-check/rollback path; never infer it from ordinary deploy failure. No other fresh-state argv is admitted through the owner bridge. `install` remains denied. Other operator CLI commands use the Work Order identity, which defaults to Runner. No sudoers change, new Runner, or new CLI is implied. Missing owner delegation (including actual permission to create or execute the fixed deployment Worktree), fetch permission, non-fast-forward history, attached branch, dirty deployment Worktree or mismatched SHA fail closed before the maintenance CLI. The dedicated Worktree is not an interactive development checkout. Manual operators and all authorized execution paths use the same deployment source and existing plasmactl entrypoint, and must serialize maintenance; this does not grant new permissions or implement a general Worktree locking service. Changing the Python interpreter alone does **not** grant service ownership. Exit 69 for unavailable prerequisites or 77 for permission denial **before operation** may be classified as NOT_RUN; a command that already attempted an operation cannot be relabeled NOT_RUN.
For `local-control-station` release builds, the existing backend uses `node` and `npm` from the owner's PATH. If either is absent in the non-login owner context, it adds only a **single executable Node.js 22 + npm installation** found under `$HOME/.nvm/versions/node/v22.*/bin`. Multiple candidates or no usable installation fail closed at the existing build prerequisite; no sudoers, user-systemd, global PATH or persistent-state settings change.

- Vivado host build: require the existing reviewed project-owned build contract, exact PR HEAD/source binding, verifier and real host-build evidence; a project ID alone is not qualification.
- The separate protected Z2 FPGA Image Root Entry accepts only `operation + source_sha` for its reviewed lifecycle/recovery operations. Never turn it into arbitrary root shell access or infer sudo/SSH/MMIO permission from Path 2.

Path 2 and Path 3 may share the existing SWPC Runner/account where approved scope and Linux rights permit; no automatic privilege escalation or separate SW/HW Runner. Preserve device ownership, electrical safety, verified Golden recovery, Root source/manifest checks and current state. Do not invent a per-device adapter or extra approval stage.

### ATC-01 Owner development deployment

**Owner-approved development policy (2026-12-22).** An unmerged PR is not, by itself, a reason to deny a Runtime-only update of an explicitly designated development PPU. Production Release admission and its automatic CI artifact handoff remain main-only: the existing `artifact_source` rules, protected archive, exact source/run/Artifact checks and Kit verifier are unchanged. An ordinary PR CI run is not a trusted main producer.

For an Owner-reviewed, exact Candidate Kit already available in Owner-controlled local evidence staging, reuse normal `plasmactl ppu update --kit`. The Owner is the trust decision point for this **development-only** input, not the PR workflow or an inspection receipt. Before submission:

- Record the canonical same-repository PR, its approved full HEAD, actual build SHA (verify CI merge parents/tree if applicable), origin and exact Kit SHA-256. Review the source/build inputs and evidence; verify the Kit sidecar, complete internal manifest and inner PPU release source/target with the existing main-owned Kit verification code. A hash alone is not a build-provenance claim. Reject changed or unmatched source/bytes. Keep the artifact outside the protected Production Release archive.
- Bind the existing Gate 1 Owner approval to this exact Kit digest, enrolled development PPU identity and one Runtime Update. Use a clean reviewed main client, not candidate-sourced privileged commands. In an Owner shell, invoke the existing CLI with `--ppu ALIAS --kit ABSOLUTE_PATH --sha256 DIGEST --journal NEW_FILE`; for Path 2, use the existing authenticated Issue #981 `operator-cli` Work Order with `pr_number=0` (main **client**, not Kit origin), `execution_identity: owner`, `script: scripts/plasmactl`, exact same argv, and the candidate PR/full source/build identities and review evidence in its objective/acceptance. No `artifact_source` or candidate client checkout. Do not accept a Runner-written path or an unreviewed PR artifact merely because CI passed.
- Preserve PPU authentication, device binding, normal admission, quiescence/ownership, transaction and recovery guards. On unknown outcome use the original journal for read-only reconciliation, never resend. A Runtime-only update neither requires a configured FPGA nor authorizes FPGA loading or IC programming.

This route does not promote Candidate bytes to Production Release or establish independent Publisher provenance. The existing Phase 1 `candidate-handoff-audit` remains read-only (`delivery_authorized=false`); its receipt is not an Owner deployment authorization. Automatic Candidate CI artifact delivery is neither needed nor introduced. Path 3 may build/test the Candidate in its existing isolated workspace and hand off review evidence; it does not obtain Owner credentials or a new artifact-fetch/deployment interface.

The existing Phase 1 non-deploying verification path remains available. An Owner-only main Z2 Release inspection publishes the static JSON evidence as `plasma-candidate-inspection-<run_id>`; this does not issue a deployment or release receipt. For an authenticated Issue #981 Path 2 `cpu-only`, `host-only` Work Order, the fixed script selector is `scripts/plasma_trusted_z2_ci_artifact.py` with argv beginning `candidate-handoff-audit`, followed in order by the target PPU, base SHA, build SHA, candidate Run ID, candidate Artifact ID, candidate ZIP SHA-256, inspection Run ID, inspection Artifact ID and inspection ZIP SHA-256. The Work Order also pins the PR number and exact HEAD. The trusted hosted Dispatcher fetches both ZIPs and canonical GitHub metadata without a candidate checkout, re-reads the live PR close to verification, and matches the protected producer's exact main SHA to the Dispatcher main SHA. The software receipt is non-deliverable; no SWPC worker, `plasmactl ppu update`, or hardware starts. This audit is not a substitute for an activated delivery path or physical acceptance.

## 4. Execution, evidence and failure

For an authorized PPU Runtime deployment acceptance or benchmark, normal Path 2
uses the existing Manager API route (`plasmactl ppu update`) through Bootstrap
API and the Deployment Coordinator. Direct device-local CLI is reserved for
explicitly scoped factory, maintenance, clean-install, recovery or Local CLI
qualification. An API failure is recorded and diagnosed; it never triggers an
automatic SSH or Local CLI installation. Local CLI success is not API
deployment evidence. Same-version Update and elapsed-time claims follow the
same route.

Apply the [shared execution permission and evidence contract (SEPC-01)](plasma-development-common.md) to each SWPC Work Order. Use existing authorized writable evidence collection and the exact admitted argv/identity. A preferred evidence path denial may be resolved before mutation by an approved equivalent destination; this does not extend the fixed CLI route, owner bridge or sandbox. Report sanitized functional evidence and reconcile any uncertain transaction before further execution.

Execute real SWPC acceptance **before Gate 2** if the task requires it. Record actual Runner/Run/Job, source SHA, commands, exit status, expected/observed result, hashes and relevant recovery. Use PASS/FAIL/NOT_RUN only for observed conditions. A GitHub-hosted mock is not SWPC/Z2/DUT evidence. Reuse valid existing results, fix only demonstrated gaps and rerun affected tests. An unavailable dispatcher, denied privilege or unsafe device state is an explicit blocker, never PASS. Never deploy or touch hardware beyond the Owner-approved Gate 1 scope.

## 5. Shared clauses retained by reference

Read [AGENTS.md](../../AGENTS.md) for Development Mode, source-of-truth, two-Gate, Git/CI and security; read [Embedded](plasma-embedded.md) for Z2 credentials, hardware ownership, protected Root and recovery.

## Programming and load measurement

Programming, including multi-Site load measurement, uses the execution-path
neutral Unified CLI (`plasmactl program`, canonical source
`utilities/plasmactl/`) over the Manager Batch API; see its
[README](../../utilities/plasmactl/README.md). Read-only timing, CPU, OpenOCD
and Site-overlap observation uses `tools/diagnostics/plasma_hil_timing.py` and the
Manager/PPU native records ([HIL timing](hil-timing-measurement.md)).
The former two-Site loading benchmark runner and its Path 2-only cross-Run
`p2hw-*` claim were retired (Git history and existing claim refs/evidence are
kept). A Path 2 Work Order never authorizes a product programming run by itself;
the Manager start ID, local submission journal and read-only reconciliation are
the duplicate-submission guard.

### Dispatcher queue and observation (#1442)

GitHub Actions is the queue of record. The same serialized execution lane uses
`queue: max` (one running, at most 100 pending, then overflow is cancelled).
Non-command events, review CI, other issue comments and manual dispatches
outside the canonical owner/main/enabled envelope have their own run-specific groups. Queue order is the order in which runs reach the concurrency group, not
a guarantee of command creation order. No queue position authorizes execution.
Do not weaken the trusted main parser, exact source and expiry checks, one-shot
claim, installed executor identity or resource locks.

Correlate #981's immutable comment ID with the existing Dispatcher's GitHub run
title, verify the workflow and Issue Comment event, then inspect the exact run
attempt and execution job. Interpret the evidence in this order:

| Work Order state | Evidence |
| --- | --- |
| SUBMITTED | Comment exists, but no matching run or authorization is verified. |
| WAITING | Matching run queued/pending/requested/waiting before trusted authorization is verified. |
| ACCEPTED | Independent trusted authorization passed; execution is not yet observed. |
| RUNNING | The corresponding workload job is actually running, not just the workflow. |
| CANCELLED | GitHub cancelled a run before execution with evidence no workload job started. Cancellation after possible execution describes GitHub only; reconcile the device outcome separately. |
| COMPLETED | Observed terminal success from the actual execution job; where it delegates to a hosted workflow, use the downstream run and its actual receipt instead of successful dispatch alone. |
| FAILED | Trusted rejection or authoritative terminal failure; distinguish rejection before execution from execution failure. |
| UNKNOWN | Missing, ambiguous, or conflicting evidence after possible execution. Reconcile through the existing read-only receipt and device transaction path; never resend on uncertainty. |

An audit-only Candidate Handoff emits its own read-only verification receipt,
not execution tracking or delivery authorization. A cancellation or overflow
can occur before the tracker runs, so absence of a tracker comment is never
proof of successful admission or non-execution. No automated retry.
