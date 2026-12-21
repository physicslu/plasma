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

### ATC-01 decision record — Engineering Candidate Kit remains denied

**Owner review checkpoint, not an admission contract or deployment permission.** Production Release admission is unchanged. Engineering Candidate admission is not implemented.

The Issue #981 Work Order is authenticated by trusted main. For the existing Runtime Kit handoff, the dispatcher requires `pr_number=0`, then invokes the trusted verifier against GitHub's run and artifact metadata. That verifier requires a successful canonical main release. Only an admitted artifact is downloaded; the existing verifier then checks ZIP bytes, sidecar and Kit Manifest before the normal `plasmactl ppu update` transaction. Reference: [actual producer rejection](https://github.com/physicslu/plasma/actions/runs/50736094018/job/156560736424) for Artifact `17406666876` from Run `50725105848`: `RUN_PROVENANCE_DENIED`, exit 2; verified Kit delivery and CLI execution skipped.

A canonical same-repository PR, exact head, workflow filename, successful run, artifact ID and matching digest still do not prove who controlled the build checks. The PR release workflow uses the PR merge checkout for packaging and clean-install tests and invokes repository-local reusable workflows. Its Kit can accurately report the PR merge build SHA without supplying qualification evidence independent of that checkout. At the consumption boundary, general Owner operator execution can run a PR-sourced CLI; that route is not suitable for binding a candidate Kit to an exact test PPU. Keep both boundaries fail-closed. Do not use `--kit` as an alternate handoff around provenance.

Least-scope design for review: reuse the existing release workflow, GitHub-hosted build isolation, trusted Dispatcher, Kit verifier and deployment transaction. Separate candidate build inputs from the release workflow and acceptance logic rooted in protected `main`. The trusted side must produce and verify the binding independently, without passing protected credentials or a proof-writing capability to the candidate build. Reauthenticate the same-repo Owner Work Order and re-read the open PR immediately before handoff, rejecting changed HEADs; prove the build commit is the approved HEAD or the CI merge commit with independently verified base and head parents. Bind the canonical repository, trusted workflow/ref, successful run, exact Artifact ID and ZIP digest, verified inner tar and Manifest, and authorized test PPU. Execute the fixed canonical main `plasmactl ppu update` against the bound target and existing journal, not a candidate-sourced client. Do not infer physical readiness, electrical isolation or hardware authorization from this process.

The Draft now implements a non-deploying verification path. An Owner-only main Z2 Release inspection publishes the static JSON evidence as `plasma-candidate-inspection-<run_id>`; this does not issue a deployment or release receipt. For an authenticated Issue #981 Path 2 `cpu-only`, `host-only` Work Order, the fixed script selector is `scripts/plasma_trusted_z2_ci_artifact.py` with argv beginning `candidate-handoff-audit`, followed in order by the target PPU, base SHA, build SHA, candidate Run ID, candidate Artifact ID, candidate ZIP SHA-256, inspection Run ID, inspection Artifact ID and inspection ZIP SHA-256. The Work Order also pins the PR number and exact HEAD. The trusted hosted Dispatcher fetches both ZIPs and canonical GitHub metadata without a candidate checkout, re-reads the live PR close to verification, and matches the protected producer's exact main SHA to the Dispatcher main SHA. The software receipt is non-deliverable; no SWPC worker, `plasmactl ppu update`, or hardware starts. This audit is not a substitute for an activated delivery path or physical acceptance.

For protected offline functional evidence, set
`candidate_kit_functional_acceptance=true` on the same first-attempt, owner-only
main dispatch with a valid `candidate_kit_inspection` pin. The main-owned
ARMv7 fixture runs the verified Kit inside a disposable, offline GitHub-hosted
container with read-only inputs; no deployment credential, candidate checkout,
SWPC worker, or PPU is involved. The distinct
`plasma-candidate-functional-acceptance-<run_id>` artifact proves offline
installation only and still records `delivery_authorized=false`. The same
host-only `candidate-handoff-audit` accepts either protected evidence artifact
with its exact ID and digest; a successful functional audit labels
`evidence_kind=functional`. Neither constitutes independent producer provenance,
delivery, or Runtime update authorization.

The remaining protected build and live consumption integration has not been accepted. No new deployment entrypoint or human gate is proposed. After that design is approved and its implementation is separately merged, obtain a new candidate artifact through the trusted path: existing PR CI artifacts are not retroactively trusted. Preserve Production Release behavior, A01 Electrical Safety, and the existing no-resubmit-on-unknown rule.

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
