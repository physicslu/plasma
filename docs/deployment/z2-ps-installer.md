# PYNQ-Z2 PS Release Kit and Managed Acceptance

> **Start here:** [PPU deployment start page](ppu-deployment-start-here.md) defines the current PPU deployment route; the `z2-ps` release-kit installer is the internal executor of Route A (product deployment), not a separate route.

Status: **PS-only release-kit implementation with P3 controlled Site Desired runtime activation wiring; every deployment candidate still requires real Z2 qualification**

> **Scope and authority:** This document describes the Z2 **PS release-kit and managed acceptance** path, not blanket authorization for production deployment or physical DUT/FPGA operations. The currently approved deployment mechanism and credentials must be verified against the active PPU Deployment Engine and root [AGENTS.md](../../AGENTS.md); any SSH-based diagnostic or installation examples here do not establish SSH as a required production deployment transport. Preserve the separately approved Factory Recovery boundary.

## Purpose

The Z2 PS deployment path turns a clean PYNQ-Z2 image into a Plasma PPU PS node without compiling Plasma or CPython on the board.

```text
GitHub Actions
  -> build qualified ARMv7 Plasma Python candidate
  -> reuse (or rebuild only on changed compile inputs) the pinned Unified ARMv7 OpenOCD engine
  -> build canonical ppu/linux/armv7l release
  -> assemble source-tree-independent Z2 PS kit
  -> Actions artifact

Clean PYNQ-Z2
  -> verify/install Plasma-owned Python below /opt/plasma/python
  -> verify/install immutable PPU release
  -> systemd Server + Gateway + bounded runtime-activation helper
  -> local read-only readiness (GET only: health + G13 challenge bound to this Bootstrap)
  -> Manager signed PS loopback (controller-authorized, G13)
  -> Control Station Add PPU / Validate & Enable
  -> Save Site Desired
  -> controlled Runtime Activation when required
```

The PS profile does **not** load an FPGA bitstream, access PL, change target power, or program a real IC merely by deploying or activating configuration.

## Evidence boundary

A clean separation remains mandatory:

```text
GitHub CI = source / package / software validation
Real Z2   = install / systemd-DAC / runtime / physical-host validation
```

A CI PASS must never be reported as a Real Z2 PASS.

> **Verification checkpoint:** The examples below include `scripts/plasmactl install z2-ps` / `deploy z2-ps` and describe release-kit behavior. Before treating them as current operator instructions, reconcile those exact commands against the active `scripts/plasmactl` implementation and PPU Deployment Engine transaction/rollback tests. Until verified, this document is a PS release-kit reference, not proof of the current SWPC→PPU production transport.

> **Source-backed CLI clarification (Gate 1):** `scripts/plasmactl` dispatches the `z2-ps` profile to `utilities/plasmactl/backends/plasmactl-z2-ps`; the backend implements `install`, `deploy`, `verify`, and `status` commands. This confirms the documented **local Z2 PS release-kit CLI exists (kit-local `scripts/plasmactl-z2-ps`)**, but does **not** prove the newer single SWPC→PPU Deployment Engine has replaced every legacy SSH engineering path. The separate [unified deployment Gate 1 contract](../architecture/ppu-unified-deployment-gate1.md) explicitly records partial Host-only convergence and a remaining on-device installer gap. Keep these two lifecycle claims separate until independently qualified.

## Release identity and Python ownership

PPU Release Identity v2 remains mandatory:

```text
product_version = <product version>
full git_sha    = <40-character Plasma source SHA>
release_id      = <version>-<first-12-git-sha>
artifact_sha256 = <exact PPU archive digest>
```

The Plasma Python artifact has a separate runtime identity and lives only below:

```text
/opt/plasma/python/<version>/
```

OpenOCD is the **Unified PLASMA OpenOCD Engine** (ADR-0011): upstream
`5088db4c` (`0.12.0+dev`) + the `plasma_swd` ABI 5 Native Adapter Driver +
`plasma_*` extension CFG + the Site Admission script, one immutable,
content-addressed directory per engine:

```text
/opt/plasma/programming-engines/openocd/<engine_id>/   (plasma-runtime.json = v3 manifest)
```

The Kit carries exactly the engine pinned in
`release/plasma-openocd-engine-artifacts.json` (ARMv7). Install and deploy
(`plasmactl install|deploy z2-ps`, and therefore the Manager HTTP deployment)
run `openocd-runtime.py install` (the single engine installer, Manifest v3
only: sidecar, internal hashes, payload digest, ELF arch, safe members; an
identical installed engine is reused; any non-v3 artifact
(`OPENOCD_ENGINE_NOT_UNIFIED`) or a tampered install is a structured
pre-install refusal, exit 3, `mutation=false`). The
deployment transaction then selects the Kit engine for the Site Worker in
`/etc/plasma/site-worker-engine.json` (root-owned; `ppu_site_engine.py` is its
only writer). The previous selection record (full bytes + SHA-256) is kept in
`/var/lib/plasma-bootstrap/deployment-engine-selection.json` under the same
lock and transaction id, and is restored when activation rolls back, fails or
was interrupted. An unchanged engine (Runtime-only upgrade, same-release
redeploy) is neither reinstalled nor reselected. The SWCLK in the record is
kept across an engine switch (first selection: 2000 kHz).

The engine links `libgpiod.so.2`, `libusb-1.0` and `libudev` from the OS. The
retired Generic engine (`0.12.0-9ea7f3d647c8-*`) is no longer built, shipped
or required, and `install/openocd-runtime.json` is no longer written or read;
existing directories are kept for explicit rollback/evidence only. Current
`ppu_site_engine.py` selects only Manifest v3 engines; rolling back to a
pre-Unified Runtime restores that Runtime's own control plane and the previous
selection record bytes (transaction rollback, or redeploying that Runtime's
Kit and selecting with its own tool). `plasmactl status z2-ps` shows the selected
engine identity, version, binary digest and driver ABI; `plasmactl verify
z2-ps` fails when the selection is not loadable.

The Gateway diagnostic `POST /api/engineering/diagnostics/openocd-control-plane`
runs the selected engine with the fixed dummy adapter and Tcl `version` only
(no SWD/JTAG, PL, target power or flash).

PYNQ continues to own System Python. Bootstrap tooling remains Python-3.10-compatible; Plasma Server, Gateway and helper use the isolated Plasma interpreter and never replace `/usr/bin/python3` or the PYNQ venv.

## Unified OpenOCD engine reuse in CI

The `plasma-openocd-engine` job of the Z2 PS release workflow never recompiles
an unchanged engine. It first requires the engine's compile identity
(`build_inputs_sha256` of `release/plasma-openocd-engine.json`) to equal the
pin, then reuses, in order: the pinned artifact itself (cache key = pinned
`artifact_sha256`; no compile, no repackage), the sealed compile of the same
`build_inputs_sha256` (repackage only, in the digest-pinned image), and only
when neither exists compiles. Every path is verified and must pass `check-pin`
against `release/plasma-openocd-engine-artifacts.json`; the Kit job checks the
pin again and requires exactly one engine. Only `main` pushes (or manual `main`
runs) write caches. A cache hit is software evidence only.

## GitHub-built Z2 PS kit

Workflow:

```text
.github/workflows/z2-ps-release.yml
```

Actions artifact:

```text
plasma-z2-ps-kit-<release-id>
```

After extraction:

```text
plasma-z2-ps-kit-<release-id>/
├── SHA256SUMS
├── scripts/
│   ├── plasmactl
│   ├── plasmactl-z2-ps
│   ├── ppu-z2-installer.py
│   ├── z2-python-runtime.py
│   └── openocd-runtime.py
├── artifacts/
│   ├── plasma-python-<version>-linux-armv7l.tar.gz
│   ├── plasma-python-<version>-linux-armv7l.tar.gz.sha256
│   ├── plasma-openocd-<runtime-id>-linux-armv7l.tar.gz
│   ├── plasma-openocd-<runtime-id>-linux-armv7l.tar.gz.sha256
│   ├── plasma-ppu-<release-id>-linux-armv7l.tar.gz
│   └── plasma-ppu-<release-id>-linux-armv7l.tar.gz.sha256
└── docs/
    └── README.md
```

The canonical **single-file** `ppu-z2-installer.py` contains release verification, the Z2 installer and P3 runtime-activation integration. It no longer dynamically loads a sibling installer core or modifies a module's global functions. The kit is invalid without the file; CI compiles it under Python 3.10, verifies its `SHA256SUMS` entry, and executes the verified installer.

The Z2 does not need Git, npm, Node.js, Vite, a Plasma source checkout, a compiler, or a local CPython build to consume this kit.

## PPU release verification before mutation

The installer boundary verifies at least:

1. detached PPU archive SHA-256;
2. safe canonical `tar.gz` structure under `plasma-release/`;
3. regular files/directories only and safe extraction limits;
4. exact internal `SHA256SUMS` file set and digests;
5. full source identity and `ppu/linux/armv7l` target;
6. PPU runtime identity (no Device Catalog / IC Support is required; a legacy release that still ships them is tolerated, never required);
7. closed hardware boundary;
8. explicit Plasma-owned ARMv7 final Python >=3.11;
9. Server/Gateway canonical configuration identity;
10. the bundled same-commit control plane (`runtime/control-plane/`, PR-B Full-Copy): exact file set and SHA-256 from `control-plane-manifest.json`, the required Bootstrap / Site Worker / Adapter files, and one Site Worker protocol shared by the Runtime client (`plasma_interfaces/site_worker_c3.py`) and the bundled Worker (`ppu_site_worker.py`, currently `plasma.ppu.site-worker.v3`);
11. the bundled Adapter driver ABI against the selected engine (`/etc/plasma/site-worker-engine.json`), when one is selected.

A release without the control plane (`RELEASE_CONTROL_PLANE_MISSING`), with a Runtime/Worker protocol split (`RELEASE_SITE_WORKER_PROTOCOL_MISMATCH`) or with an unsupported Adapter ABI (`SITE_ADAPTER_ABI_INCOMPATIBLE`) ends `verify_failed` before anything is mutated.

P3 packaging separately verifies the wrapper/core bootstrap pair instead of assuming the repository source tree will be present on the appliance.

## Filesystem and service boundary

```text
/opt/plasma/
├── python/<python-version>/
├── programming-engines/openocd/<engine_id>/
├── releases/<release-id>/
├── current -> releases/<release-id>/
└── install/
    ├── python-runtime.json
    └── last-install.json

/etc/plasma/ppu.yaml
/var/lib/plasma/
/var/log/plasma/
/etc/systemd/system/plasma-server.service
/etc/systemd/system/plasma-runtime-activation.service
/etc/systemd/system/plasma-web.service
```

Canonical configuration ownership remains:

```text
/etc/plasma           root:plasma   0770
/etc/plasma/ppu.yaml  plasma:plasma 0640
```

Plasma Server can read the canonical configuration but has no configuration-root write boundary. Plasma Gateway retains the narrow `/etc/plasma` write boundary required for same-directory temporary-file creation plus atomic `os.replace` when persisting Site Desired state.

P3 adds a root runtime-activation helper, but not a generic root control service. Its contract is intentionally narrow:

```text
transport      local AF_UNIX only
request        restart_server + expected ppu_id + bounded quiesce TTL
allowed target plasma-server.service only
shell          none
arbitrary unit none
filesystem API none
```

The helper is `PartOf=plasma-web.service`; Gateway `Requires=` it. It is not independently enabled after the deployment transaction, avoiding a post-commit helper-enable failure that could otherwise leave a partially activated release.

## First install versus upgrade

A first install creates each PPU's declared Site topology, disabled, in its own `/etc/plasma/ppu.yaml`. The installer accepts `--site-count N` (1..8, default 8), forwarded through the existing deployment coordinator. It derives the concurrency ceiling from that same count; `max_supported_sites: 8` remains the capacity ceiling, not the number of configured Sites:

```yaml
server:
  max_supported_sites: 8
  max_concurrent_jobs: 2

sites:
  - {id: 1, enabled: false, interface: "mock"}
  - {id: 2, enabled: false, interface: "mock"}
```

This example is a 2-Site PPU. A 1/4/8-Site fresh install generates exactly 1/4/8 Site entries and matches the concurrency limit. `enabled` remains independent. The Bootstrap API / unparameterized factory deployment currently defaults to 8 and does not infer actual physical Site count. Other topologies must be explicitly provisioned. No new configuration store or hardware-verification dependency is introduced.

The Gateway Site desired-state path (`POST /api/settings/sites/{id}` with a
strong `If-Match` ETag, then runtime activation) edits **existing** Sites
only, so every Site the PPU supports must exist in the canonical file. A
disabled Site executes nothing; `site_id` stays one-based and `SITE0` remains
invalid.

An **upgrade is different**. Existing `/etc/plasma/ppu.yaml` is persisted product state and may contain operator-approved Site Desired records. P3 therefore preserves the existing canonical file. The single exception is a one-time migration: a file whose only Site list is the exact former first-install line `sites: []` gets that line replaced by the disabled default Sites above (evidence: `site_desired_state.empty_sites_migrated_to_defaults`). Any other Site list is preserved byte for byte.

An upgrade also **restarts** `plasma-server.service` and `plasma-web.service`
in one transaction after `enable --no-reload` (DPS-04: one call, without the
implicit ~3.5 s reload of each `enable`), so the health check observes the new
release. Identical unit files are not rewritten; a changed unit file is
reloaded once by the explicit `daemon-reload` before any restart. Before activation the Bootstrap deployment takes the
running Runtime's bounded TTL quiesce (`quiesce`, 60 s); it is refused while any
Site executes, and the upgrade then ends `verify_failed`
(`runtime_quiesce_denied`) without mutating the installation.

## IC Catalog / IC Support (not shipped)

Since OPF S5 / PR-C1 the Runtime kit ships **no** IC Support or Device Catalog
data, and neither `plasma-server.service` nor `plasma-web.service` sets
`PLASMA_IC_SUPPORT_ROOT` or `PLASMA_DEVICE_CATALOG_MANIFEST`. Execution is
decided only by the verified Active Bundle v3, device capability,
authorization and hardware safety; an enabled non-mock Site starts without
Catalog data. The PPU Gateway has no Device Selector route (`GET
/api/devices/search` is an unknown route since S5-B); the Device Selector is
owned by Manager (Console consumers migrated in PR-C2). Root, install,
verification and Rollback contracts are unchanged.

## Site Desired versus Runtime

Saving Desired and activating Runtime are distinct transactions:

```text
Browser Draft
  -> Save Desired
  -> /etc/plasma/ppu.yaml
  -> restart_required

Activate Desired Configuration
  -> verify expected aggregate Desired revision
  -> prevent concurrent Desired writes
  -> Server-authoritative quiesce
  -> restart plasma-server.service only
  -> Server reloads /etc/plasma/ppu.yaml
  -> verify same ppu_id
  -> verify same Desired revision
  -> reconcile Runtime
```

Two separate races must be closed:

- **Execution race:** SiteManager checks active execution and establishes the runtime quiesce gate under the same authoritative execution lock used for Job admission. A new Job cannot slip into the idle-check-to-restart window.
- **Desired-state race:** the canonical Site configuration controller marks runtime activation active before checking the aggregate Desired revision. Site Desired writes fail closed until restart/reconciliation ends. A stale activation request therefore cannot silently restart the Server after a newer Desired write wins.

The quiesce lease has a bounded TTL and expires automatically. Gateway/helper failure must not create an indefinite admission lock.

Protocol v3.3 still hides dormant interface bindings for disabled Sites. A successful restart can therefore reconcile to `partially_observable`; the UI must not invent evidence and call that state fully proven `in_sync`.

## Deployment activation and rollback

The release transaction remains side-by-side and rollback-oriented:

```text
verify everything
  -> copy immutable <release-id>
  -> snapshot canonical config + owned units + config-root metadata
  -> preserve existing ppu.yaml on upgrade
  -> write candidate Server/Gateway/helper units (only when changed)
  -> atomically switch /opt/plasma/current
  -> daemon-reload (only when a unit changed)
  -> start Server + Gateway (Gateway pulls helper)
  -> direct/no-proxy readiness
```

**Same-release reuse and repair (DEP-B).** An installed `releases/<release-id>` is reused only when it verifies against its own `SHA256SUMS` and that file equals the verified input's byte for byte; a self-consistent tree with a different identity or payload is refused (`release_staging_refused`, `verify_failed`, nothing active changed). A tree that fails its own `SHA256SUMS` (corrupt, missing, extra or non-regular member) is repaired by the same Update: the verified input is staged, the damaged tree is renamed to `<release-id>.damaged-<ns>` as evidence (never deleted or overwritten in place) and the verified copy takes its place. When that release is the one the Runtime is running, the swap waits for the Runtime quiesce inside activation and the normal restart/readiness/rollback follow. `last-install.json` records `release_tree.action` (`installed`, `reused`, `repaired`). There is no separate Repair operation.

**Plasma Python reuse / repair / replacement (#1817 P2).** Install and Update pass the Kit's Python artifact into the existing Deployment Coordinator. The Python tool verifies and stages; it never swaps an existing tree. Exact payload digests permit REUSE, damaged content produces REPAIR, and different valid content produces REPLACE even when the Python version is unchanged. Candidate preparation does not overwrite `install/python-runtime.json`, which continues to describe the active selection and its last full proof. System and PYNQ Python remain unchanged.

Before activation, the Coordinator durably snapshots the previous Python binding, exact tree paths, control plane/Root code, Runtime configuration/current link, managed unit bytes, ownership/modes and enablement links. Under existing admission, quiescence, Root lock and MMIO fences it stops the exact dependent units/package instances and refuses any remaining or unobservable interpreter consumers. The verified stage is activated by rename; the old tree is retained as `<version>.previous-<transaction>`. The two renames have a recoverable intermediate gap, inaccessible to admitted consumers; they are not claimed as one filesystem exchange. Selection evidence is published only after activation and re-verification. The Protected Root entry reads this root-owned, digest-bound selection; it has no fixed Python version or fallback interpreter.

Interrupted activation is restored from the same Coordinator snapshot before another deployment can proceed. Rollback restores the previous interpreter/binding and compatible code, config, units and engine selection before starting prior consumers. A damaged prior interpreter or unproven restore remains `recovery_required`, never a healthy rollback. Existing authorized Force / device-local recovery preserves unresolved records; it cannot supersede a possible hardware write. No Python journal, updater service or independent recovery engine exists. Historical/preserved trees and referenced snapshots are not pruned by Update.

**Bytecode validity (DPS-04).** The Python tool restores each archive member's mtime on extraction, so the timestamp `.pyc` files built with the pinned artifact stay valid on the read-only installed tree. Without it, every Plasma-Python service recompiles the stdlib it imports on every start (measured on the Z2: 11.4 s of Gateway imports, idle). A tree that is reused keeps its existing mtimes; only a fresh install, repair or REPLACE writes valid ones.

**Normal Update requires no Python stop/move/reinstall procedure.** Use the existing authenticated `plasmactl ppu update` or Console Update. SSH rescue remains explicit maintenance through the same Coordinator, not an automatic fallback. The previous Python pin is available from the published `z2-python-3.12.13-62672f618dd1` release or an independently verified retained archive; an old directory listing or removed historical release ID is not recovery proof.

**Bootstrap / Enrollment units (#1817 P2).** Normal Update uses the verified release's existing factory renderers to install `plasma-bootstrap.service` and `plasma-enroll-boot.service`, preserving the configured Bootstrap address/port and independent system Python. Unit bytes, metadata and enablement links participate in the same durable snapshot/rollback. Changed definitions receive atomic writes and daemon-reload. Enrollment keeps its `Before=plasma-bootstrap.service` and boot-partition condition; Update does not execute `boot-consume` or rerun factory first boot. Bootstrap unit-only changes trigger the existing fenced delayed restart. Its receipt distinguishes installed unit hashes, loaded fragments/ExecStart/dependencies, PID/health and running code. A failed/pending restart prevents POST completion; a process already started after interruption can reconcile the existing receipt without another restart. Software Update still does not load FPGA or clear FPGA journals.

Host-only qualification and failure injection do not establish Z2/systemd, physical P1 migration, FPGA lifecycle, electrical safety or DUT acceptance. Those remain separately authorized physical work.

If activation fails, the previous release, canonical configuration, Server/Gateway units, helper unit and config-root metadata are restored within the owned boundary. On first-install failure, candidate managed files are removed rather than promoted as an installation.

The installer also records explicit evidence that an upgrade preserved existing canonical configuration and that runtime activation uses the bounded helper contract.

### Full-Copy: Runtime + Bootstrap + Site Worker + Adapter (PR-B)

The PPU Runtime release carries the complete Bootstrap control plane of the same commit (the file set is `ppu-bootstrap-installer.py` `control_plane_files()`: Bootstrap service and deployment engine, enrollment/controller, B3 installer pair and policy, asset helpers, Package Action control plane, Site Worker v3, Site engine and the ABI-5 Adapter, Root parser and privileged source-only inputs). The Bootstrap deployment coordinator installs it inside the **same** transaction, lock and journal as the Runtime; there is no second installer:

```text
verify release + control plane + Adapter ABI           (verify_failed, nothing mutated)
  -> stage immutable <release-id>
  -> Runtime upgrade quiesce (refused while any Site executes)
  -> control_plane_installing: durable snapshot of every file to be replaced
       (/var/lib/plasma-bootstrap/control-plane-snapshots/<transaction>/, 0700)
  -> existing Bootstrap installer _copy_scripts into /opt/plasma/bootstrap
  -> verify every installed file SHA-256; write control-plane.json
       (release id, release git SHA, archive SHA-256, Worker protocol, Adapter ABI)
  -> activating: existing install_release (restarts Package control + Site Worker,
       then Server + Gateway) -> readiness
```

Rollback and recovery:

* control-plane copy or post-copy verification fails → the snapshot is restored byte-exact (files that did not exist are removed); Runtime and Worker were never restarted → `rolled_back`.
* Runtime activation or readiness fails → the installer calls the coordinator's `on_rollback` **before** restarting the previous Runtime: snapshot restored, Package control + Site Worker restarted on it, then the previous release/config/units are restored → `rolled_back`.
* any restore or rollback step fails, or the process ends mid-transaction → `recovery_required`. The snapshot is kept; the next deployment is refused and nothing is retried or resent automatically.
* a verified Kit or OS preflight refusal before target mutation → the existing exit **3** contract; Bootstrap records `failed` / `kit_preinstall_refused` only after re-proving unchanged Coordinator journal and `current` release. A subsequent refusal after possible mutation is not a safe preinstall refusal.
* on a managed API Update, the first potentially mutating APT/service command writes the existing Coordinator journal with the API transaction ID and `module: os-provisioning`. Only completed provisioning with consistent package state may advance to the Runtime deployment phase of that same transaction. An interrupted or partially applied OS operation remains fenced; do not automatically reinstall or run dpkg repair. Runtime rollback does not undo distro packages.
* after interruption, the existing Bootstrap recovery closes a queued-but-not-started transaction only when its journal and current-release snapshots still match, or a failed Runtime transaction with its own proven terminal Coordinator receipt. The previous verified Runtime identity is retained and rechecked separately from the failed Update. All other unknown outcomes require explicit recovery; no timeout releases an uncertain deployment.

**Operator recovery of a pre-install refusal recorded as `recovery_required`** (old Bootstrap): stop only `plasma-bootstrap.service`, run `tools/diagnostics/target/ppu-bootstrap-preinstall-recovery.py` as root with the transaction ID and the expected Coordinator journal SHA-256, `current` target and Active Asset Set SHA-256, then start the service. It holds the Coordinator flock, refuses on any mismatch, keeps the original record (and its SHA-256) under `/var/lib/plasma-bootstrap/operator-recovery/`, and atomically records `failed` / `kit_preinstall_refused` with the evidence. It never writes `succeeded` or restores an older record.

Device identity (`/etc/machine-id`), Bootstrap controller/enrollment state, Site seals, the engine selection, FPGA/privileged state and the Active Asset Set are outside the copied file set and are never touched.

Runtime binding: at start the Runtime (`plasma_server.package_actions.from_config`) requires `/opt/plasma/bootstrap/control-plane.json` to name the Active release's git SHA and its own Site Worker protocol, and the loaded `ppu_site_worker.PROTOCOL` to match. Otherwise the Runtime exits (`CONTROL_PLANE_RELEASE_UNBOUND`, `CONTROL_PLANE_RELEASE_MISMATCH`, `SITE_WORKER_PROTOCOL_MISMATCH`), so a new Runtime never runs against an old Worker and a deployment readiness check rolls back.

The deployment result still reports `control_plane.bootstrap_service_restart_required` (unchanged), and since Gate 1 #1582 a successful Runtime deployment restarts `plasma-bootstrap.service` only when the code that service actually runs differs from the installed resident modules (`control_plane.bootstrap_service_restart`, persisted in `/var/lib/plasma-bootstrap/bootstrap-restart-receipt.json` and served by `GET /v1/status` and `/v1/deployment` as `bootstrap_restart`). A local `plasmactl deploy z2-ps` restarts it synchronously; a deployment through the Bootstrap HTTP API schedules a transient `systemd-run` timer (15 s) that runs `ppu-bootstrap-deployment.py restart-bootstrap` outside the service. The guard holds the Bootstrap restart fence (shared by every Bootstrap POST and deployment worker) and the Coordinator lock, re-proves the transaction, release and `runtime_active` state, and verifies a new PID, `/v1/health` and the running-code evidence. A failed or skipped restart never changes the deployment result. See [Bootstrap restart Gate 1](../development/bootstrap-restart-on-deploy-gate1-20261130.md). Once `control-plane.json` exists, `ppu-bootstrap-installer.py` (factory install and `--refresh-only`) refuses with `BOOTSTRAP_MANAGED_BY_FULL_COPY_DEPLOYMENT`; update Bootstrap by deploying the Runtime release of the same commit.

## OS dependency provisioning and clean ARMv7 acceptance

The Z2 base OS owns System Python, systemd, apt/dpkg and the existing
runtime library prerequisites. The PS kit supplies Chrony and its resolved
offline dependencies in `artifacts/os-dependencies/`, covered by the
existing kit SHA256SUMS. The Coordinator's `OS_REQUIRED_PACKAGES` contains
only Chrony. Existing Python and OpenOCD compatibility probes are unchanged.
Before those installers execute, the kit backend provisions missing Chrony
packages under the existing Coordinator lock and Job exclusion. The package
architecture and APT dependency plan must be compatible; the Ubuntu CI
codename is not a runtime admission rule. Installed packages are reused;
unrelated OS upgrades/removal are refused. APT sources are disabled on the
PPU. Existing NTP configuration is preserved. OS provisioning is independent
of Runtime rollback; activation records Chrony readiness in the existing
install evidence.

The same step turns off automatic APT updates on the PPU (#1939): it disables
and stops `apt-daily.timer` and `apt-daily-upgrade.timer`, reads the state back,
and records it as `os_dependencies.automatic_apt` in the install evidence. It
runs on every install and update, changes nothing when both are already off or
absent, and fails if they cannot be proved off. A running APT job is not killed.
Development hosts are not touched: only the PPU install reaches this step.

Security updates are therefore manual. The Owner checks for them once a month
and for urgent notices, with no Batch running: `sudo apt-get update`, then
`sudo apt-get upgrade`. An older PLASMA release does not turn the timers on
again; `sudo systemctl enable --now apt-daily.timer apt-daily-upgrade.timer` does.

Hosted CI tests the exact assembled, hash-verified kit in a fresh ARMv7
Ubuntu 22.04 container with networking disabled, with the pre-existing
runtime library prerequisites but without Chrony or Plasma artifacts. It
runs the kit-local `plasmactl install z2-ps` path, installs actual
Chrony/Python/OpenOCD/PPU files,
checks executables, Python imports, library resolution and package/account
state. Only systemd activation, gateway health and Bootstrap restart are
test fixtures: Docker user-mode QEMU is not a running PYNQ kernel/systemd.
The disposable CI receipt is software-installation evidence only. Actual
service start, NTP source, clock correction, hardware and programming remain
NOT_RUN until real Z2. Local `verify z2-ps` checks Chrony binaries, daemon and
read-only tracking as `plasma`; no additional privilege is granted.

## Installation on a clean Z2

After extracting the kit:

```bash
sudo bash scripts/plasmactl install z2-ps \
  --python-artifact artifacts/plasma-python-<version>-linux-armv7l.tar.gz \
  --python-sidecar artifacts/plasma-python-<version>-linux-armv7l.tar.gz.sha256 \
  --openocd-artifact artifacts/plasma-openocd-<engine_id>-linux-armv7l.tar.gz \
  --openocd-sidecar artifacts/plasma-openocd-<engine_id>-linux-armv7l.tar.gz.sha256 \
  --release-artifact artifacts/plasma-ppu-<release-id>-linux-armv7l.tar.gz \
  --release-sidecar artifacts/plasma-ppu-<release-id>-linux-armv7l.tar.gz.sha256 \
  --gateway-host <Z2-IP> \
  --ppu-id z2-dev-01 \
  --facility-id lab
```

A later release uses `deploy z2-ps`. If no new Python artifact/path is supplied, the profile reuses `/opt/plasma/install/python-runtime.json` rather than guessing among interpreters. If no OpenOCD artifact is supplied, the current engine selection is kept unchanged; a first install requires the Unified engine artifact. Installing the engine never starts an OpenOCD service.

## Local Z2 verification

```bash
bash scripts/plasmactl verify z2-ps
bash scripts/plasmactl status z2-ps
```

The current verifier proves a real ARMv7 host, active Server/Gateway/runtime-activation helper services, canonical Site Desired ownership, P3 installer evidence, the bounded Server/helper Unix-socket DAC contract, Gateway readiness, the G13 controller challenge served through the Bootstrap admission socket for the same device (GET only; since LOM-P2A-2 P0 the installer sends no write and never reads the controller credential — the signed PS loopback is the Manager's controller-authorized acceptance), and the closed hardware boundary. It also requires the Site Worker's engine selection to be loadable (and equal to the Kit engine when this run installed one). The Unified engine is qualified separately (`plasma-openocd-engine.yml`: two-replica reproducibility, air-gapped install, registry parity, `plasma_swd` Host denials); that is software evidence only. It does **not** issue the controlled restart transaction merely to make verification pass.

A real P3 activation acceptance should additionally prove on the exact deployed identity:

```text
Server + Gateway + runtime helper active as intended
upgrade preserved canonical Site Desired state
active programming execution blocks activation
new Job admission cannot race restart
controlled activation restarts only Plasma Server
same ppu_id after restart
same aggregate Desired revision after restart
Runtime reconciliation reaches the expected state
PYNQ System Python/PYNQ ownership unchanged
```

Until the controlled activation sequence is actually exercised on physical hardware, report the verifier PASS as **Real Z2 PS runtime/wiring evidence**, not as a complete Real Z2 P3 controlled-activation PASS.

## Managed Control Station path

The intended operator path is:

```text
Control Station EMode
  -> PPU/Site Management
  -> Add PPU
  -> Manager observation
  -> Validate & Enable
  -> edit Site Draft
  -> Save Desired
  -> Activate Desired Configuration if required
```

Managed activation uses an explicit same-origin BFF route and an exact Manager allowlist entry for `/api/settings/sites/activation`; it is not a generic URL proxy. Secure Gateway admits the activation endpoint only for Engineer/Admin roles and keeps durable command-idempotency admission.

## Explicit non-claims

P3 does not qualify or implement:

```text
hot reload
Plasma Protocol v3.3 changes
WebSocket/SSE
PS <-> PL
FPGA execution/loading
PMOD/Site electrical behavior
target power
OpenOCD Tcl RPC / worker lifecycle
SWD/JTAG through a physical adapter or PL
real IC programming
8-Site hardware concurrency
publisher signing/authenticity
production programmer readiness
```

Controlled Server restart is implemented in software/release wiring; physical Z2 acceptance remains separate evidence.


### DEP-A installation completeness (Issue #1613)

The existing Runtime install consumes the complete Stage C renderer on first
install as well as on upgrade. It provisions distinct `plasma` and
`plasma-package` accounts, the Stage C units, managed package-actions JSON,
and boot tmpfiles; no separate operator Stage C enablement is intended. The
Stage C services start with the Server's existing dependency drop-in and use the
validated, isolated PLASMA Python (not distro Python). Existing operator
`ppu.yaml` remains preserved. When Bootstrap was started before the Runtime
account existed, installation repairs its trusted root-owned admission socket
to the existing root:plasma 0660 policy.

The local installer additionally checks the site-scoped Resource resolver
and active Stage C services. A new device may have no Active Programming
Resources (`UNAVAILABLE`); a missing resolver (`UNSUPPORTED`) is an installation
failure. This is not proof of Job provider qualification, physical Site count,
FPGA identity or HIL. First-boot board/FPGA qualification remains distinct from the PS-only install.
For the manufacturing/recovery image, the existing local root Bootstrap
installer accepts `--factory-board pynq-z2` on a fresh canonical installation.
It uses the existing protected provisioner to create the verified Root source,
root entry, device-local target and empty private state directory; it refuses
an existing Runtime or conflicting installed files. It never loads FPGA,
writes an FPGA journal or qualifies a DUT. This is a factory-only input, not a
Register/Update UI option.

SWPC deployment artifact archive root: `<swpc-project-root>/deploy/` (owner
approved; the CLI default in `scripts/product-release.py`; moved from
`/storage/plasma/deploy/` by SWPC-01 with byte-identical content, unchanged
manifests and the old root frozen read-only). The existing `scripts/product-release.py archive` operation preserves
an explicitly approved set by release ID, target and exact SHA-256; a verified
manifest is published only after all requested bytes are present. The full PS
Kit includes Python and OpenOCD. Archive PASS is byte-integrity evidence only,
not a new release approval or authorization to deploy. The root is provisioned
once by the SWPC owner (owner-only `0755` project root, `plasma-codex-io` group
`2775` `deploy/`; no symlink in the root or its parents); the tool never creates it and fails closed when it is missing,
unwritable or short of space. Published bytes are read-only (0444).

Release publication: on a trusted `main` push/dispatch, the existing
`z2-ps-release.yml` and `ppu-bootstrap.yml` workflows each run one
`swpc-release-archive` job on the SWPC runner that archives this run's complete
PS Kit, factory Bootstrap bundle and diagnostic kit under
`releases/<release-id>/pynq-z2/` by the producer's detached sidecar, recording
repository/workflow/run provenance. FPGA/Resource bundles have no CI release
pipeline yet; archive an approved bundle with the same CLI and a pinned digest.

### Same-run PPU archive reuse (CBO-1B)

The Z2 PS workflow invokes the existing reusable PPU release producer once per run and consumes its exact verified archive and detached sidecar, rather than building another Runtime. The PS Kit uses the producer run/source/digest outputs and checks the copy's digest again before assembly. PPU acceptance-only changes may skip CPython, OpenOCD and kit assembly; full PS inputs and manual Z2 dispatch preserve the complete Kit path. Missing or mismatched producer artifacts fail closed. The existing trusted-main SWPC archive and explicit manual standalone PPU workflow remain available. Cross-run component caching is separate.
