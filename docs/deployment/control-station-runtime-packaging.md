# Control Station Runtime Packaging

> Status: Phase 1A migration in PR #1580. Prior zipapp acceptance remains historical; new release tooling uses a platform-specific offline Wheelhouse and Uvicorn. Final exact-head qualification remains pending.

## 1. Purpose

The Control Station product role must run without a Git worktree, online npm/pip installation, Vite development server, Wrangler, GNU `timeout`, or SWPC deployment assumptions. Local pip installation into a final version-specific venv is owned by the installer.

The build boundary is:

```text
source tree / CI build host
    |
    +-- Vinext product build
    |      -> dist/standalone
    |
    +-- Plasma Manager + locked Controller wheels
           -> platform-specific Wheelhouse
    |
    v
Control Station runtime payload
    |
    v
Common Release Format
    |
    v
clean extraction
    |
    +-- Node >= 22.13 -> Console/BFF
    +-- matching CPython -> offline venv -> FastAPI/Uvicorn Manager
```

## 2. Runtime ownership

A Control Station owns exactly two application processes in this phase:

```text
Control Station
├── Console / same-host BFF
└── Plasma Manager
```

It does not include:

```text
PPU Gateway
Plasma Server
PS / PL execution
Site hardware execution
```

Those remain PPU responsibilities.

## 3. Console product build

The existing Cloudflare/Mock CD build remains intact for development and existing acceptance workflows.

Product packaging uses a separate build mode:

```text
PLASMA_PRODUCT_BUILD=1
    -> Vinext build
    -> next.config.ts output="standalone"
    -> dist/standalone/
```

The product runtime entry point is:

```text
node console/server.js
```

The standalone payload contains Vinext-selected runtime dependencies under:

```text
console/node_modules/
```

This is not the repository development `node_modules` tree. Vinext standalone copies the server externals selected by its build graph plus the Vinext production runtime and its runtime dependencies.

The product target therefore requires Node.js but does not require npm, Vinext CLI, Vite, Wrangler, Git, or GNU `timeout` at runtime.

## 4. Manager runtime

New Manager release payloads use runtime schema v2. The connected Publisher builds binary wheels, locks their exact versions and SHA-256 values, and ships the verified wheelhouse, installer preparation script, Launcher, and committed Catalog files. The installer verifies the OS, CPU architecture, and CPython ABI and creates a venv at the final version path using local wheels only.

```text
manager/wheelhouse/requirements.lock
manager/wheelhouse/*.whl
manager/prepare-venv.py
manager/run-manager.py
manager/catalog/
manager/THIRD_PARTY_LICENSES/
```

The Manager owns the Catalog-only Device Selector and answers `GET /api/devices/search` from explicitly provisioned SQLite. The launcher enforces Product Catalog schema v5 and release-owned Programming Routes, without configuring engineering evidence roots; the persistent database is outside immutable release payloads. First install seeds from the approved product artifact and trusted revision only; existing databases are not overwritten or silently migrated. Missing or unqualified Catalog data fails closed with 503. The shared Python distribution currently includes modules beyond the Controller's execution closure, but the Controller launches only Console/BFF and Manager; no PPU execution service is activated by this common runtime.

The installer runs the release's own `prepare-venv.py prepare-release` before activation. The new Manager is launched using that venv's interpreter with `-I` and `run-manager.py --config <persistent-manager-config>`. Swagger assets are pinned local Wheel contents. Python distribution license metadata and verbatim supplied license texts are recorded by wheel identity. The release also carries `manager/THIRD_PARTY_LICENSES/ASSET-NOTICES.txt`: original Swagger UI 5.32.6 and ReDoc 2.5.3 licenses and bundle notices, normalize.css 7.0.0's MIT license, and the FastAPI favicon MIT license. The shipped JS/CSS bytes match those upstream package versions; the pinned fastapi-offline wheel SHA-256 binds the remaining favicon byte identity.

Older schema v1 zipapps are historical rollback/test fixtures, not new public Publisher inputs. The source-tree fixture builder remains until the affected regression tests are fully migrated.

The trusted engineering Publisher can produce an independent schema-v5 Product Catalog artifact and pass its trusted revision to the runtime builder with `--catalog-artifact` and `--catalog-revision`, in addition to `--wheelhouse`. Ordinary Catalog updates use the existing Publisher's `--install-product` operation with trusted expected revision and active parent; no Controller or PPU rebuild is required.

## 5. Runtime manifest

The runtime payload root contains:

```text
control-station-runtime.json
```

It identifies:

- role = `control-station`;
- Console runtime family, requirement and entry point;
- Manager runtime family, requirement and entry point;
- required Console environment-variable names;
- packaging method for Console and Manager;
- bundled third-party runtime metadata and license location.

It deliberately does not own persistent Manager registry data, secrets, service-manager definitions, logs, or operator state.

## 6. Runtime payload layout

```text
runtime/
├── control-station-runtime.json
├── console/
│   ├── server.js
│   ├── dist/
│   ├── node_modules/
│   └── ... Vinext standalone runtime files
└── manager/
    ├── run-manager.py
    ├── prepare-venv.py
    ├── wheelhouse/
    ├── catalog/          # approved product seed and execution data
    │   ├── product.sqlite3
    │   ├── product-revision.json
    │   └── data/opf/programming-routes/...
    └── THIRD_PARTY_LICENSES/
        └── ... wheel-supplied license texts
```

`console/node_modules/**` is the only allowed `node_modules` location in a Control Station runtime release. Generic Common Release Format packaging continues to reject arbitrary `node_modules` payloads; `controller/packaging/tools/control-station-release.py` first validates the Control Station runtime contract and narrows the exception to the Vinext standalone Console tree before delegating archive construction to `scripts/product-release.py`.

## 7. Configuration boundary

Console/BFF keeps the existing Manager routing safety contract:

```text
PLASMA_MANAGER_API_URL
PLASMA_MANAGER_PPU_ALIAS
```

The Manager URL remains loopback-only. The selected PPU alias remains explicit. Packaging does not infer a PPU alias or convert browser state into authoritative fleet configuration.

The standalone server uses Vinext runtime variables:

```text
HOST
PORT
```

Persistent product configuration is still outside the immutable runtime payload.

## 8. Clean-runtime acceptance

The dedicated CI workflow runs on:

```text
Linux
macOS
Windows
```

Each host performs:

```text
npm ci                         # build host only
Vinext standalone product build
    ↓
Control Station runtime assembly
    ↓
Manager Wheelhouse assembly
    ↓
Control Station release artifact
    ↓
Common Release Format verification
    ↓
clean extraction outside the source runtime path
    ↓
prepare version-specific offline venv and start packaged Manager
    ↓
start packaged Console/BFF
    ↓
POST same-origin Manager BFF route with browser-style Fetch semantics
    ↓
Manager resolves configured PPU alias
    ↓
expected PPU transport failure from a deliberately unused endpoint
    ↓
BFF relays Manager's structured 504 response
    ↓
PASS
```

The deliberately unreachable PPU proves the Console/BFF -> Manager process boundary without claiming a PPU, Z2, PS, PL, or IC acceptance result.

## 9. Common-runtime evidence

Passing common-runtime acceptance supports these claims:

```text
Control Station Runtime Package PASS
Vinext standalone Console/BFF PASS on tested host OS
Packaged Manager ASGI PASS on tested host OS
Common Release Format integration PASS
Clean extraction runtime startup PASS
Console/BFF -> Manager local route PASS
```

The common-runtime evidence alone does not prove a platform installer or service adapter. macOS installer evidence is owned by the separate [macOS Control Station Installer Pilot](macos-control-station-installer-pilot.md); Windows MSI/SCM evidence is owned by the separate [Windows Control Station Installer Pilot](windows-control-station-installer-pilot.md). Linux installer/systemd, upgrade/rollback, bundled interpreters, PPU/Z2, PS <-> PL, and real-IC behavior remain separate evidence boundaries.

## 10. Platform adapter boundary

Platform adapters consume the same common application contract:

```text
Control Station runtime payload
        |
        +-- macOS launchd adapter      # unsigned .pkg pilot implemented
        +-- Linux systemd adapter      # source-reference profile
        +-- Windows SCM adapter        # unsigned MSI pilot implemented
```

The adapters own filesystem placement, service definitions, privileges, install lifecycle and host-specific logging integration. They must not fork the Console/BFF or Manager application behavior by operating system.

macOS requires compatible local Node.js and full CPython with ensurepip. Windows stages a full pinned CPython and Node.js with the MSI. Both prepare a version-specific offline venv and separate immutable payload from mutable configuration/state/logs. Final native installer, upgrade/rollback, and air-gapped evidence remain required before Gate 2. Signing/notarization is outside this migration.

### Product Catalog authority and recovery

The trusted engineering Publisher/build OS identity controls source qualification and approved artifact publication. The Controller installation/maintenance OS identity controls official SQLite activation and backup/restore; ordinary Console/BFF credentials can edit local records and Profiles but cannot invoke official publish, stage, source acquisition or rollback. These are existing local service/OS trust boundaries, not a new signing service. A caller with arbitrary write access as the trusted OS identity is outside this threat model. Keep approved artifacts, database directories and backups protected by OS ownership/ACLs; do not expose the CLI as a network endpoint.

For current-format backups the existing repository CLI returns `backup_sha256`. Retain that complete-file digest in the trusted operator's records, independently of the backup. Recovery is an explicit, quiesced maintenance operation using `--restore BACKUP --expected-backup-sha256 TRUSTED_SHA256 --actor OPERATOR`. A valid SQLite structure or digest supplied by the backup itself is insufficient. Legacy engineering stores remain subject to their own evidence custody policy. Clean development cutover retains the full prior state archive (including adjacent evidence CAS); no engineering evidence deletion is authorized. Before any future disposal, inventory unique evidence into engineering custody.
