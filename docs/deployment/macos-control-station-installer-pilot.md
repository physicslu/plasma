# macOS Control Station Installer Pilot

> Status: **Pilot implementation**. This layer consumes a verified Common Release Format Control Station artifact, produces an **unsigned, non-notarized macOS `.pkg`**, and validates installation plus per-user `launchd` lifecycle. It is not yet the production distribution/signing/upgrade contract.

## 1. Scope and release boundary

The macOS installer is a platform adapter; it is not a second release system. Its input must pass the canonical release pipeline first:

```text
Control Station runtime
├── Console / same-host BFF
└── Plasma Manager
        ↓
Control Station Common Release Format artifact
        ↓
detached SHA-256 verification
        ↓
safe extraction + release.json + SHA256SUMS verification
        ↓
macOS installer staging
        ↓
unsigned .pkg
        ↓
immutable installation under /Library/Application Support/Plasma
        ↓
per-user launchd LaunchAgents
        ↓
Console/BFF + Manager
```

`controller/packaging/tools/macos-control-station-pkg.py` accepts `--release-artifact`; it does not accept a raw `--runtime-dir`. This preserves the Common Release Format as the single integrity and source-identity boundary between build output and installer construction.

Release Identity v2 applies to both the package filename and installed immutable directory:

```text
release_id = <product-version>-<first-12-git-sha>
```

The package manifest retains the full source Git SHA and source release artifact SHA-256.

The pilot does **not** add Developer ID signing, notarization, full upgrade migration, deterministic rollback, PPU/Z2 deployment, FPGA execution, or real IC programming.

## 2. Filesystem boundary

System-owned immutable payload:

```text
/Library/Application Support/Plasma/
├── releases/
│   └── <release-id>/
│       ├── runtime/
│       ├── host-runtime/      # Python and Node.js of the package
│       ├── manager-venv/      # made during installation
│       ├── bin/
│       ├── launchd/
│       └── macos-installer.json
├── current -> releases/<release-id>/
└── install/
    └── user
```

Example:

```text
/Library/Application Support/Plasma/releases/0.1.1-abcdef123456/
```

Per-user mutable data remains separate:

```text
~/Library/Application Support/Plasma/
├── config/
│   ├── manager.yaml
│   └── selected-ppu-alias
└── state/

~/Library/Logs/Plasma/
├── manager.log
├── console.log
├── mock.log
└── mock/                  # one log per Mock role

~/Library/LaunchAgents/
├── com.plasma.manager.plist
├── com.plasma.console.plist
└── com.plasma.mock.plist        # loaded, never run at login
```

The `.pkg` does not guess a user's home while laying down immutable payload. Postinstall identifies the operator account and creates only per-user mutable/service state.

Acceptance verifies the system application root, activation symlink, runtime payload, and bundled Python and Node.js are root-owned and not group/world writable. Generated operator config and LaunchAgent files must belong to the operator user.

## 3. Runtimes

The package brings the locked Python and Node.js of `release/product-runtimes.json` ([Runtime Policy](runtime-policy.md)). The operator installs nothing. It needs **macOS 11 or later** on the architecture in the package name.

- **Place:** `releases/<release-id>/host-runtime/`. The Manager and the Mock run in `manager-venv`, made from that Python; the Console runs that Node.js.
- **The Mac's own runtimes** are neither searched for, used nor changed. The launchers clear `NODE_OPTIONS`, `NODE_PATH`, `PYTHONHOME` and `PYTHONPATH`.
- **Left out:** Tcl/Tk with `tkinter`, `libpython`, the installed pip, and npm. PLASMA runs none of them.
- **Wrong Mac:** if one of the two programs cannot start, the installation stops and the active release stays.
- **Older releases** used a Python and Node.js of the Mac. A rollback to one restores the paths it recorded, so it still needs them.

The target does not run `npm install`, Git, Vite, Vinext CLI, or Wrangler. The Manager packages come from the wheels in the package, without a network.

CI proves this with the real PKG: the firewall of macOS refuses everything that leaves the Mac, for operator and root, and the Python and Node.js of the Mac are taken away. Install, start, Mock Batch, failed upgrade with rollback, upgrade, restart and uninstall then run. The network is off for each of these actions, and on in between, because the CI host needs it. Not tested: an Intel Mac, macOS 11, a customer's Mac. The package is not signed and not notarized.

## 4. Service contract

The pilot uses per-user LaunchAgents `com.plasma.manager` and `com.plasma.console`.

Default local bindings are:

```text
Manager  127.0.0.1:18180
Console  127.0.0.1:18000
```

The Console wrapper keeps the Manager URL loopback-only. The installer creates an empty selected PPU alias and empty runtime registry by default; it never invents a command target.

The service helper remains `/Library/Application Support/Plasma/current/bin/service-control.sh` and supports start/stop/restart/status. Each of them except `status` ends a running Mock.

### Built-in Mock PPU (#1925)

The package ships one simulated PPU with eight Sites (`mock-ppu-01`, Virtual Flash) and does not run it. An operator starts and stops it on `/fleet/mock`; the contract is the one in [Local Control Station](local-control-station.md#built-in-mock-ppu).

- **Owner.** The LaunchAgent `com.plasma.mock` (`RunAtLoad` and `KeepAlive` false) runs `bin/run-mock.sh`. The Manager only calls `launchctl kickstart` and `launchctl kill` on it. The role processes stay in the agent's process group, so `launchd` ends them all when the launcher dies, even abruptly. A Mock that exits is shown as failed and is never restarted automatically.
- **One PPU.** Every PPU needs its own host address (Bootstrap port 18081), and macOS binds only `127.0.0.1` without administrator rights. The package adds no privileged component. Use Linux or Windows for 64 Mock Sites.
- **Ports.** `127.0.0.1` 18080 (Gateway), 18081 (Bootstrap) and 18082 (Runtime), only while the Mock runs.
- **State.** `~/Library/Application Support/Plasma/state/mock-ppu`. It keeps the device identity and enrollment and survives an uninstall like the other user state.
- **Updates.** Installing, updating or uninstalling the package ends a running Mock.
- **Unreachable Mock.** If a stop is refused because the Mock no longer answers, run `launchctl kill SIGTERM gui/$(id -u)/com.plasma.mock`, then press Stop.

## 5. Build

```bash
cd controller/web
npm ci
npm run build:product
cd ../..

python3 controller/packaging/tools/control-station-runtime.py build \
  --standalone-console controller/web/dist/standalone \
  --output-dir /tmp/plasma-control-station-runtime

ARCH="$(uname -m)"
python3 controller/packaging/tools/control-station-release.py \
  --runtime-dir /tmp/plasma-control-station-runtime \
  --output-dir /tmp/plasma-control-station-release \
  --platform macos \
  --architecture "$ARCH" \
  --git-sha "$(git rev-parse HEAD)"

python3.12 -I controller/packaging/tools/product-runtimes.py archive \
  --platform "macos-$ARCH" --output /tmp/plasma-runtime-archives

RELEASE="$(find /tmp/plasma-control-station-release -maxdepth 1 -name '*.tar.gz' -print -quit)"
python3 controller/packaging/tools/macos-control-station-pkg.py \
  --release-artifact "$RELEASE" \
  --output-dir /tmp/plasma-macos-installer \
  --runtime-archives /tmp/plasma-runtime-archives
```

For product version `0.1.1` and source SHA prefix `abcdef123456`, the installer filename is:

```text
plasma-control-station-0.1.1-abcdef123456-macos-<arch>.pkg
```

A matching `.pkg.sha256` is emitted. `macos-installer.json` records:

```text
product_version
release_id
source_release.git_sha          # full 40-character source SHA
source_release.artifact_sha256  # Common Release Format input bytes
source_release.target
source_release.contracts
bundled_runtimes                # version, source and archive SHA-256
minimum_macos
```

The package itself remains unsigned in this pilot.

## 6. Install and local access

Install the exact identity-qualified file, for example:

```bash
sudo installer \
  -pkg plasma-control-station-0.1.1-abcdef123456-macos-arm64.pkg \
  -target /
```

After LaunchAgents are healthy, Console is local at `http://127.0.0.1:18000/`.

## 7. Basic uninstall

The pilot ships:

```text
/Library/Application Support/Plasma/current/bin/uninstall-pilot.sh
```

Uninstall removes LaunchAgent jobs/definitions, immutable releases/current/install metadata, and package receipt. Mutable operator config, state, and logs are intentionally preserved. Full data policy, upgrade migration, rollback, and multi-user behavior remain future work.

## 8. CI acceptance

`.github/workflows/macos-control-station-installer.yml` performs build, Common Release Format verification, `.pkg` construction, installation, ownership checks, checks that every process runs the bundled Python or Node.js, LaunchAgent lifecycle, Manager/Console readiness, Browser-style Console/BFF→Manager smoke, restart, stop/start, and uninstall. It also starts the installed Mock, programs 8 Sites x 20 Cycles, repeats start/stop ten times, kills the launcher, and reinstalls while the Mock runs. It starts the services with Python and Node.js settings that would break them, proves with a control that these settings do reach the service, and compares the Mac's own Python and Node.js before and after.

The downloadable GitHub Actions artifact itself is also identity-qualified:

```text
plasma-control-station-macos-installer-<release-id>
```

This prevents two same-SemVer builds from appearing under the same Actions artifact name.

## 9. Claims and non-claims

A passing pilot supports only the tested macOS architecture and installer/control-plane boundaries. It does not prove Developer ID signing, notarization, Gatekeeper production distribution, upgrade/rollback, multi-user product installation, PPU/Z2 deployment, PS↔PL, or real IC programming.

Release Identity v2 improves traceability; it does not by itself make an artifact production-signed or hardware-qualified.
