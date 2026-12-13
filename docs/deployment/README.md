# Plasma Deployment Notes

**Canonical Package naming:** [Bundle → Packages → Files](../architecture/ppu-canonical-bundle-packages.md). Bundle v3 (`packages`, `payload/packages`) is the only accepted wire format; Bundle v2 `components` and Package v1 are retired.

**Start here for PPU deployment:** [PPU Deployment — Start Here](ppu-deployment-start-here.md) defines the PPU `operation_state` and the normal Bootstrap API → Coordinator route (Console through its BFF/Manager signed transport, or `plasmactl ppu update` / `bundle` directly) and the separate, explicitly authorized device-local factory/maintenance/recovery entry. There is no automatic SSH or Local CLI fallback after API failure.

`scripts/plasmactl` is the profile-aware operator entry point for integration-host, local Control Station, SWPC Z2-like surrogate, and Real Z2 PS-only deployment roles. Profile-specific backends preserve separate ownership and qualification boundaries; a common CLI does not make those roles interchangeable.

- **Current** — [`plasmactl` Deployment Profiles](plasmactl-deployment-profiles.md): canonical profile router, role ownership, immutable deployment behavior, and qualification boundaries for `integration`, `local-control-station`, `swpc-z2like`, and `z2-ps`.
- **Current** — [Deployment Port / Profile Matrix](port-profile-matrix.md): canonical cross-profile meaning of `9900`, `18000` (packaged Console default), `18080`, `18081`, `18082`, `18180`, `18190`, `18280`, and the integration-only `5173` development runtime.
- **Current foundation** — [Product Deployment Foundation](product-deployment-foundation.md): cross-platform Control Station (macOS/Linux/Windows) / Z2 PPU role boundaries, immutable release direction, platform service-manager adapters, and the implemented read-only product readiness audit.
- **Current** — [Product Release Format v1](product-release-format.md): canonical product version metadata, role/platform artifact matrix, `release.json`, detached archive SHA-256, internal `SHA256SUMS`, safe verification, and clean-extraction acceptance.
- **Current** — [Control Station Runtime Packaging](control-station-runtime-packaging.md): source-tree-independent Vinext standalone Console/BFF, Manager Python zipapp, Control Station release orchestration, and macOS/Linux/Windows clean-runtime acceptance.
- **Z2 PS Phase 1** — [PPU Runtime Packaging](ppu-runtime-packaging.md): source-tree-independent PPU Python zipapp, canonical `linux-armv7l` PPU release, fail-closed PS-only configuration, systemd topology, Manager enrollment, and Managed PS Loopback acceptance boundary.
- **PPU deployment start page** — [PPU Deployment — Start Here](ppu-deployment-start-here.md): the two PPU deployment routes (product / engineering) and the provisioning order.
- **PPU Bootstrap** — [PPU Bootstrap Factory Provisioning and Z2 HIL](ppu-bootstrap-factory-and-hil.md): factory/recovery Bootstrap install, Console first install / upgrade path, rollback and physical Z2 evidence.
- **Bundle v3 assets** — [Generic Asset Set B3](ppu-bundle-v3-generic-assets-gate1.md), [Single Active Asset Set](ppu-single-active-asset-set-gate1.md), [FPGA Image Asset Handoff](ppu-fpga-asset-handoff-gate1.md): Bundle v3 upload/admission/install staging, Asset Set identity and read-only FPGA handoff (host-only; no activation or FPGA load). Historical PR #1241 smoke evidence: [Bundle v3 B3 smoke Path 2](ppu-bundle-v3-b3-path2.md).
- **Single deployment entry design** — [PPU single deployment entry](../architecture/ppu-unified-deployment-gate1.md): design record of Route A (one installation endpoint and one Coordinator transaction); not a separate route.
- **FPGA image admission** — [Z2 six necessary checks](z2-minimal-six-check-admission.md): staging vs PL activation vs MMIO/SWD admission checks.
- **ARMv7 runtime lab** — [PPU ARMv7 Runtime Lab](ppu-armv7-runtime-lab.md).
- **Control Station runtime acceptance** — [Control Station Runtime Acceptance](control-station-runtime-acceptance.md); Manager/BFF wiring: [Manager BFF Runtime Wiring](manager-bff-runtime-wiring.md).
- **Z2 PS installer** — [PYNQ-Z2 PS Installer and Managed Loopback Acceptance](z2-ps-installer.md): verified release consumption, PYNQ/System-Python isolation, immutable side-by-side installation, explicit isolated Python >= 3.11 binding, P3 bounded runtime activation, systemd activation/rollback, Z2-local readiness, and the separate Managed PS Loopback qualification boundary.
- **macOS installer pilot** — [macOS Control Station Installer Pilot](macos-control-station-installer-pilot.md): unsigned `.pkg`, immutable `/Library/Application Support/Plasma` runtime, per-user `launchd` LaunchAgents, absolute external Node/Python runtime binding, install/restart/stop-start/basic-uninstall acceptance, and downloadable CI artifact.
- **Windows installer pilot** — [Windows Control Station Installer Pilot](windows-control-station-installer-pilot.md): unsigned MSI, immutable versioned `%ProgramFiles%` runtime, mutable `%ProgramData%` state, WinSW-backed Windows SCM services, install/restart/stop-start/basic-uninstall acceptance, and downloadable CI artifact.
- Integration-host installation, configuration, update, verification and service control: [Integration Host Deployment Guide](../development/swpc-deployment.md).
- Linux local Control Station: [Local Control Station Reference Deployment](local-control-station.md).
- SWPC configured Mock Programming: [SWPC Z2-like Configured Mock Programming](swpc-z2like-configured-mock-programming.md).
- Web runtime/HMR lifecycle rules: [Web Runtime Deployment Hygiene](web-runtime-hygiene.md).

The `plasmactl` profile router is now part of the current deployment contract. Legacy commands without an explicit profile remain integration-host commands for backward compatibility; profile-aware commands select separate Control Station, surrogate-PPU, or Real Z2 PS backends. Do not infer that integration-host behavior applies to every profile.

Product release construction remains a separate build-side concern. `scripts/product-release.py` consumes an already-built runtime payload and emits a role/platform-specific immutable artifact; it does not build source code or mutate a target host. Control Station packaging adds `controller/packaging/tools/control-station-release.py` as a narrow policy adapter so the validated Vinext standalone `console/node_modules/**` runtime dependency tree can enter the same Common Release Format without weakening the generic release builder's arbitrary-`node_modules` rejection. PPU packaging similarly adds `scripts/ppu-runtime.py` and `scripts/ppu-release.py` so the Z2 role can consume a validated Python-only runtime without Node/npm or a source checkout.

The macOS and Windows installer pilots are host-mutating Control Station adapters. The macOS pilot is unsigned and non-notarized and the Windows pilot is unsigned; both keep Node.js and Python as external prerequisites and neither represents production signing/distribution readiness. The Real Z2 `z2-ps` profile is implemented as a distinct host-mutating PS-only PPU adapter: it consumes a verified ARMv7 release, binds an explicitly Plasma-owned isolated Python >= 3.11 runtime, installs immutable side-by-side releases and systemd units, preserves canonical Site Desired state on upgrade, and verifies the bounded P3 runtime-activation contract. Current-main `z2-ps` still requires real-board qualification before that revision may be claimed as Real Z2 evidence. It does not qualify PL, OpenOCD, Site electrical behavior, real IC programming, or eight-Site hardware concurrency.

The SWPC Z2-like installer is deliberately a laboratory surrogate adapter, not a second Z2 release format. It mirrors the Z2 PS filesystem, isolated-Python, systemd, release-identity, fail-closed hardware, and bounded runtime-activation ownership boundaries on x86_64 so central managed routing can be qualified before real Z2 deployment. Its canonical configuration may contain one-based Site Desired entries up to the eight-Site capacity; `sites: []` is only a fail-closed first-install bootstrap state, not the permanent product topology. SWPC surrogate evidence must not be used as ARMv7/PYNQ evidence.

## Software-debt closure boundary before Real Z2 PS-only

As of 2026-09-13, `SOFTWARE-DEBT-CLOSED` is a semantic software gate, not a hardware-readiness claim. A3 leaves only bounded `pass` cases for `asyncio.CancelledError` task-drain, already-absent socket/file cleanup, and retry-backoff timeout completion; these do not authorize suppressing power/reset shutdown failures. A4 is closed by the shared `test_batch_runtime_contract.py` semantics across the Batch runtime inheritance hierarchy—the contract, not the number of runtime classes, is authoritative. A5 requires every retained deployed/legacy startup path to use explicit handler composition through `gateway_runner.serve_handler` and forbids runtime replacement of `gateway.PlasmaWebHandler`. A6 evidence on SWPC recorded `sudo bash scripts/plasmactl deploy swpc-z2like` PASS, `sudo bash scripts/plasmactl verify swpc-z2like` PASS, plus PMode, EMode, and PS Loop Test PASS.

This gate explicitly does **not** close concrete production `SiteSafetyControl`, real OpenOCD erase/program/verify, PYNQ-Z2 ARMv7 physical qualification of the current release, PL/FPGA integration, Site electrical behavior, real-IC evidence, or 1-/N-/8-Site hardware concurrency. The Engineering 8×32 topology remains intentional simulation infrastructure, not production topology evidence. Passing this gate authorizes starting Real Z2 PS-only qualification; it does not establish `z2-full` or production programmer readiness.

Deployment, restart, service mutation, public routing changes and rollback are protected operations. Documentation and tests do not authorize executing them; follow the repository Two-Gate Model and the approved plan for the exact environment and action.

## Render deployment retired from the repository (RD-01–RD-05)

Render is no longer a supported deployment target. The repository no longer includes
its deployment commands, Blueprint, public visitor mode, or CI against that service.
This decision does not stop, redeploy, or change any existing cloud service or secrets.
The original Gate 1 plan and the pre-retirement evidence remain in Git history.

Supported local and SWPC Control Station entry points, PPU/Z2 deployments, and
the standalone and 8×8 Mock runtimes are unchanged. The existing local Mock,
installed-wheel evidence-root, packaged Manager Selector, and clean-extraction tests
own the applicable checks. The Product Publisher still projects already-accepted
Git Catalog results without running software qualification.
