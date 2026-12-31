# PPU Bootstrap Factory Provisioning and Z2 HIL

> **Start here:** [PPU deployment start page](ppu-deployment-start-here.md) defines the current PPU deployment route; this document covers Route A (product deployment) and its Factory Bootstrap prerequisite.

Status: physical PYNQ-Z2 PS first install, Runtime verification, reboot persistence, normal upgrade, controlled activation-failure rollback and reboot-after-rollback are evidenced. FPGA/PL, Site electrical behavior, target power, real IC programming and physical multi-Site concurrency remain separate qualification domains.

## Responsibility boundary

The factory/recovery Bootstrap is intentionally independent from the Plasma Product Runtime.

- Factory image owns Embedded Linux/PYNQ, network reachability, machine identity, Bootstrap bundle and recovery access.
- `plasma-bootstrap.service` owns authenticated Runtime artifact admission and deployment orchestration.
- Plasma Runtime owns Gateway/Server/programming execution after activation.
- Control Console/Manager owns desired Runtime deployment and operator workflow.
- FPGA lifecycle is reserved only: `fpga_update=false`. Bootstrap does not load a bitstream, change Site power or program an IC.

A factory PPU can therefore report `runtime_absent` while Bootstrap remains healthy and manageable.

## Real Z2 port profile

On the real `z2-ps` profile:

```text
<Z2-LAN-IP>:18080  Plasma Product Runtime Gateway
<Z2-LAN-IP>:18081  independent Bootstrap / recovery service
```

This is profile-specific. The former SWPC host `127.0.0.1:18081` diagnostics/status ingress is retired (Issue #549) and must stay unused; see the [port profile matrix](port-profile-matrix.md).

Bootstrap HTTP is currently qualified only for a controlled private commissioning link. Transport confidentiality and publisher authenticity are **not qualified**. SHA-256 proves integrity only.

## Factory Bootstrap installation

Use the CI artifact `ppu-bootstrap-factory-bundle`. Verify its detached SHA-256 before extraction, then install only the factory layer:

```bash
sha256sum -c plasma-ppu-bootstrap-*.tar.gz.sha256
tar -xzf plasma-ppu-bootstrap-*.tar.gz
cd plasma-ppu-bootstrap-*/

sudo /usr/bin/python3 scripts/ppu-bootstrap-installer.py \
  --source-root "$PWD/scripts" \
  --host <Z2_LAN_IP> \
  --enable-now
```

Expected ownership:

```text
/opt/plasma/bootstrap/                 Bootstrap scripts
/var/lib/plasma-bootstrap/             private Bootstrap state
/etc/systemd/system/plasma-bootstrap.service
```

The factory bundle must contain `scripts/ppu_unified_deployment.py` together
with `ppu-bootstrap-service.py`. The existing factory installer copies both
to `/opt/plasma/bootstrap/`, allowing the Package Admission code merged in
PR #1219 to load its verifier directly from the installed Bootstrap directory.
The Factory Installer does **not** automatically create a board identity file,
install a generic Package, activate anything or modify Runtime/FPGA.

Before generic Package Admission, the operator must independently verify the
specific device's board/FPGA identity, then explicitly provision
`/etc/plasma/ppu-package-target.json` as a root-owned regular file with mode
`0600`, containing exactly `platform`, `board` and `fpga_part`. An absent,
untrusted or mismatched target profile fails closed. This is a local device
enrollment responsibility, not a property claimed by a remote Manifest.
See the [physical admission transcript](../evidence/ppu-package-admission-2026-10-30/README.md)
for the bounded real-Z2 evidence and limitations. The current commissioning
HTTP service does not qualify TLS confidentiality or publisher authenticity;
the SWPC production HTTPS Client must not silently downgrade to HTTP.

A clean factory install must not create `/opt/plasma/current`.

The factory install provisions **no** credential. A Control Station becomes the PPU's controller only through Local Owner Mode enrollment (LOM-P2A-2, [ADR-0008](../adr/0008-local-owner-mode.md), [enrollment spec](../development/opf-local-owner-mode-p2a0-enrollment-spec.md)): the PS-GPIO enrollment button (production entry once the board profile is hardware-verified), the Engineering CLI `ppu-enroll.py arm` under a root-owned Engineering Mode policy (development), or an SD boot-partition ticket (rescue). The retired `provision-token` command no longer exists; an existing P2A-1 `control-token` is migrated once to controller generation 1. Clients never send the credential: every authenticated request uses [mutual request authentication](ppu-bootstrap-request-authentication.md).

Validate Bootstrap while Product Runtime is absent:

```bash
systemctl is-active plasma-bootstrap.service
curl -fsS http://<Z2_LAN_IP>:18081/v1/health
curl -fsS http://<Z2_LAN_IP>:18081/v1/status
```

Expected state: `bootstrap.state=bootstrap_ready`, `runtime.state=runtime_absent`, `capabilities.fpga_update=false`.

## Factory Image and First Boot (DEP-B)

A cloneable factory image is produced from the **same** factory Bootstrap bundle, factory Root provisioner and verified PS Kit; there is no second installer. On a PYNQ Embedded Linux root filesystem staged on the build host (as root):

```bash
python3 scripts/ppu-bootstrap-installer.py --source-root "$PWD/scripts" \
  --image-root <staging-rootfs> --factory-board pynq-z2 --host 192.168.2.99 \
  --kit plasma-z2-ps-kit-<release-id>.tar.gz --kit-sidecar plasma-z2-ps-kit-<release-id>.tar.gz.sha256
python3 scripts/ppu-bootstrap-installer.py --verify-image <staging-rootfs>
```

The build verifies the Kit with the existing kit verifier, writes the Bootstrap file set, the factory Root/target profile and the units, stages the Kit under `/opt/plasma/factory/`, empties `/etc/machine-id` and enables only the oneshot `plasma-factory-first-boot.service`. Identical inputs give an identical content manifest (fixed umask, no bytecode, no clock). It **refuses** (never deletes) any other device's state: Bootstrap/controller/enrollment state, a Runtime, Site seals, Root journal contents, SSH host keys, a populated D-Bus machine ID or an SD enrollment ticket. `--host` is the factory default address; network commissioning changes it later.

On a device's first boot the oneshot requires the machine ID that systemd generated for **this** device, regenerates SSH host keys, enables `plasma-bootstrap.service` and the enrollment unit, and installs the Runtime from the staged Kit through the existing kit/Coordinator path with `ppu_id = device_id`, without a Controller. It records `/var/lib/plasma-bootstrap/factory-first-boot.json` once and is never retried automatically; a failed install is resolved through Update, which honours the Coordinator journal. No credential exists until Local Owner Mode enrollment. Host-only evidence covers image content and a first-boot model only; booting a real image is **NOT_RUN**.

The Kit given to `--kit` is taken from the SWPC Release Archive (`<swpc-archive-root>/releases/<release-id>/pynq-z2/runtime/<sha256>/`, written only by `scripts/product-release.py archive` in `z2-ps-release.yml`) together with its archived sidecar; the immutable set manifest under `manifests/` names the digest. A host-only test builds a sealed image from a temp archive the same way; it does not read or write the canonical root.

## Register and Update (Console, DEP-B)

The EMode **PPU** page lists the known PPUs and has two primary operations for the chosen one. The identity a first install needs is part of **Update**. Enrollment tickets, the SHA-256 sidecar and Bundle v3 admission are under **Advanced Engineering Diagnostics**; the PS Loop Test is on the Diagnostics page.

- **Register** = physical-presence enrollment (button) → MAC-authenticated status and Platform Inventory (Runtime installed, integrity verified, services running; no failed compatibility check) → the existing Manager lifecycle gate (`commissioned`), which re-validates live readiness. A PPU in RECOVERY can be paired, because only a paired Console can repair it, but not registered. A PPU without the Bootstrap route cannot be paired; it registers on its live Fleet state. Each blocked step names its reason; a ready PPU is never reinstalled. Registration does not claim physical Site/IC qualification.
- **Update** = one `plasma-z2-ps-kit-*.tar.gz`. The browser digest binds every chunk and the commit; a producer `.sha256` sidecar is optional and still checked when supplied (SHA-256 is integrity, not publisher authenticity). The Coordinator reuses identical components, repairs a damaged same-release tree and changes only differing ones (`component_plan` in the result). Accepted is not Successful: the PPU deployment record is authoritative. If the submit response is lost the Console shows **UNKNOWN** and blocks resubmission until that record shows the upload accepted or, after it settles idle, not accepted.

## Single-Z2 R&D refresh (current development route)

This applies only to a Z2 whose Bootstrap is **not yet managed by full-copy
deployment** (no `/opt/plasma/bootstrap/control-plane.json`). Once that file
exists the factory installer refuses with `BOOTSTRAP_MANAGED_BY_FULL_COPY_DEPLOYMENT`;
the Bootstrap is then updated only by deploying the Runtime Kit of the same commit
(see [PPU Deployment — Start Here](ppu-deployment-start-here.md), including the first
DPS-01 deployment onto a pre-DPS-01 Runtime). The installer is
`scripts/ppu-bootstrap-installer.py` inside the extracted factory bundle.

This is the preferred approach while Plasma has **one development Z2**. Do not
add a legacy-kit adapter to `plasmactl-z2-ps` just to support the September 2026
Bootstrap. Refresh the device's factory Bootstrap **once**, then perform the
PPU Runtime + OpenOCD deployment via the existing Control Station Console.

**Preconditions:** use a successful `ppu-bootstrap-factory-bundle` and
`plasma-z2-ps-kit-*.tar.gz` from the same accepted **main** commit; keep
all Sites idle and preserve independent SSH recovery access. No FPGA bitstream,
target power or IC programming is performed in this procedure.

1. On the Z2, install the Ubuntu/PYNQ-compatible `libgpiod2` shared library
   required by the new `linuxgpiod`-enabled OpenOCD runtime. The Z2's OS
   package repository must be reachable; if not, prepare an offline,
   architecture-matched `libgpiod2` package separately.
2. Copy the factory bundle archive **and its matching SHA-256 sidecar** to
   the Z2. The following commands must be run from the directory holding
   those two verified CI files:

```bash
sudo apt-get update
sudo apt-get install -y --no-install-recommends libgpiod2
sha256sum -c plasma-ppu-bootstrap-*.tar.gz.sha256
tar -xzf plasma-ppu-bootstrap-*.tar.gz
cd plasma-ppu-bootstrap-*/
sudo /usr/bin/python3 scripts/ppu-bootstrap-installer.py \
  --source-root "$PWD/scripts" \
  --host <Z2_HOST> \
  --enable-now
# --enable-now does NOT restart an already-running Bootstrap unit.
sudo systemctl restart plasma-bootstrap.service
systemctl is-active plasma-bootstrap.service
curl --noproxy '*' -fsS http://<Z2_HOST>:18081/v1/health
curl --noproxy '*' -fsS http://<Z2_HOST>:18081/v1/status
```

This reinstall updates the factory scripts and service unit without clearing
`/var/lib/plasma-bootstrap`, rotating its token, replacing System Python or
changing the existing `/etc/plasma/ppu.yaml`. It is an intentional **one-off
local Bootstrap refresh**, not an automated backward-compatibility promise.
If status reports `recovery_required`, do not bypass that condition; investigate
before another deployment.

3. In **EMode → PPU Sites → Runtime Deployment**, use the same PPU/device pairing
   and upload the matching modern Z2 kit + SHA-256 sidecar. The newly installed
   Bootstrap passes explicit `--openocd-artifact` / `--openocd-sidecar`
   arguments to the kit-local `plasmactl`.
4. Observe deployment `succeeded` / Runtime `runtime_active` and collect
   `/opt/plasma/install/openocd-runtime.json`. Confirm the packaged OpenOCD
   binary executes, `adapter list` includes `linuxgpiod`, and
   `hardware_runtime_ready=false`. Run the established Z2 PS loopback and
   reboot-persistence check. **No physical SWD/PL readiness is implied.**

If an older immutable OpenOCD install already occupies the identical
`runtime_id` but contains a different binary, the installer will reject the
collision rather than overwrite it. For the one-board R&D baseline, first
inspect the installed evidence; reinitialize the disposable development
baseline deliberately if needed. Do not silently delete/overwrite an installed
binary during an active deployment.

## HIL artifact provenance

Before touching a physical PYNQ-Z2, manually dispatch both **PPU bootstrap regression** and **Z2 PS release candidate** from the same `main` commit. The Real Z2 qualification record must retain both workflow run IDs, the accepted 40-character source commit, and the downloaded artifact SHA-256 values.

The factory bundle `manifest.json` must report that exact source commit in `git_sha`. The Z2 PS kit must resolve to the same accepted source identity through its release metadata. A factory bundle from one commit and a Runtime kit from another commit are not an admissible HIL input pair even when both workflows are independently green.

This provenance requirement exists so reboot/rollback evidence can be tied to one reproducible software baseline rather than an accidental mixture of CI artifacts.

## Console first install / upgrade path

Add the PPU connection to the Manager registry with its future Gateway endpoint on `:18080`. This registry entry identifies a reachable PPU connection; it is **not** programming Registration. Manager derives the Bootstrap endpoint from the same host on real `z2-ps`; the Browser never selects `gateway_host` and does not receive the stored device token.

```text
Browser
  -> Console BFF
  -> Plasma Manager
  -> device-bound Bootstrap credential
  -> PPU Bootstrap :18081
  -> verified Z2 PS kit admission
  -> kit-local plasmactl z2-ps
  -> durable ppu-bootstrap-deployment journal
  -> current P3 ppu-z2-installer wrapper/core
  -> Plasma Runtime :18080 / :9900
```

In **EMode -> PPU Sites -> Runtime Deployment**:

1. Select the known PPU connection. Programming Registration may still be pending, commissioned or disabled.
2. Confirm Bootstrap status and immutable `device_id`.
3. Enroll this Control Station (Local PPU Enrollment: PPU button, or the engineering ticket in development). No token is typed for normal use.
4. Select the CI-produced `plasma-z2-ps-kit-*.tar.gz` and matching `.sha256` sidecar.
5. Confirm PPU ID, Facility ID and Display Name.
6. Start Runtime deployment.
7. Wait for Bootstrap deployment state `succeeded` and Runtime state `runtime_active`.

Platform maintenance gates are fail-closed and independent from programming Registration:

- device-bound Bootstrap pairing authenticates Platform maintenance;
- active Site execution blocks Platform mutation;
- `runtime_absent`: first install is allowed because no Runtime idle observation exists yet;
- `runtime_active`: normal maintenance requires a current trusted idle PPU observation;
- `recovery_required`: normal deployment is rejected until explicit recovery resolves the uncertain state;
- programming Registration lifecycle is preserved by Platform deployment and controls Site/programming admission only.

The Console mirrors these gates for operator feedback; Manager/Bootstrap remain authoritative.

**Platform Inventory (DEP-B).** A MAC-authenticated `GET /v1/status` carries `inventory` (`plasma.ppu.platform-inventory.v1`; `null` on an anonymous read). It is a read-only projection by the same Deployment Coordinator, not a second registry: `hardware.declared` (root-provisioned target, hardware revision) is kept apart from `hardware.observed` (CPU architecture, memory, storage); Site design capacity (8) is never reported as installed Sites (`physically_installed: UNKNOWN`). Each component (`runtime-release`, `bootstrap-control-plane`, `plasma-python`, `openocd-engine`, `native-programmer`, `active-asset-set`, `fpga-image`, the PPU services) reports `installed`, `integrity` (control-plane manifest, engine selection verifier and Active Set verifier are re-proved from bytes; the `runtime-release` and `plasma-python` trees are **never walked or re-hashed by a status read**: they report the last full `SHA256SUMS` proof a deployment transaction recorded in `install/last-install.json` / `install/python-runtime.json`, labelled `verification.basis: last_full_verification_by_deployment_transaction`, `live_rehash: NOT_RUN`, with its time and tree action; `plasma-python` also separates `trees.active`, `trees.staging` and `trees.repair: pending` of a deferred repair; Update is the full re-proof and repair), `running` (systemd), `active` and `qualification` (always `NOT_VERIFIED` here). `fpga-image` separates installed in the Active Set from `loaded` (Root journal identity and BIN SHA-256). `compatibility` lists exact checks (Bundle target vs device profile, FPGA Image board/part, Site Worker protocol, Adapter driver ABI vs selected engine, Runtime `linux-armv7l` vs observed machine) without equating the Runtime architecture identity with the `linux-armv7` admission target. `openocd-engine` and `native-programmer` also carry `programmer` (#2052): version, SHA-256 of the program and of its admission script, both hashed at this read; the package digest that was only recorded at install time (`null`: no package exists); driver ABI; and `not_proved`, the parts no hash covers here. Before a Batch changes or starts anything, the Manager compares it with the released Programmers it carries (`plasma_manager/programmer_identity.py`) and refuses a missing report (older PPU software), a missing Programmer or any difference. The version of the native program is that of its PPU release and is not compared. The Site session of each Job still proves the Programmer again on the PPU. A successful Runtime transaction also returns `component_plan` (`install`/`reuse`/`repair`/`update` per component).

## Shared CLI / Console transaction model

Normal deployment and acceptance use the Manager API (`plasmactl ppu update`
or Console) through Bootstrap API and `ppu-bootstrap-deployment.py`.
`plasmactl z2-ps` is the explicit device-local factory, engineering
maintenance, clean-install, recovery or Local CLI qualification entry. Both
share the durable Coordinator journal and current installer; neither may
silently fall back to the other after failure. A local result is not API
acceptance evidence. The Bootstrap status reports the latest verified Runtime
completion independently of the entry point and retains the original API
transaction record for reconciliation. `GET /v1/status` exposes
`runtime_deployment` as derived completion and `api_deployment` as historical
API evidence; its `deployment` display follows a later verified local Runtime
transaction. `GET /v1/deployment` retains `deployment` as the exact API
transaction for Update reconciliation and adds `runtime_deployment` for
read-only current-state observation. Manager Programming Admission consumes
the MACed current-state observation and still checks independent Job and Site
requirements.
After verified completion, `bootstrap.installed_software_release_id` and
`bootstrap.running_software_release_id` equal the active Runtime release;
`bootstrap.api_version` remains the installed software's interface contract
version and need not change for every Runtime release.

The current P3 installer remains authoritative for immutable release staging, canonical `/etc/plasma/ppu.yaml` preservation, bounded runtime activation, readiness verification and rollback.

Historical DSA-01 observations were 242 seconds for API upload and 376
seconds for Coordinator execution. A device-local CLI duration is not an
end-to-end API measurement. A separately authorized physical API-first run
must record upload, API admission, Coordinator, service activation, Bootstrap
restart, completion observation and total elapsed time independently. This
source change runs no physical benchmark.

## Required real Z2 HIL before appliance qualification

CI can prove software contracts, Python compatibility, artifact integrity, Browser/BFF/Manager routing, fail-closed state machines and factory bundle composition. CI cannot prove real PYNQ systemd behavior, ARMv7 runtime execution, Ethernet behavior, reboot persistence or physical rollback.

For future **API-first Z2 appliance deployment qualification**, run and retain
evidence through the Manager API for:

1. Factory baseline: Bootstrap active while Runtime is absent.
2. Console first install through `Browser -> BFF -> Manager -> Bootstrap`.
3. Runtime active: Gateway readiness and managed PS loopback pass.
4. Reboot: Bootstrap and the same Runtime release recover without manual repair.
5. Normal upgrade from a paired/current/trusted/idle PPU without changing programming Registration solely for Platform maintenance.
6. Controlled activation failure: installer restores the previous known-good Runtime and deployment journal reports rollback/failure consistently.
7. Reboot again: restored Runtime remains selected and managed PS loopback passes.

Do not simulate rollback by corrupting `/opt/plasma/current`, deleting files, unplugging Ethernet or killing arbitrary processes. Such failures do not provide deterministic activation-rollback evidence.

## Controlled activation-failure qualification path

The source-tree-independent Z2 PS kit contains the coordinator as `scripts/ppu-bootstrap-deployment.py` (source: `ps/bootstrap/ppu-bootstrap-deployment.py`). For physical rollback qualification only, the coordinator accepts:

```text
--qualification-fail-health-check
```

This option is deliberately not routed through the normal `plasmactl z2-ps`, Console, Manager or Bootstrap HTTP operator surface. It is a kit-local HIL mechanism, not a product deployment feature.

The coordinator refuses this qualification injection unless an existing previous release is selected by `/opt/plasma/current`. The injected failure occurs from the installer's post-activation health callback, after the production activation path has been entered. The production installer must therefore perform its ordinary rollback transaction; the qualification mechanism does not rewrite the current symlink, canonical configuration, units or journal itself.

Before using it, Platform maintenance pairing must be valid, no Site execution may be active, an installed Runtime must have a current trusted idle observation, and the candidate kit must be a verified CI artifact. Programming Registration state is not a Platform-maintenance prerequisite. Resolve the installed Plasma Python from the existing evidence and invoke the kit-local coordinator directly:

```bash
plasma_python="$(python3 - <<'PY'
import json
print(json.load(open('/opt/plasma/install/python-runtime.json'))['python_path'])
PY
)"

sudo python3 scripts/ppu-bootstrap-deployment.py \
  --installer scripts/ppu-z2-installer.py \
  --product-root /opt/plasma \
  deploy \
  --release-artifact artifacts/plasma-ppu-<candidate>-linux-armv7l.tar.gz \
  --sidecar artifacts/plasma-ppu-<candidate>-linux-armv7l.tar.gz.sha256 \
  --plasma-python "$plasma_python" \
  --gateway-host <Z2-LAN-IP> \
  --ppu-id <PPU-ID> \
  --facility-id <FACILITY-ID> \
  --display-name <DISPLAY-NAME> \
  --qualification-fail-health-check
```

A successful qualification attempt is expected to return non-zero because candidate activation is intentionally failed. Acceptance requires all of the following afterward:

```text
/var/lib/plasma-bootstrap/deployment.json state = rolled_back
error_code = activation_failed_rolled_back
/opt/plasma/current = previous known-good release
/etc/plasma/ppu.yaml digest unchanged
Gateway /api/health/ready = ready
sudo bash scripts/plasmactl verify z2-ps = PASS
reboot retains the restored release
post-reboot verifier = PASS
```

An invalid archive, missing file, network unplug, process kill or manual symlink corruption is not equivalent evidence.

## Physical PYNQ-Z2 evidence — 2026-09-15/16 and 2026-09-18

The following evidence was collected on a physical PYNQ-Z2 over a controlled private commissioning link. The session crossed midnight local time; the sequence below is one continuous qualification session.

### Artifact baseline

First-install Bootstrap and Runtime artifacts came from the same accepted commit:

```text
commit: 0a78bd4af352a4497d261d6a780d0fab50c06471
PPU bootstrap regression run: 34971024357
bootstrap artifact ZIP digest:
sha256:c0ea6d27d6dbc8f02b209722de91c30d40b0aaeb9e45a3543876c2c9b9910788

Z2 PS release candidate run: 34971386768
artifact: plasma-z2-ps-kit-0.1.1-0a78bd4af352
artifact ZIP digest:
sha256:27c79a15f12652b22c2e739522553761c48c29b3ea8b28a8f65cf37e86aefd28
```

Detached sidecars were checked with `shasum -a 256 -c`; both reported `OK`.

### Clean factory baseline — PASS

Method:

```bash
uname -a
uname -m
python3 --version
test -e /opt/plasma/current && echo runtime_present || echo runtime_absent
test -e /opt/plasma/bootstrap && echo bootstrap_present || echo bootstrap_absent
```

Observed:

```text
armv7l
PYNQ system Python 3.10.4
runtime_absent
bootstrap_absent
```

Bootstrap was installed with the canonical factory installer. `plasma-bootstrap.service` became active; Bootstrap `/v1/health` returned healthy; `/v1/status` reported `bootstrap_ready`, `runtime_absent`, and `fpga_update=false`. The pairing credential was rotated after an earlier operator-side exposure; no credential value is retained here.

### Console first install — PASS

The corrected macOS Control Station package from PR #602 / commit `310a082a783f37f79575ea83f342e412de8cd391` exposed the Bootstrap routes correctly. The new PPU registry entry `z2-hil` remained `pending`, paired successfully, and admitted the exact `0a78bd4...` kit.

After Console deployment:

```bash
readlink -f /opt/plasma/current
systemctl is-active plasma-server.service
systemctl is-active plasma-web.service
systemctl is-active plasma-runtime-activation.service
curl -fsS http://<Z2_HOST>:18080/api/health/ready
```

Observed:

```text
/opt/plasma/releases/0.1.1-0a78bd4af352
Server active
Gateway active
runtime-activation helper active
Gateway alive
execution ready
```

`/opt/plasma/install/last-install.json` reported `result=PASS`, Git SHA `0a78bd4af352a4497d261d6a780d0fab50c06471`, release archive SHA-256 `39d2bbc382649d106763029f0e00389ab4cf6a553c81606bcc83f5094affcf03`, and Plasma Python `3.12.13 armv7l final`. The deployment journal reported `state=runtime_active`.

Formal verification used the same-commit kit:

```bash
sudo bash scripts/plasmactl verify z2-ps
```

Observed:

```text
PASS: real Z2 ARMv7 PS runtime + local PS diagnostic loopback + P3 runtime-activation wiring
```

### First-install reboot persistence — PASS

Method:

```bash
sudo reboot
# after SSH returns
readlink -f /opt/plasma/current
systemctl is-active plasma-bootstrap.service
systemctl is-active plasma-server.service
systemctl is-active plasma-web.service
systemctl is-active plasma-runtime-activation.service
curl -fsS http://<Z2_HOST>:18080/api/health/ready
sudo bash scripts/plasmactl verify z2-ps
```

The same release remained selected, all services recovered, Gateway reached `alive/ready`, and the formal verifier passed without manual repair.

One timing observation was retained: immediately after reboot, systemd units could already report `active` while TCP `:18080` still returned `Connection refused`; Gateway became ready later without repair. Appliance readiness must therefore use `/api/health/ready` with a bounded deadline rather than treating `systemctl active` as sufficient. The canonical `z2-ps` verifier now waits on that bounded readiness contract before asserting converged service/socket state.

A second observation was retained: running `verify z2-ps` as unprivileged `xilinx` reported protected `/etc/plasma/ppu.yaml` as missing, while root verification passed and the file was present as `plasma:plasma 0640` under `root:plasma 0770`. The canonical verifier now requires root explicitly, avoiding the misleading unprivileged “missing” diagnosis.

### Commissioning and maintenance transition — PASS

Console `Validate & Enable` moved the PPU from `pending` to `commissioned` with `Online`, `Healthy`, `execution=ready` and Runtime `In Sync`. `Reported Sites=0` was expected because this is PS-only qualification.

Before the historical Runtime-maintenance run, `Disable` moved lifecycle to `disabled` while Runtime remained active. This was required by the then-current admission implementation; it is retained here as historical evidence, not as the Platform/Registration architecture contract.

### Normal upgrade — PASS

The upgrade candidate came from:

```text
commit: 310a082a783f37f79575ea83f342e412de8cd391
workflow run: 34990644094
artifact: plasma-z2-ps-kit-0.1.1-310a082a783f
artifact ZIP digest:
sha256:253208484f20f24b7c44988c65dc2806b6ca9d7ef333a941f0d7a33a4c13477c
```

Before upgrade:

```text
current=/opt/plasma/releases/0.1.1-0a78bd4af352
/etc/plasma/ppu.yaml sha256=ab6ebc8ba106907f08a3a3b51c2cdf1f43bd9c53cd938797b30c1f9d71637807
```

After Console deployment while lifecycle happened to be `disabled` in this historical qualification run:

```text
current=/opt/plasma/releases/0.1.1-310a082a783f
/etc/plasma/ppu.yaml sha256=ab6ebc8ba106907f08a3a3b51c2cdf1f43bd9c53cd938797b30c1f9d71637807
journal state=runtime_active
journal previous_release=/opt/plasma/releases/0.1.1-0a78bd4af352
journal release_id=0.1.1-310a082a783f
journal artifact_sha256=676f2d79de0a6335707f47b47098057a5a9d3e23b24c4fb6acf5f7a28681f224
```

The identical pre/post `ppu.yaml` digest proves canonical configuration preservation for this transaction. The same-commit `310a...` verifier passed.

### Upgrade reboot persistence — PASS

After another normal reboot:

```text
current=/opt/plasma/releases/0.1.1-310a082a783f
/etc/plasma/ppu.yaml sha256=ab6ebc8ba106907f08a3a3b51c2cdf1f43bd9c53cd938797b30c1f9d71637807
Bootstrap active
Server active
Gateway active
runtime-activation helper active
Gateway alive
execution ready
ppu_id=z2-hil
formal z2-ps verifier PASS
```

No manual repair was required.

### Controlled activation-failure rollback — PASS

The final rollback gate was executed on the same physical `z2-hil` PYNQ-Z2 on 2026-09-18. Before injection, Console showed the PPU as `Registered / Disabled`, `Online`, `Healthy`, with no active Site execution. The disabled Registration state reflects the historical admission implementation used for this run; later Platform admission is intentionally independent from programming Registration. The known-good Runtime remained:

```text
current=/opt/plasma/releases/0.1.1-310a082a783f
/etc/plasma/ppu.yaml sha256=ab6ebc8ba106907f08a3a3b51c2cdf1f43bd9c53cd938797b30c1f9d71637807
Plasma Python=/opt/plasma/python/3.12.13/bin/python3
Gateway http://192.168.2.99:18080/api/health/ready = alive / execution ready
```

The rollback candidate came from the merged PR #603 main commit:

```text
commit: dacf6951510f54a335d484d74c5f7ca046723b92
workflow run: 34995918648
artifact ID: 10406614713
artifact: plasma-z2-ps-kit-0.1.1-dacf6951510f
GitHub artifact ZIP digest:
sha256:7606e4aa2bc82ae97248e376a5d43086484115d9c7ce3d4a97940fda7e6560cf
inner kit tar.gz digest:
sha256:20b86408e9ecf81d045329b8e5955e535de24af42aead481258384235d70f500
candidate PPU release archive digest:
sha256:db89c3f0bcc7ac2c1c352d70e5cca8db9d96cb5806f93f800242107a7352293c
```

The downloaded ZIP, detached kit sidecar and kit-local `SHA256SUMS` all verified successfully before deployment.

The qualification-only coordinator path was then invoked from the verified kit with:

```text
--qualification-fail-health-check
```

using `gateway_host=192.168.2.99`, `ppu_id=z2-hil`, `facility_id=lab` and `display_name=z2-hil`. The command returned non-zero as designed:

```text
ppu-bootstrap-deployment: deployment failed: activation failed and previous configuration/release was restored: qualification-injected post-activation health-check failure
```

The durable Bootstrap journal recorded:

```text
state=rolled_back
error_code=activation_failed_rolled_back
release_id=0.1.1-dacf6951510f
previous_release=/opt/plasma/releases/0.1.1-310a082a783f
artifact_sha256=db89c3f0bcc7ac2c1c352d70e5cca8db9d96cb5806f93f800242107a7352293c
transaction_id=7ed52b89-7c8a-479d-9640-9907b42724e1
```

Post-rollback acceptance confirmed:

```text
/opt/plasma/current -> /opt/plasma/releases/0.1.1-310a082a783f
/etc/plasma/ppu.yaml sha256 unchanged
Gateway alive
execution ready
ppu_id=z2-hil
sudo bash scripts/plasmactl verify z2-ps = PASS
```

This proves the qualification injection reached the production activation path and the production installer restored the previous known-good Runtime without manual symlink repair or configuration rewrite.

### Reboot after rollback — PASS

The PYNQ-Z2 was rebooted after the successful rollback. After boot:

```text
/opt/plasma/current -> /opt/plasma/releases/0.1.1-310a082a783f
/etc/plasma/ppu.yaml sha256=ab6ebc8ba106907f08a3a3b51c2cdf1f43bd9c53cd938797b30c1f9d71637807
plasma-bootstrap.service=active
plasma-server.service=active
plasma-web.service=active
```

`plasma-runtime-activation.service` was initially observed as `inactive` and subsequently became `active` without manual repair. A bounded readiness probe then returned:

```json
{"ok": true, "service": "plasma-web-rest-gateway", "gateway": "alive", "execution": "ready", "ppu_id": "z2-hil"}
```

The formal post-reboot verifier also passed:

```text
[plasmactl z2-ps] PASS: real Z2 ARMv7 PS runtime + local PS diagnostic loopback + P3 runtime-activation wiring
```

This reinforces the earlier boot-timing finding: service-manager state alone is not an appliance readiness signal; acceptance must wait for the bounded Gateway readiness contract.

### Evidence status

```text
Clean factory baseline                         PASS
Bootstrap active while Runtime absent          PASS
Console first install                          PASS
Real ARMv7 Runtime + Gateway + PS loopback      PASS
First-install reboot persistence                PASS
Commissioning                                   PASS
Disabled maintenance transition                 PASS
Normal upgrade                                  PASS
Canonical ppu.yaml preservation                 PASS
Upgrade reboot persistence                      PASS
Controlled activation-failure rollback          PASS
Reboot after rollback                           PASS
```

All required Real Z2 PS deployment/upgrade/rollback gates in this document are now evidenced. The qualified claim remains bounded to the PS deployment path; FPGA/PL, Site electrical behavior, target power, real IC programming and physical multi-Site concurrency are still outside this evidence.

## Qualification claims deliberately not made

This work does **not** qualify:

- publisher signature/authenticity;
- Bootstrap transport confidentiality outside the private commissioning link;
- FPGA bitstream update or PS-to-PL execution;
- Site electrical behavior or target power;
- real IC programming;
- physical multi-Site concurrency.

Those require separate design and evidence.
