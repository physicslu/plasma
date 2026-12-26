# `plasmactl` Deployment Profiles

> **Start here:** [PPU deployment start page](ppu-deployment-start-here.md) defines the normal Manager API route (`plasmactl ppu update`) and the explicit device-local factory/maintenance/recovery form (`plasmactl install|deploy z2-ps`). Both invoke the existing Coordinator; local CLI is not an API fallback or normal acceptance route.

## Status

**Current deployment control-plane contract.**

`plasmactl` is the one operator entry point for Plasma deployment/runtime lifecycle, diagnosis and Manager Batch programming. Its canonical implementation is the path-neutral Python package [`utilities/plasmactl/`](../../utilities/plasmactl/README.md); `scripts/plasmactl` is only the repository launcher that points it at this checkout's platform backends (and ships in the Z2 PS kit). A deployment **profile** selects a host role and its backend; it does not collapse development-host, Control Station, and real-appliance ownership into one implementation, and the CLI core never calls systemd, sudo or SSH itself.

| Command | integration | local-control-station | z2-ps |
|---|---|---|---|
| `install` / `deploy` / `verify` / `status` | yes | yes | yes |
| `logs` | yes | yes (user journal, read-only) | yes (system journal, read-only) |
| `restart` | yes | yes (installed release, then verify) | no: Deployment Coordinator owns quiescence and Root Guard |

Current profiles:

| Profile | Purpose | Service ownership | Release model | Hardware claim |
|---|---|---|---|---|
| `integration` | SWPC development/integration host | user systemd | repository/runtime environment | none |
| `local-control-station` | Linux reference Control Station: Console/BFF + Manager + built-in managed Mock fleet (8 PPUs × 8 Sites; started from `/fleet/mock`; `--mock-ppu` starts it at boot) | user systemd | immutable user-local release | none (Mock PPU is simulated) |
| `z2-ps` | Real PYNQ-Z2 ARMv7 PS-only PPU | system systemd | GitHub-built Python runtime + immutable PPU release | PS runtime/local diagnostic only |

`z2-full` remains future work and requires PS + PL + Site/Programming qualification. The shorthand `z2` remains unavailable until that full boundary is qualified.

## First-principles ownership

The CLI answers:

> Which deployment role is the operator managing?

The backend answers:

> How is that role provisioned, activated, observed and verified safely?

Therefore:

```text
plasmactl  (utilities/plasmactl/src/plasma_cli/operations.py)
├── integration
│   └── utilities/plasmactl/backends/plasmactl-integration
├── local-control-station
│   └── utilities/plasmactl/backends/plasmactl-local-control-station
└── z2-ps
    └── utilities/plasmactl/backends/plasmactl-z2-ps
        ├── scripts/z2-python-runtime.py
        ├── ps/utilities/install/ppu-z2-installer.py
```

All four backend/verification implementations live in `utilities/plasmactl/backends/`.
The repository backends have no legacy `scripts/plasmactl-*` aliases:
internal callers and tests use `utilities/plasmactl/backends/`, and operators use
`scripts/plasmactl`. The standalone Z2 release kit intentionally materializes
its Z2 backend under kit-local `scripts/`; this is not a repository alias.
This changes neither runtime privilege nor deployment ownership. The local Control Station backend owns only Console/BFF + Manager lifecycle. It never starts a local Plasma Server or Plasma Gateway.

The Z2 backend accepts only a real ARMv7 target at runtime and reuses the canonical PPU release plus the existing Z2 installer instead of reimplementing those internals. The Z2 installer uses one canonical `ppu-z2-installer.py` containing the verified release core and runtime-activation integration.

## Backward compatibility

The pre-profile commands remain integration-host commands by default:

```bash
plasmactl install
plasmactl deploy
plasmactl status
```

They are equivalent to:

```bash
plasmactl install integration
plasmactl deploy integration
plasmactl status integration
```

`update-and-restart` remains an alias of `deploy integration`.

The following remain integration-only:

```text
update
test
restart
web-restart
start
stop
ports
logs
```

There is deliberately no implicit fallback from an unknown profile to `integration`.

## Local Control Station operator flow

The Linux reference profile is documented in detail at `docs/deployment/local-control-station.md`.

### First install

```bash
./scripts/plasmactl install local-control-station \
  --ppu-alias swpc-ppu \
  --ppu-endpoint http://127.0.0.1:18080
```

The PPU endpoint is mandatory on first install and is deployment configuration, not Browser-owned state. HTTP and HTTPS **full Plasma Gateway roots** are accepted; credentials, query strings, fragments and nested paths are rejected. The former SWPC host `127.0.0.1:18081` diagnostics ingress was retired by Issue #549 and is not a valid Control Station endpoint.

Default local bindings:

```text
Console/BFF  127.0.0.1:18190
Manager      127.0.0.1:18280
```

The profile is loopback-only and creates no public listener or firewall rule.

It builds an immutable user-local release under:

```text
~/.local/share/plasma/local-control-station/releases/<git-sha-prefix>
```

and points:

```text
~/.local/share/plasma/local-control-station/current
```

at the active release.

### Deploy a committed source revision

```bash
./scripts/plasmactl deploy local-control-station
```

This profile activates the repository's current **clean committed HEAD** and does not mutate Git history or fetch/merge source. Source acquisition and runtime activation remain separate responsibilities.

Deployment updates the local Manager target, switches the immutable release, restarts only:

```text
plasma-local-manager.service
plasma-control-station.service
```

and verifies the local Console + Manager runtime. A failed activation restores the previous release, profile configuration, Manager configuration, evidence and user units.

Target PPU availability is probed but is deliberately not part of Control Station deployment qualification:

```text
Control Station readiness != PPU readiness != Programming readiness
```

A temporarily unreachable PPU remains non-fatal. If the configured PPU is reachable but `/api/settings/sites` is unavailable, verification fails closed because that proves the endpoint is not the managed-control Gateway surface.

### Verification

```bash
./scripts/plasmactl verify local-control-station
```

This verifies the local runtime/evidence contract, managed-mode BFF wiring, the Bootstrap-capable Manager unit with its release Device Selector Catalog and runtime registry state path, local Manager liveness, a loopback Manager Device Selector HTTP 200 and local Console health. For a reachable PPU, it also verifies that the configured endpoint exposes the managed Site settings surface instead of only a restricted diagnostics/status surface. It does not qualify PPU execution, Z2, PL, Sites, or real IC programming.

### Cross-platform boundary

`local-control-station` is currently the **Linux user-systemd reference deployment**. macOS and Windows package the same Control Station product/runtime contract through platform-native installation/service mechanisms rather than duplicate Programming or Manager functionality.

## Real Z2 PS operator flow

The full package and qualification contract is documented at `docs/deployment/z2-ps-installer.md`.

### GitHub release candidate

`.github/workflows/z2-ps-release.yml` builds a source-tree-independent candidate kit containing:

```text
Plasma-owned CPython ARMv7 runtime
canonical ppu/linux/armv7l release
plasmactl launcher + Unified CLI (utilities/plasmactl/src) + z2-ps backend
single-file Z2 PPU installer (ppu-z2-installer.py) + deployment Coordinator
hash/evidence metadata
```

The canonical PPU release carries the Server/Gateway runtime plus the bounded P3 runtime-activation helper wiring. The helper is not a general privileged command surface: it is limited to controlled restart of `plasma-server.service` after Server-authoritative quiesce.

The CPython build runs in an Ubuntu 22.04 ARMv7 userspace and uses a pinned official Python source archive SHA-256. This removes target-local compilation from the normal clean-Z2 deployment flow.

CI validates the package and ARMv7 userspace behavior, but it is only **software/package qualification**. It cannot prove a physical PYNQ-Z2 runtime.

### First install on clean PYNQ-Z2

After transferring and extracting the GitHub artifact:

```bash
sudo bash scripts/plasmactl install z2-ps \
  --python-artifact artifacts/plasma-python-3.12.13-linux-armv7l.tar.gz \
  --python-sidecar artifacts/plasma-python-3.12.13-linux-armv7l.tar.gz.sha256 \
  --release-artifact artifacts/plasma-ppu-<release-id>-linux-armv7l.tar.gz \
  --release-sidecar artifacts/plasma-ppu-<release-id>-linux-armv7l.tar.gz.sha256 \
  --gateway-host <Z2_HOST> \
  --ppu-id z2-dev-01 \
  --facility-id lab
```

The order is intentional:

```text
verify Python artifact
  -> install /opt/plasma/python/<version>
  -> execute/import-probe it on real ARMv7
  -> verify PPU artifact + installer wrapper/core pair
  -> activate immutable PPU release
  -> start Server + Gateway; Gateway pulls the bounded runtime-activation helper
  -> local health
  -> local PS diagnostic loopback
```

The profile never replaces `/usr/bin/python3` or the PYNQ Python environment.

### Deploy a later PPU release

```bash
sudo bash scripts/plasmactl deploy z2-ps \
  --release-artifact artifacts/plasma-ppu-<new-release-id>-linux-armv7l.tar.gz \
  --release-sidecar artifacts/plasma-ppu-<new-release-id>-linux-armv7l.tar.gz.sha256 \
  --gateway-host <Z2_HOST> \
  --ppu-id z2-dev-01 \
  --facility-id lab
```

When no new Python artifact/path is provided, `deploy z2-ps` reuses `/opt/plasma/install/python-runtime.json` rather than guessing among interpreters.

### Verification

```bash
bash scripts/plasmactl verify z2-ps
```

A PASS requires a real Linux ARMv7 runtime, active Plasma Server/Gateway, Gateway readiness and a local PS diagnostic loopback with `endpoint=ps` / `source=ps`. P3 additionally requires the bounded runtime-activation helper to be installed with the packaged service ownership/DAC contract; CI can prove packaging and software contracts, while the real Z2 must prove the actual systemd and Unix-socket permissions.

This qualifies only:

```text
Real PYNQ-Z2 / ARMv7 PS software runtime
local Z2 Gateway -> Server -> PS diagnostic path
```

It does **not** qualify:

```text
PS <-> PL
FPGA bitstream/execution
Site electrical path
target power
real IC erase/program/verify
8-Site hardware concurrency
production programmer readiness
```

After local verification, the Control Station uses its existing Manager registry workflow:

```text
Add PPU
-> alias + http://<Z2-IP>:18080
-> Manager observation
-> Validate & Enable
-> Managed PS Loopback
```

Managed PS Loopback is a separate end-to-end acceptance layer and must be retained for the exact deployed identities.

### Status

```bash
bash scripts/plasmactl status z2-ps
```

Status reports release ID, source SHA, isolated Plasma Python path, Gateway endpoint and system-service state. It is observational only; `verify z2-ps` is the executable local acceptance command.

## Qualification boundaries

### `z2-ps`

```text
Real PYNQ-Z2 / ARMv7
+ isolated Plasma Python
+ canonical PPU release
+ systemd Server/Gateway/bounded runtime-activation helper
+ local PS diagnostic behavior
```

This remains PS-only qualification. Real/simulated Z2 `:18081` remains the independent Bootstrap/recovery service and is outside the SWPC host-ingress retirement.

Mock must not be enabled to turn missing PL/Site/IC boundaries green.

## Relationship to `verify fleet`

The existing command remains unchanged:

```bash
plasmactl verify fleet
```

It validates Manager/Fleet observation. It is not a substitute for `verify local-control-station`, `verify z2-ps`, or Managed PS Loopback, and none of these is a substitute for PL/Site/real-IC acceptance.

### Managed Mock fleet

The Linux local-control-station default provisions eight distinct mock PPU aliases (`mock-ppu-01` through `mock-ppu-08`), each with eight Sites and isolated Runtime/Bootstrap state. The existing first PPU identity is retained. The Manager owns one Batch and its per-Site runs; Mock Settings use the fleet's shared profile and are snapshotted at Batch admission. `/fleet/mock` offers a Mock-only default ICPN (`STM32F103C8T6`), a generated 64 KiB image (configurable in 64 KiB increments up to 1 MiB), and selected enabled Mock Sites, but does not automatically START. Physical PMode remains explicit-target/image only. All results are simulated, never HIL acceptance.
