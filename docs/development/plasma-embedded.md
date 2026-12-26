# PLASMA — Embedded / PPU Engineering Contract

> Domain-specific contract. Read with [AGENTS.md](../../AGENTS.md) and [Common](plasma-development-common.md) for Z2 Linux, PS runtime, OpenOCD and device operations.

## Scope
- Z2 Linux, PS runtime, native OpenOCD, WordPort/Remote Bitbang, PS drivers, MMIO, PPU services, hardware ownership and recovery.
- Live OpenOCD and bit-level SWD execution belong on Z2 PS, not SWPC. PL performs the DUT electrical interface.
- Before any real hardware action verify current boot/source, paired image identity, permissions, owner/lease, electrical conditions and Golden recovery.
- Keep credentials private; no privilege escalation or sudoers changes. Use actual Linux permissions and protected Root guards.
- Changes to PL registers or ABI also load [FPGA](plasma-fpga.md). Changes to Gateway/Manager-facing API also load [Manager](plasma-manager.md).
- Record authentic PASS/FAIL/NOT_RUN; host-only tests cannot establish real programming qualification.

## Z2 production direction

Z2 is the intended embedded PPU controller/runtime, not a clone of the integration workstation.

Expected runtime responsibilities, subject to validation:

```text
Embedded Linux
Python Plasma runtime
PYNQ / FPGA runtime
Plasma Server / API layer
FPGA bitstream + HWH
configuration / target definitions
production Web assets or selected Web runtime
system services
logs / diagnostics
```

Development-only components such as Vivado, pytest, npm build tooling, source-control credentials, and developer SSH keys should not automatically be included in a production image.

Before standardizing a Z2 Python environment, verify compatibility with PYNQ/XRT first.

## Hardware validation evidence boundary

Mock/software validation does not prove Z2/FPGA/OpenOCD/real-target behavior.
How many Batches a change needs, the fixed workloads, gates, stop conditions and required records are in the [Hardware Validation Policy](../testing/hardware-validation.md).

## SWD operation outcomes

Each Flash attempt opens a fresh Site Worker session and PS-local OpenOCD
process. The native `ps_owner` retains the FPGA reload fence, per-Site lock,
same-boot image and Site/MMIO checks, and resource release. The Worker checks
current external ownership at every admission. A prior Job failure alone does
not block a Site. An existing `site<N>.sealed` marker or an operation whose
SAFE_OFF and owner release cannot be proven still blocks admission. Existing
markers require the evidence-backed operator recovery procedure; they must
not be deleted or ignored as part of this software migration. A verified
SAFE_OFF failure is returned to PPU Job policy for bounded retry.
The root Site Worker unit grants only `/dev/mem rw` for the native MMIO path;
its other systemd isolation and native Owner checks remain in force.

The Site Worker verifies a sealed Site by itself, at most 3 times (#1956). Only
if `sealed_sites` in the PPU status still names a reason, do it by hand. For a
pre-existing seal, first run the read-only `ppu_site_recovery.py
diagnose <site>` and inspect the marker and owner state. At a separately
authorized maintenance execution, stop the Worker, prove no Runtime lease,
OpenOCD process or admission record, run `recover <site> --operator <name>`
to verify SAFE_OFF and archive the marker with its evidence, then restart the
Worker and check fresh admission. Any unproven check leaves the seal in place.
The evidence is durable before the marker is removed; go on only after
`RECOVERED`, and run the same command again after an interruption.

## Z2 SSH/sudo and hardware recovery boundary (normative)

The owner-approved Gate 1 scope is an execution assignment, not a new planning request. The executor must perform authorized work or report a real blocker; Gate 2 remains solely for merging. Path 3 Codex-specific execution and sandbox details live in [Path 3 contract](plasma-path3-codex.md). Path 2 fixed-CLI capabilities live in [Path 2 contract](plasma-path2-cli.md).

**Z2 development SSH/sudo authentication:**

- The standard PYNQ-Z2 development-image SSH account is `xilinx`.
  A factory-image account name is not an authorization token. Resolve the
  actual target hostname/IP from current, owner-authorized lab config;
  never guess a network target or select another device solely by hostname.
- The SSH password and (unless explicitly different) sudo password come
  from the owner's approved **local** credential source, not from Git.
  Canonical per-user file on the **integration host**:
  `~/.config/plasma/z2-login-smoke.json` containing
  `ssh_host`, `ssh_username`, `ssh_password`, and optional
  `sudo_password` only if Z2 sudo differs from the SSH password.
  Both Path 2 and Path 3 consume this exact same worker-local credential source.
  `z2-login-known_hosts` is the separately pinned **public host key**, not
  an alternate credential. Legacy `z2-dev-credentials.json` is no longer an
  execution fallback; migrate and retire only after verified continuity.
  The file/directory must be owner-only (`0600`/`0700`), outside the
  repository, never committed, copied to a PR/CI artifact, logged, printed,
  or transmitted to unrelated endpoints. A password reused for SSH and
  sudo is acceptable for this owner-authorized lab prototype.
- The owner has authorized the agent to use the supplied development-board
  credentials for bounded PYNQ-Z2 SSH/sudo HIL within the approved Gate 1
  scope. **Do not introduce a redundant manual sudo approval.** Prefer
  existing SSH agent/key or owner-approved credential store when usable;
  otherwise read the local secret in memory and feed sudo through stdin
  (e.g., `sudo -S`), never via shell arguments or a committed script.
  Redact secrets from errors and logs. Never edit sudoers to avoid a prompt.
- If the approved credential store is absent but the owner supplied the
  credential in the agent's active authorized session, initialize/use the
  private store without asking again. If the credential genuinely is
  unavailable to the execution environment, request it **once**, as a
  concrete access blocker, rather than looping through failed SSH/sudo
  preflights. Do not assume a chat secret magically appears on the host.
- Agent permission/sandbox boundaries still apply. A text prompt or
  stored credential cannot create SSH access or override a real sandbox
  denial. Never state that a physical action ran unless it was observed.

**Default end-to-end Z2 prototype-HIL sequence, when hardware execution is
within the approved task:** safely synchronize code, identify actual board
and known-good candidate/recovery artifacts, perform one bounded
Development Mode preflight, obtain the authorized root channel, perform
supervised candidate load, and check its new-build identity, then run the
functional tests within the approved scope. After a genuine successful FPGA Download receipt and confirmed
same-boot ownership and safe PL/electrical state, **Keep Loaded is the normal
default**; later Identity/ABI or DPIDR PASS, FAIL or NOT_RUN is a separate test
outcome and is not a Restore trigger. On functional failure stop further DUT
operations, close/reap active tools and retain the Image for debugging only
while electrical state and hardware ownership remain safe and known. Retain
qualified Golden recovery before load; invoke protected Restore only on an
explicit selection or documented fault-recovery need. UNKNOWN, failed load,
unsafe/in-flight state or unreaped owner must fail closed without blind retry.
Publish actual load, test and optional recovery receipts; never claim a
promised automation is already implemented. If current tooling stops at
preflight or live-MMIO primitives, implement/stage only the minimal bounded
orchestration path already in the approved scope; do not misrepresent those
tools as a one-command hardware runner.

Stop on genuine ownership, artifact, electrical, recovery or access
hazards. Distinguish *candidate loaded*, *functional PASS* and, when Restore
was invoked, *Golden recovered*; report each only when actually observed.

## Programming operations (one Job, `operations` list)

Erase / Program / Verify run as ONE `programming` Job with an ordered `operations` list (one Job ID, lease, Job Binding and receipt); `read` is an independent Job; `flash_cycle` is retired and rejected by current admission. Normative detail: [OPF Programming Operations v1](../architecture/opf-programming-operations-v1.md). Host-only tests are not a hardware qualification of any operation.

Completion Policy (Programming Profile v2 Phase 2, Host-only, not deployed): the ABI-v5 adapter no longer ends every session with `reset run`. The Worker `run` request may carry `finalization` (programming only); the adapter declares `finalizations` and the Worker refuses an undeclared one before the operation guard (`FINALIZATION_UNSUPPORTED`). Receipts carry `finalization: {requested, execution, observed_target_state}`; the adapter reports `NOT_OBSERVED` because it cannot see the target after `shutdown`. A failed `reset` after every step is `FINALIZATION_FAILED` with the Flash evidence kept (`TransportFailed`-equivalent safe FAIL, never a Site seal). Real OpenOCD/DUT behaviour is NOT_VERIFIED until Site HIL.

Programming Profile v2 Phase 3 (Host-only): a user Profile reaches the PPU only as Route fields of its Active Set (Flash window, operations, `transport_settings.clock_hz`, `completion`) plus, when it carries an electrical reference, `plasma-programming-profile.json` in the programming-profile package. SiteManager admission re-derives the Profile (`profile_from_resource_set` refuses a non-canonical or disagreeing document) and hands the Plan's `provider_settings` to the Site interface with the admitted Binding; the C-3 Worker keeps reading the SWD clock from the verified Bundle Flash Profile (ABI-v5 `adapter speed`). The Mock interface records `provider_settings` in its result. No new Worker protocol field.
