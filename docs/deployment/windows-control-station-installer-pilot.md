# Windows Control Station Installer Pilot

Status: **Current pilot implementation**

## Purpose

This adapter turns the verified Windows `control-station/windows/x86_64` Common Release Format payload into an unsigned per-machine MSI and validates the real Windows Service Control Manager lifecycle on a GitHub-hosted Windows runner.

It consumes the same Control Station application runtime as macOS/Linux. It does not fork Console/BFF or Manager behavior by operating system.

The Windows distribution owns its language runtimes. A target workstation does **not** need a preinstalled Python or Node.js runtime.

Release Identity v2 applies to both the MSI filename and immutable Program Files release directory:

```text
release_id = <product-version>-<first-12-git-sha>
```

The installed manifest retains the full source Git SHA and source Common Release Format artifact digest.

## Boundary

```text
verified Control Station release
  -> pinned CPython embeddable runtime
  -> pinned Node.js runtime
  -> pinned WinSW service adapter
  -> pinned WiX v5 build tool
  -> unsigned self-contained MSI
  -> %ProgramFiles% immutable release-id directory
     |- application runtime
     |- bundled host runtimes
     `- Windows service adapters
  -> %ProgramData% mutable config/state/logs
  -> Windows SCM
     |- PlasmaManager
     `- PlasmaControlStationConsole
```

The MSI contains no PPU Gateway/Server, Z2 software, FPGA assets, PL access, target-power behavior, or real-IC programming logic.

## Filesystem contract

Immutable application payload:

```text
%ProgramFiles%\Plasma\releases\<release-id>\
|- runtime\
|  |- manager\run-manager.py
|  `- console\server.js
|- host-runtime\
|  |- python\python.exe
|  `- node\node.exe
|- bin\
|- THIRD_PARTY_LICENSES\WinSW.txt
`- windows-installer.json
```

Example:

```text
%ProgramFiles%\Plasma\releases\0.1.1-abcdef123456\
```

Mutable machine state:

```text
%ProgramData%\Plasma\
|- config\manager.yaml
|- config\selected-ppu-alias
|- state\
`- logs\
```

The config seed components remain `Permanent` and `NeverOverwrite`. Basic uninstall removes immutable release content and SCM registrations but preserves mutable configuration. Upgrade/rollback migration remains a separate milestone.

## Service adapter

The pilot uses WinSW `2.12.0` as the thin SCM adapter. The workflow downloads the official `WinSW-x64.exe` and verifies the pinned SHA-256:

```text
05b82d46ad331cc16bdc00de5c6332c1ef818df8ceefcd49c726553209b3a0da
```

SCM services are installed by Windows Installer; Task Scheduler is not used.

After an abnormal end SCM starts `PlasmaManager` again after 10 s, at most twice; the third time it stays
stopped until an operator starts it (#1868). The count starts again after one day without a failure. A normal
stop stays stopped. The Mock PPUs do not start by themselves after a restart. The MSI sets this policy, because
it creates the service: an `onfailure` entry in the WinSW XML alone has no effect there. The Console has no such policy.
WinSW keeps the console output of the last two starts only; the Production Log keeps the rest.
Console declares an SCM dependency on Manager. WinSW starts the bundled
Manager Python and Console Node directly, with no resident PowerShell
launchers. Node reads the selected alias at start; Manager seeds only a
missing Product Catalog and owns the native Mock Job Object while a Mock runs.

## Vinext Windows static-asset compatibility boundary

Plasma currently pins `vinext` `0.0.50`. Its production `StaticFileCache` can otherwise retain Windows backslash-separated relative asset paths while browser URL paths use forward slashes, producing Windows-only packaged asset 404s.

Until the pinned dependency contains the fix natively, `controller/web/scripts/patch-vinext-windows-static-assets.mjs` applies the narrow normalization:

```text
path.relative(base, file)
  -> path.relative(base, file).split(path.sep).join("/")
```

The patch fails closed on version/layout drift and runs at build time; the installed target does not patch dependencies.

## Self-contained runtime ownership

The MSI contains its own Python and Node.js. `release/product-runtimes.json` fixes their version, address and SHA-256; the MSI build checks the archives and unpacks them itself. It accepts no unpacked runtime. `windows-installer.json` records what was used.

The service launchers bind only to bundled runtime paths under the immutable release. They do not inspect user/machine PATH or alternate Python registrations, and they ignore `NODE_OPTIONS`, `NODE_PATH` and the `PYTHON*` variables of the computer. Python and Node.js of the computer are not changed.

## MSI build

`controller/packaging/tools/windows-control-station-msi.py`:

1. verifies the Common Release Format input as `control-station/windows/x86_64`;
2. validates the packaged common runtime;
3. derives `release_id` from product version plus source SHA prefix;
4. verifies the pinned WinSW binary digest;
5. stages pinned bundled Python and Node.js runtimes;
6. stages service wrappers, launchers and licenses;
7. emits WiX v5 authoring with an immutable `<release-id>` Program Files directory;
8. builds `plasma-control-station-<release-id>-windows-x86_64.msi`;
9. emits a detached `.sha256` sidecar.

Example:

```text
plasma-control-station-0.1.1-abcdef123456-windows-x86_64.msi
```

The MSI package version remains the SemVer `product_version` (for Windows Installer upgrade semantics); the immutable filesystem/build identity is the SHA-qualified `release_id`. These are intentionally different concepts.

`windows-installer.json` records `product_version`, `release_id`, bundled runtime ownership, and full source release provenance.

WiX Toolset `5.0.2` is pinned as build tooling and is not installed on the target Control Station.

## CI acceptance

`.github/workflows/windows-control-station-installer.yml` covers pinned runtime downloads and hashes, product runtime build, Common Release Format verification, packaging tests, WinSW/WiX, MSI installation, installed manifest/runtime binding, SCM lifecycle, Manager/Console health, packaged static assets, Browser-style BFF→Manager smoke, restart, stop/start, uninstall and mutable config preservation.

The downloadable GitHub Actions artifact is identity-qualified:

```text
plasma-control-station-windows-installer-<release-id>
```

This prevents same-SemVer builds from being indistinguishable in the Actions UI/download directory.

## Evidence boundary

A passing workflow supports Windows x86_64 common runtime, MSI construction, Program Files/ProgramData placement, bundled runtime ownership, SCM services, packaged static assets and installer lifecycle for the tested runner.

It does **not** prove code signing, trusted publisher distribution, upgrade/rollback migration, a real operator workstation, Manager→real Z2, PS↔PL, or real IC programming.

Release Identity v2 improves provenance and field traceability; it is not publisher-authenticity evidence.

## Production Log on native Windows (WCF-01)

The Manager uses a nonblocking byte-range lock on its existing .lock file,
explicit binary descriptors for JSONL offsets, OS free-space reporting, file
flush before commit publication, and same-volume Win32 MoveFileExW write-through
for checkpoint names, HEAD/settings replacement and closed-log retirement.
Unix retains flock and its directory fsync path. Closed-log retirement does not
permit deletion of active or recovery-protected logs. An interrupted Windows
retirement may leave a hidden .deleted file; it is not an admitted log file and
is not automatically removed. Native process-crash/lock and recovery tests do
not establish full sudden-power-loss namespace durability on every Windows
filesystem/storage configuration; that remains NOT_VERIFIED. Do not claim POSIX
directory-fsync equivalence or real programming qualification from MSI CI.


The Windows Production Log compares the open writer and the path opened for
metadata without following the final reparse point, using the same descriptor
metadata API for both. This avoids comparing CPython's path-stat creation time
against its descriptor-stat NT change time. Identity, link count, file length,
timestamps, and missing or replaced HEAD still fail closed.

The Windows MSI installs eight local built-in Mock PPUs with eight Sites each
but does not start them (#1921). An operator starts and stops them on
`/fleet/mock`; after a service or Windows restart they are stopped. A stop is
refused while a Batch runs, a result is not confirmed or a state cannot be read;
if the Mock no longer answers, restart the PlasmaManager service. A Mock that
exits is shown as failed: the Manager keeps running and nothing restarts it
automatically. To change the topology of the next Mock start, set the
administrator-managed `config/mock-fleet.yaml` under the product ProgramData
root to `ppus: 8` and `sites_per_ppu: 8` (both integers 1–8; absent file means
8×8). Stop the Mock before changing the configuration. A reduced count omits the
last devices and keeps their credentials and records. The first installed PPU
keeps its original loopback endpoint; peers have distinct dedicated loopback
addresses and private named-pipe instance IDs.
No WSL or manual external launcher is required. The existing Mock launcher
starts the canonical Runtime, Bootstrap and Gateway; the Manager uses its real
registry, enrollment, authenticated requests and programming Batch flow.
`/fleet/mock` therefore consumes actual Manager inventory rather than a separate
fixture fleet. A physical PPU cannot use the Windows Mock control transport.

The Manager owns its Mock launcher through a native kill-on-close Job Object;
the launcher holds every device-root lock and owns three shared role workers
for the whole Mock fleet. Each PPU retains its identity, credentials,
named-pipe endpoints, transaction state and shutdown handling. Shared-role
failure stops the fleet; Linux shared roles are unchanged.
The Windows resource cost must be measured on the actual installed fleet.
Native state has a service-SID-only inherited DACL, trusted owner validation,
reparse-point rejection and byte-range locks. Local Administrators retain their
existing OS takeover authority. Runtime admission and G13 use local-only named
pipes restricted to the service token, while keeping the same held leases,
controller authentication, transition fence and signed responses as Unix.
Enrollment and durable user state survive restart and uninstall under the
existing data-retention contract; no unresolved transaction is blindly retried.
At the installed LocalSystem service boundary only, the canonical pre-existing
Manager credential file with the known inherited Administrators and read-only
Users ACL is restricted in place on its validated handle. Owner, contents and
directory permissions are retained. Unknown owners, explicit foreign grants,
writable Users grants, links and reparse points still fail closed. Previously
readable credentials may have been exposed; permission tightening does not
prove past confidentiality. Review affected enrollments and rotate/re-enroll
where exposure is possible.

The existing Windows workflow tests the actual MSI with Internet denied to its
executables. Its clean-install Browser acceptance selects the registered Mock
eight PPUs and all 64 Sites and submits one real Erase/Program/Verify Batch
through Manager, then checks the durable Unified Event Log v2 Batch result and
each Run's evidence against its exact Job receipt, sampled SCM-owned process-tree
working set/private bytes
(excluding the separate Browser test runner), the same eight enrollments and
Batch after restart with the reproduced inherited credential ACL on the
disposable CI fixture, and removal of owned processes/listeners after uninstall.
Aggregated working set can count shared pages more than once; it is not system
physical RAM consumption or a true unsampled peak. The
provider E/P/V/Read smoke remains separate coverage. Native Windows acceptance
requires a passing run bound to the candidate's exact source SHA; Linux Browser
results and earlier MSI artifacts do not prove this expanded acceptance. None
of these checks qualifies physical programming or sudden-power-loss durability.
The installer does not migrate or reinterpret prior v1 production journals:
the v2 Manager refuses them. The Windows Mock control plane is packaged from
the canonical source closure; it does not install a second privileged Root
code tree or expose a real-hardware deployment authority.


### Mixed registry and Start reconciliation (WM19–WM25)

The installed Manager may retain unrelated offline or transport-incompatible
PPUs. A valid global transport policy and readable registry/credential store
remain shared prerequisites; endpoint compatibility is evaluated for the
individual PPU. A selected incompatible endpoint is refused before contacting
it or submitting work, not silently admitted or converted to another transport.
Unselected peers must not prevent an otherwise valid Mock Batch.

PMode reconciliation is read-only. A fresh journal response proving a Batch
Start is still unadmitted permits a separate **VOID UNADMITTED START** action
through the existing authorized BFF/Manager API. The Manager atomically refuses
an admitted Start. The Console releases its hold only after confirmed
NOT_ACCEPTED; it never resubmits a Batch.

The disposable Windows CI preserves two additional commissioned registry
records (closed loopback HTTPS and HTTP endpoints) alongside the eight
authenticated Mock PPUs before the 64-Site Browser Batch. Neither fixture
is selected or contacted for programming. Both remain in the registry through
restart. Browser acceptance also issues an unconsumed Start, restores a held
Console session, explicitly reconciles and voids it, proves NOT_ACCEPTED with
no Batch POST, then submits the single real Mock Batch. These are test
fixtures only, not operator migration or deployment instructions.

A hard page reload intentionally resets in-memory Workspace Site selections.
Reconciliation and the explicit void of an unadmitted Start therefore must
work with zero Sites selected: use the visible class-scoped PPU authority for
the existing BFF capability check, not a new Target Set. The Manager still
proves the Start was never admitted. No Sites are selected automatically
during recovery; a new operator selection is made only after release.
The real-stack Linux and installed Windows Browser tests both cover this path.
