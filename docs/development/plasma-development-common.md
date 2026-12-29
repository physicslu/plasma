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

## Execution permissions and evidence

**Execution Identity (Path 2 and Path 3).** Authorization, Execution Path,
Execution Identity and OS Permission are separate decisions. An Owner-approved
Work Order authorizes the bounded operation; Path 2 selects deterministic CLI
and Path 3 selects Codex. Both default to the existing non-root Runner identity.
An explicit `execution_identity: owner` in an authenticated, digest-bound
Path 2 operator Work Order lets the trusted Dispatcher select Owner Context
for its exact reviewed script and argv, from event main or an authenticated
open same-repository Owner PR HEAD. Absence means Runner. A Path 3 Work Order may independently request the
[bounded owner_ppu operation](plasma-path3-codex.md) in the same Dispatcher
before Codex starts. Only its fixed plasmactl commands use Owner Context.
Codex remains Runner and cannot supply or change those commands.
The selected identity never follows from a tool name. The installed non-root
sudo delegation changes the Linux account for that one command; it never
changes Codex's identity. Actual Linux DAC, Docker and service permissions
still decide whether the command can run. A sudoers grant alone is neither Work Order authorization nor evidence of
successful execution.

Ordinary Owner operator CLI uses the fixed clean detached
`worktrees/operator/` source, prepared as Owner from the canonical Git object
store at the authenticated main or PR HEAD. It never executes the Runner's
private checkout. The canonical Control Station maintenance CLI and
deterministic Z2 release Kit Docker acceptance retain their separate main-only
source and artifact rules: the former uses `worktrees/deploy/`; the latter
uses the existing trusted Actions artifact admission and Kit verifier, then
mounts only verified Kit bytes and trusted-main test fixtures read-only in a
disposable, offline ARMv7 container. The ordinary PR approval does not extend
either specialized operation. An unavailable sudo delegation fails before the intended operation.
The receipt records selected identity, source/artifact hashes, actual exit
status and the validated functional result. A failed container preserves only
a fixed sanitized reason and output hashes. Hosted simulation is software
evidence, never physical HIL.

The Codex workspace-write sandbox controls the Codex child. It does not grant
Linux OS permission and may block sudo through NoNewPrivs. A trusted Dispatcher
Owner command is a separate bounded process outside that child; do not relax
the whole Codex sandbox to obtain Owner access. CPU-only Bubblewrap and
hardware, transaction and recovery guards retain their own boundaries.

**SEPC-01 — shared execution permission contract (normative, Path 2 and Path 3).** This contract governs the use of existing capabilities; it neither provisions permissions nor adds a Work Order schema, executor, approval gate or deployment route.

| Resource role | Default access policy |
| --- | --- |
| Execution User | Existing non-root execution identity; operate only within the selected Path and approved task. |
| Canonical owner checkout | Read-only observation unless separately authorized; use the candidate workspace for development. |
| Candidate Workspace | Existing executor-owned workspace for scoped edits, tests and temporary evidence. |
| Deployment Archive | Use the existing authorized archive access; preserve immutable artifact identity and do not overwrite historical releases. |
| Temporary Evidence | Use the existing executor-owned workspace or designated writable staging area and current evidence collector. |
| Owner Evidence Archive | Preserve historical evidence; publish only through the existing explicitly authorized owner/archive mechanism. |
| Service Owner / Device Account | Use only the existing role-specific maintenance or device route admitted for the exact operation. Protected operations retain their executable guards. |

**Resolve access before the operation, not after an avoidable stop.**

1. Bind the approved operation, source, executor, target, resource role and expected evidence. Resolve actual account and path mappings from existing trusted local configuration; never infer authority from a role name, group membership, prior task, or sandbox selection.
2. Before the first mutating operation, select a fresh per-run writable evidence destination compatible with the existing collector. Verify the required access as the effective execution identity (including parent traversal, destination ownership and any applicable sandbox). Check only resources needed for the current task; reuse valid source/artifact evidence.
3. If a preferred evidence destination is not writable, use an existing permitted writable staging location that satisfies evidence and recovery needs, then archive through the existing authorized mechanism. An optional archive path is not an execution prerequisite when equivalent evidence can be preserved. Do not weaken a mandatory transaction journal, receipt, integrity check or recovery record.
4. For a resource requiring another identity, use only a pre-existing, operation-specific owner delegation explicitly covered by the approved scope and selected Path. OS permission alone does not authorize switching accounts, running candidate code as the owner without an authenticated exact-source Owner Work Order, bypassing a sandbox, or widening a fixed CLI route. Do not modify ACLs, ownership, sudoers, groups or sandbox configuration to recover from a denial without separate authorization.
5. Continue the approved task when the access issue is safely resolved before mutation. Stop and report a real blocker only if no authorized equivalent route satisfies the necessary access or evidence contract, or a mandatory guard denies execution. After a mutation may have started, reconcile the exact transaction first; never retry an unknown outcome to work around a permission error.
6. Preserve actual commands, effective execution role, exit status, sanitized error detail, source/transaction correlation and functional result in the existing evidence mechanism. Keep sensitive raw evidence in authorized local storage. An executor exit zero is not functional acceptance. Distinguish pre-operation NOT_RUN, observed FAIL and OUTCOME_UNKNOWN.

**Public policy, private configuration.** Use abstract roles for newly published environment mappings and evidence in public source, PRs, Issue/Work Order text, Actions output and artifacts. Keep actual account/group identifiers, numeric identities, private absolute paths, permission/delegation grants, internal addresses and credential details in existing protected local configuration/evidence. Existing approved, nonsecret public contract references may be retained and cited as necessary to describe the canonical operation; their publication neither proves current permissions nor authorizes disclosure of additional environment mappings or sensitive evidence. This clause does not require retroactive rewriting of existing contracts or authenticated Work Orders, and does not exempt previously published sensitive data from appropriate security remediation. Use public source-relative paths and artifact/transaction identities only where suitable for publication. Never publish credentials, raw permission dumps, private session logs or unsanitized command output. Do not weaken existing redaction to improve observability. Review public-bound evidence before publication, preserve restricted originals locally, and report a sanitized failure reason rather than disclosing its private configuration.

**Fixed Work Order clause:** Include the following in the existing objective/acceptance text when authoring a new SWPC Work Order or materially revising one under the existing Gate 1 rules (no new schema field). Preserve already valid Gate 1 authorizations, exact Work Order bytes, source bindings and digests; do not amend, reissue, reauthorize or invalidate an approved Work Order solely to insert this clause. Apply compatible access/evidence practices within the existing approved scope and executable guards; a material scope change still requires revised Gate 1:

> Apply SEPC-01. Resolve actual resource roles using trusted local configuration. Prepare a permitted per-run evidence destination before mutation; use an existing authorized equivalent staging/archive route for ordinary path-access denial. Use only the selected Path's operation-specific authorized identity and delegation; do not change permissions or bypass guards. Continue in-scope work if resolved before mutation. Reconcile uncertain outcomes without resubmission. Preserve sanitized command/result/error evidence and report a genuine unresolved blocker without publishing private configuration.

For a fixed Path 2 command, the clause describes the pre-authorized invocation and existing collector; it does not grant autonomous shell execution or retry. For Path 3, it guides the scoped executor's evidence preparation and access resolution; it does not grant a new privilege. Gate 1 and Gate 2 remain governed by root AGENTS.md.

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

Only `image + binary` normalization is implemented today; Intel HEX is decoded by the Programmer of a physical PPU (#2015). Unsupported type/format combinations must fail closed until a real parser/consumer is implemented and validated.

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
bash tools/engineering/cloud/codex-cloud-setup.sh
bash tools/engineering/cloud/codex-cloud-test.sh
bash tools/engineering/cloud/codex-cloud-maintenance.sh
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

### SWPC workspace layout

The SWPC project root defined in [AGENTS.md](../../AGENTS.md) contains only:

| Path | Owner and use |
| --- | --- |
| `repo/` | Canonical owner checkout, kept clean on main; no mutation without separate authorization. |
| `worktrees/` | All new SWPC worktrees (not `/tmp`). `worktrees/deploy/` is the shared, SHA-pinned Control Station deployment source; `worktrees/operator/` is the fixed source for ordinary Owner Path 2 CLI. Serialize maintenance through the existing `plasmactl` entrypoint. |
| `build/`, `cache/`, `tmp/` | Manual one-off operator builds, cache and temporary files respectively. |
| `deploy/`, `evidence/`, `backup/` | Archive Root (write only through `scripts/product-release.py archive`), authorized evidence and read-only backup respectively. Never store a source worktree in the Archive Root. |

Do not add a symlink to the project root or its parents. Dispatcher and
automated FPGA builds (`scripts/plasma_vivado_host_build.py`,
`tools/build/pl/plasma_swd_host_build.py`,
`tools/build/pl/plasma_multi_protocol_host_build.py`) keep their existing
workspace Git-ignored `pl/build/` outputs; do not redirect them into the
project root. Archive retained outputs with `scripts/product-release.py archive`.

### Z2 target / hardware validation

Z2 owns embedded runtime, PS/PL integration, FPGA loading, target-interface behavior, electrical behavior and hardware validation. Follow the placement boundary in [AGENTS.md](../../AGENTS.md), the [OpenOCD PS architecture](../architecture/ic-support-openocd-plan-executor.md) and the [current SWD selection](swd-legacy-path-retirement.md). Existing architecture-contract CI must reject placement drift.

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
