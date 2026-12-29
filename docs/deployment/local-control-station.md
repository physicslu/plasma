# Local Control Station Reference Deployment

## Status

`local-control-station` is the Linux reference deployment for the Plasma **upper computer / Control Station** role.

It deploys the same Control Station product code and Manager APIs used by the SWPC profile. It is not a second implementation of Programming workflows or APIs.

```text
Browser
  |
  v
Control Station Console/BFF  127.0.0.1:18190
  |
  v
Plasma Manager               127.0.0.1:18280
  |                    \
  v                     v
Configured PPU          Built-in Mock fleet (off until started)
Plasma Gateway          127.0.80.1: Gateway 18080, Bootstrap 18081, Runtime 18082
```

The Physical PPU is a separate deployment role. The profile never starts a
physical PPU runtime, FPGA/PL runtime or Engineering Mock Provider.

## Built-in Mock PPU

Owner Product Decision 2026-11-28, Gate 1 D1-D7; D7 (default on) replaced
2026-12-25 (#1921). The profile installs `plasma-mock-ppu.service` (user
systemd) but neither enables nor starts it. An operator starts and stops the
fleet on `/fleet/mock`:

```text
plasma-mock-ppu.service
  -> <current>/venv/bin/python -m plasma_server.mock_ppu serve
       --root ~/.local/state/plasma/local-control-station/mock-ppu
       --socket-dir %t/plasma-mock-ppu   (RuntimeDirectory, 0700: AF_UNIX sockets)
       --control-plane <current>/ppu-control-plane
       --alias mock-ppu-01 --sites 8 --manager-url http://127.0.0.1:18280
     ├── plasma_server.runtime_server   (8 Mock Sites, Virtual Flash)
     ├── ppu-bootstrap-service.py serve (enrollment, B1/B2/B3, G13 admission socket)
     └── plasma_web.gateway_phase3      (Plasma Gateway)
```

- **Same PPU boundary (D1).** Three real PPU processes; the Manager uses its
  normal registry, ticket enrollment, G13-signed writes, Resource Reservation
  and Batch Engine. Nothing is added to the Manager or the Scheduler.
- **Stable identity.** The device root keeps its machine identity, Bootstrap
  controller state and Active Set across restarts; a restart reuses the
  existing enrollment. The launcher's Engineering ticket is armed only while
  UNENROLLED and only on a device whose 0600 package target says
  `platform: mock` (`ppu-bootstrap-service.py --mock-enrollment-ticket-file`).
  To re-enroll a Mock, stop the service and remove its root.
- **Registration.** The launcher adds `mock-ppu-01` to the Manager registry
  (loopback API), commissions it once the Manager observes it, and enrolls it
  with its one-time ticket, which is then deleted. It refuses an alias that
  already belongs to another endpoint. The Console's fixed Physical alias
  (`--ppu-alias`) is unchanged and `mock-ppu-01` is reserved (D6).
- **Isolation (D3/D4).** The Manager classifies each enrolled PPU from its MACed
  Bootstrap status, refuses Mock/non-Mock mixed Batches before any PPU is read
  or reserved, resolves `data/opf/programming-routes/mock-site-simulated.json`
  only for Mock Batches, and records `ppu_class` on every Batch. The Console
  shows `MOCK` on the PPU, the KPIs (`MOCK YIELD`, ...) and `[STATISTICS]` lines.
- **Start on demand (#1921).** The Manager (`plasma_manager.mock_fleet`) starts
  and stops only this one unit: `GET /api/mock-fleet`, `POST
  /api/mock-fleet/start|stop`, no arguments. A stop is refused while a Batch
  runs, a result is not confirmed, a PPU is not `IDLE`, or any state cannot be
  read. It first refuses new Batches, ends the processes, then removes the
  Mock's registry entries, so a stopped Mock never degrades the fleet. Identity,
  credentials and Batch history stay. A Mock that exits is shown as failed and
  is never restarted automatically.
- **Unreachable Mock.** If a stop is refused because the Mock no longer answers,
  run `systemctl --user stop plasma-mock-ppu.service`, then press Stop.
- **Start at boot.** `plasmactl install|deploy local-control-station --mock-ppu`
  enables the unit; `--no-mock-ppu` returns to the default. Persisted in
  `profile.env` (`PLASMA_LOCAL_CONTROL_STATION_MOCK_AUTOSTART`). The former
  `..._MOCK_PPU` setting is not read, so the first deploy of this version stops
  a running Mock. A deploy without `--mock-ppu` always leaves it stopped.
- **No repository at runtime.** The Mock runs from the release venv and the
  release's `ppu-control-plane/` (built with the same `_build_control_plane`
  as the PPU Runtime release); it needs no Git, Playwright or CI fixture.
- **Platform.** This unit is Linux only. Windows and macOS have their own
  launchers (see their installer documents).

## Why this profile exists

Plasma needs one Control Station codebase that can be exercised in several environments:

```text
Linux local-control-station    -> same product code + local Manager -> configured PPU
macOS package pilot            -> same product/runtime contract
Windows package pilot          -> same product/runtime contract
```

These are deployment/package variants, not duplicated feature implementations.

## Linux reference ownership

The Linux reference implementation uses **user systemd**. Platform packages use their native service managers while preserving the same product contract.

Runtime state is separated from the Git worktree:

```text
~/.config/plasma/local-control-station/
  profile.env
  manager.yaml

~/.local/state/plasma/local-control-station/
  install.json
  manager-observations.sqlite3
  registry.json                  # Manager runtime PPU registry (created by Manager)
  bootstrap-credentials.json     # Manager Bootstrap pairing state (created on pairing)

~/.local/share/plasma/local-control-station/
  current -> releases/<git-sha-prefix>
  releases/<git-sha-prefix>/
    venv/
    web/
    catalog/          # approved Product Catalog seed + Programming Routes
```

User units:

```text
plasma-local-manager.service
plasma-control-station.service
```

The Console and Manager bind to loopback only. Public/LAN exposure is not created by this profile.

## Manager runtime (OPF S5)

The new profile Manager runs `python -I -m plasma_manager.asgi`, composing the existing Manager domain policy and PPU Bootstrap routes (`/api/registry/{alias}/bootstrap/...`) under one FastAPI/Uvicorn transport. The connected source-reference build resolves a local wheelhouse; the release venv installs only verified local wheels at its final version path. Older release directories and saved units are retained for rollback.

The Manager and Built-in Mock PPU units set `MALLOC_ARENA_MAX=2` (the Mock fleet roles inherit it). Both run thread-per-lane or thread-per-request work; without the bound, glibc keeps one malloc arena per concurrent thread (up to 8 per visible CPU) and memory freed by finished threads stays resident. G1-F measured this as the 512 MiB OOM after about 35 consecutive 64-Site Batches.

The Manager owns the Catalog-only Device Selector (`GET /api/devices/search`, reached through `/api/manager/devices/search`). The release ships the approved schema-v5 Product Catalog seed, trusted revision, and committed Programming Routes. The Manager enforces product-only mode and does not receive engineering Manifest or evidence roots. First install seeds only a missing persistent database; existing state is never silently overwritten. Incompatible prior-format data requires an explicitly authorized, evidence-preserving cutover.

Releases built before this contract have no `catalog/` directory. Re-activating such a SHA with the current script is refused; roll back with the script from that older clean checkout.

## Manager IC Selector SQLite-only cutover (Catalog Database v1)

The Manager-owned `GET /api/devices/search` (and Console BFF
`GET /api/manager/devices/search`) reads **only the active, complete
SQLite Catalog/Qualification revision** selected by `PLASMA_CATALOG_SQLITE_DB`.
The legacy Manifest and Programming Qualification registry are **not**
alternative runtime Selector authorities. Missing configuration, missing
SQLite file, invalid revision, incomplete qualification or integrity failure
returns `503 DEVICE_SELECTOR_UNAVAILABLE`, never empty success or implicit
re-import. Invalid query arguments still return 400; L0 remains internal,
L1–L3 are customer-visible, and standard Job selection remains L2/L3.

For the Linux `local-control-station` profile, the persistent Manager database
defaults to `~/.local/state/plasma/local-control-station/catalog.sqlite3`.
Set `PLASMA_LOCAL_CONTROL_STATION_CATALOG_DB` to an **existing** qualified
database path when the Controller Catalog is already provisioned elsewhere.
The canonical deployment self-test checks this exact database **before
activation**; it must not reset, replace, or seed an existing published
revision. The Manager user-systemd unit binds
`PLASMA_CATALOG_SQLITE_DB` to that database. Platform launchers use
their corresponding persistent user-state / ProgramData Catalog path, with
`PLASMA_CATALOG_SQLITE_DB` as an explicit override. Provision data separately.

Initial provisioning is an **offline, owner-authorized data operation**, not
a Selector read fallback. Use the Product Catalog and trusted revision from
the verified package. For an approved standalone build, create the same
artifact from the protected Git checkout with
`controller/packaging/tools/control-station-runtime.py publish-catalog`;
historical CI artifacts are not required. Seed only a **new** destination:

```bash
python3 -m plasma_web.catalog_sqlite_repository \
  --db /trusted/manager-state/catalog.sqlite3 \
  --seed-product /trusted/package/product.sqlite3 \
  --expected-product-revision <verified-product-revision> --actor <publisher>
```

Verify the complete qualification count, active revision, L0 exclusion and
customer search before activation. For an existing database, use the
transactional Product installer with the expected active parent, not a
fresh seed or a raw Manifest import. Git holds the accepted exact facts and
source evidence; Product SQLite does not add execution permission. Selector
availability does not decide already-admitted PPU Jobs.

**Customer-owned IC preservation is a hard upgrade invariant.**
Local Exact ICPNs and custom Profiles reside in
`controller_overlays(namespace='user_catalog')`, outside immutable Official
Catalog revisions. Official data upgrades must use the existing transactional
Publisher against the same persistent SQLite file; they must **not** replace,
copy over, delete, or reinitialize that file with a prebuilt Official-only DB.
Before and after a data update, validate exact local record/profile content,
record counts, revisions, and visibility independently from Official row counts.
Official Catalog and customer Local records may legitimately have the **same**
`(manufacturer, exact_icpn)` in distinct SQLite namespaces. An Official
Publisher update must not block, overwrite, promote or hide customer data.
The IC Selector and IC Management explicitly distinguish **OFFICIAL IC**
(authoritative published identity and Qualification) from **CUSTOMER IC**
(customer-owned, UNVERIFIED). An identical Exact ICPN does not by itself
establish that the customer Profile has been reviewed or granted hardware
execution authority.

If the customer confirms that the two records describe the **same physical
IC**, the authorized `POST /api/catalog/management/link-local-official`
operation requires an exact published Official identity, the current customer
Local revision and `confirmed_same_ic=true`. In a single `BEGIN IMMEDIATE`
transaction it moves the entire Local record and Profile to
`controller_overlays(namespace='official_profile_link')` and writes a
`LOCAL_LINK_OFFICIAL` Audit event containing the original content digest.
The stored Profile remains customer-owned and `UNVERIFIED`, with no
Qualification / Job admission promotion; the Official identity and Level
always come from the active Official revision. After a later Official rollback
removes the identity, the link is `PENDING_OFFICIAL`, the customer Profile
persists and is visibly not an Official IC until re-publication.

IC Management provides a checkbox for explicit physical-identity confirmation,
a Link button and a separate **OFFICIAL IC · CUSTOMER PROFILE** list. It
must not silently equate same-name records, auto-link customer Profiles, or
invent another manufacturer Exact ICPN. If the Local identity was truly wrong,
a separately authorized correction remains necessary; normal Official updates
must remain non-destructive for both namespaces.
Use SQLite online backup or equivalent consistent snapshot for recovery;
copying just the live `.sqlite3` file without its WAL is not safe.

This Gate 1 changes runtime read semantics and deployment contracts, **not**
an existing SWPC installation or persistent Catalog. Production cutover must
first establish the real Manager database path and backup/rollback eligibility;
a GitHub-hosted Mock is not evidence of a successful SWPC migration.

## PPU target contract

The target is configured explicitly and is not hard-coded to SWPC or PYNQ-Z2.

Accepted endpoint form:

```text
http://HOST[:PORT]
https://HOST[:PORT]
```

The value must identify the **full Plasma Gateway root used for managed control**, not a narrower diagnostics/status proxy. Embedded credentials, query strings, fragments, and nested paths are rejected.

Examples:

```text
Gateway on the same host
http://127.0.0.1:18080

Real Z2 on a trusted local network
http://192.168.10.21:18080
```

The former SWPC host `127.0.0.1:18081` diagnostics/status ingress was retired by Issue #549 and must remain unused. It is not a valid Local Control Station PPU endpoint. Port `18081` remains architecturally valid only as the independent Bootstrap/recovery service on real Z2 and inside the private QEMU simulated-Z2 target.

The Manager/BFF target alias is fixed by deployment configuration. Browser selection does not rewrite the backend target.

## Install

First install requires an explicit PPU endpoint:

```bash
./scripts/plasmactl install local-control-station \
  --ppu-alias swpc-ppu \
  --ppu-endpoint http://127.0.0.1:18080
```

Optional overrides:

```text
--python PATH
--ppu-alias ALIAS
--ppu-endpoint URL
--console-port PORT
--manager-port PORT
```

Default local ports:

```text
Console/BFF  127.0.0.1:18190
Manager      127.0.0.1:18280
```

These are intentional `local-control-station` profile defaults, not replacements for the generic/package Manager default `18180`. See `docs/deployment/port-profile-matrix.md` for the canonical cross-profile map.

`install` builds an immutable release, writes profile configuration and user-systemd units, and enables the units. It does not start them.

A failed or interrupted `install` or `deploy` can simply be run again. An
incomplete release is removed: at once, or by the next run after a `SIGKILL` or
a power loss. A failed first `install` also removes its activation link, units
and evidence. A failed `deploy` restores the previous release, configuration
and services. Complete releases, configuration of a first install, and the
Production Log are never removed.

## Maintenance check and repair

First installation is two commands: `plasmactl install local-control-station`,
then `plasmactl deploy local-control-station`. The PPU may be offline.

Two questions have two owners:

- **Software maintenance** (`deploy`, `restart`): is something programming
  **right now**? plasmactl decides.
- **Programming a Job:** is everything known that is needed to do it safely?
  The Manager and the PPU decide, for every Job.

`deploy` and `restart` run `scripts/plasma_cs_deploy_preflight.py --maintenance`
(read-only). They are refused only while

- the running Manager says that a Batch or Run is unfinished, or
- a reachable PPU of the Manager's registry reports active Jobs or an `ACTIVE`,
  `ACQUIRING` or `RELEASING` Reservation. It ends by itself; try again later.

Everything else is printed as `NOTE:` and refuses nothing: an offline PPU, a
Manager that does not run, a missing or damaged Production Log, an open
`OUTCOME_UNKNOWN`, a pending evidence ACK, a PPU in recovery. Maintenance
changes none of them: an UNKNOWN stays open and still blocks programming. An
offline PPU is neither busy nor proved safe.

`deploy` checks before the build and again right before the change, `restart`
right before the change. For this last check the Console, where operators start
work, is stopped; after a refusal it runs again. This is not an atomic admission
lock: a client that talks to the Manager or a PPU directly is not stopped.

`deploy` also refuses a version that cannot read a Production Log which the
installed version reads.

| Damage | `restart` | `deploy` |
|---|---|---|
| `install.json` lost or not matching the active release | refused, names `deploy` | writes it new |
| Active release damaged or missing | refused, names `deploy` | builds it again under the next free name (`<sha>-2`); the damaged one is kept |
| Configuration or unit missing | refused, names `deploy` | writes it new; `--ppu-endpoint` is needed if `profile.env` is lost |
| Product Catalog missing | restarts, then reports the failure | refused until confirmed, see below |

Damage inside a release that its own self-test does not see: delete its
`release.json` and deploy again.

**Missing Product Catalog.** Programming Profiles saved in it cannot be
recovered from the installation. Restore a backup to the same path, or accept
the loss with `deploy --rebuild-catalog`: the new Catalog holds product data
only. Left-over SQLite journal files are renamed to `*.lost.*` and kept. An
existing Catalog is never replaced, also when it is damaged; move it away first.
A Catalog outside the profile (`PLASMA_LOCAL_CONTROL_STATION_CATALOG_DB`) is
never rebuilt.

A profile that went through the v1 cutover below keeps its stricter rules: its
archive, receipt and Production Log HEAD must exist.

Without `--maintenance` the same script is the strict read-only review of the
open transactions; `deploy` and `restart` do not depend on it.

## Production Log v1 → UEL v2 (lossless one-time cutover)

Ordinary `plasmactl deploy local-control-station` remains the single
deployment entrypoint. When the installed Manager has a v1 Production Log,
the existing profile performs a one-time archive, not history deletion,
a new history database, or a `--dev-fresh-state` upgrade.

- Perform exclusive owner-managed maintenance: no other Console, CLI, or
  direct PPU producer can submit work during the operation. Stop the managed
  Console, reconcile persisted Starts, Runs, Batches and pending evidence
  ACKs against the running old Manager, and verify every enrolled PPU's
  actual execution state, not a seed endpoint or cached Fleet label.
- Before moving any log, the exact-release `pending.json` and the existing
  Manager's systemd condition fence must be durable. Stop the Manager,
  prove the owned unit and Console are inactive with no MainPID, verify the
  loaded fence and acquire the existing log writer lock. Recheck the
  transaction/formal history identity and complete Fleet. Any unknown,
  changed, unreachable or unresolved evidence blocks the cutover.
- Preserve the original directory by same-filesystem rename into
  `local-control-station.production-log-v1/production-log`, alongside
  `custody.json` (raw file hashes, lengths and count, resolved-record
  identity, export hash, exact release binding) and `history.jsonl`
  (lossless derived history export). Retain the exact installed v1 release
  used as reader. The existing Catalog and other Controller state stay in
  their original namespace; no history is inserted into the new log.
- Only after the new v2 release, configuration, units and install evidence
  are durably bound and the sealed archive and Fleet rechecked, use the
  actual v2 writer to stage and seal its empty initial epoch. Atomically
  place that initial log (including its HEAD) at the active location,
  then publish `activated.json` by renaming the intent. This is the boundary before
  the first possible v2 admission. The old release is no longer an
  activation or rollback target. Preserve both log epochs on failure.

**Recovery:** a remaining `pending.json` means repeat the same ordinary
deploy from its exact target SHA, without deleting the marker or starting
an alternative Manager. This rechecks the retained source/target and
archive, and resumes only if transaction and Fleet evidence still match.
If both active and archived logs exist while pending, only an exact match
to the sealed empty v2 startup receipt may resume. If the release binding
or data differ, or a Manager runs after archival, stop recovery and
reconcile the evidence. Do not infer safe rollback. Once
`activated.json` exists, inspect the current v2 Manager and reconcile
unknown outcomes; do not restore the old log. When no active Manager is
running, the installed v2 release can be recovered with the existing
restart path (preserving its open/UNKNOWN transaction state). When it is
already running, use the existing status and reconciliation paths before
any restart. A missing active v2 HEAD, missing activation receipt, or a v1 release
after activation is not a fresh installation; fail closed. The generated
Manager unit also requires the retained archive and active HEAD through
native systemd path conditions, so automatic startup after a reboot cannot
silently initialize an empty ledger without passing the CLI checks.
Restore verified custody before restarting; do not use dev-fresh on this
formally archived profile.

**History access:** the preserved JSONL is queryable offline and may be
exported again using the retained v1 release interpreter and the existing
`scripts/plasma_cs_deploy_preflight.py --state-dir ARCHIVE --legacy-review`
or `--legacy-export NEW_FILE` (never overwrite the archive).
Compare the archive and export to `custody.json`. v2's live history API
shows its own epoch; this archive is not imported into the v2 live ledger
or used to reissue historical Jobs. This is a bounded historical custody
path, not a second runtime or a compatibility service.

## Development-mode clean State cutover (Replace, Not Migrate)

For the single-owner development laboratory, use **one explicit opt-in** to
replace the active Control Station's transaction state with a new empty
namespace while retaining Manager pairing. It does **not** convert historical
v1/v2 Journals, copy old transactions as live admission evidence,
or silently acknowledge UNKNOWN outcomes.

```bash
# Only in an approved, clean, committed Control Station source checkout on SWPC.
# No currently executing programming Jobs; no new Console/Manager admission
# during cutover. Never operate a DUT or Z2 runtime from this command.
./scripts/plasmactl deploy local-control-station --dev-fresh-state
./scripts/plasmactl verify local-control-station
./scripts/plasmactl status local-control-station
```

This is a **destructive-to-active-development-state** operation, not a
production upgrade. It preserves all old data without deletion, by moving the
entire existing `~/.local/state/plasma/local-control-station` directory to
a timestamped `local-control-station.archive.*` sibling. Only after the
Console and Manager services are stopped, with PPU execution still observed
idle, is a new State directory created. Old Journals remain only in the
archive. Existing `registry.json` and `bootstrap-credentials.json` are copied
unchanged into the new State, preserving the paired Device ID, Controller ID,
generation and credential; absent files remain absent for an unpaired install.
The Manager uses the configured PPU seed only when no Registry file exists.

The immutable new release is constructed **before** stopping the services.
The CLI checks the configured PPU's read-only `GET /api/status` before
build, after build and again after the two SWPC user services stop. Each
check requires `busy=false`, `active_job_count=0`, and empty execution
owner identity. An unavailable PPU, any active Job or unknown owner is
BLOCKED. Stopping the local Manager closes the managed admission entrypoint;
it does not block a separate external operator with direct PPU access, which
remains outside this single-owner development profile.

The CLI preserves old release/config/systemd artifacts and performs its
existing post-activation verification. On a command error it restores the
prior release, config and archived State, then restarts the original services.
Any partially created new State is saved as
`local-control-station.failed.*` for diagnosis. An abrupt power loss or
`SIGKILL` during the rename is **not** a proved automatic rollback; inspect
the archived state, installed SHA and user units before recovery. No
unattended fleet/production migration claim is made.

**Default `deploy` (without the flag) keeps the Controller state and its open
transactions.** `--dev-fresh-state` is not accepted by install, verify
or status. The flag never changes PPU/Z2 firmware, FPGA, Site or DUT power.

## Machines on other hosts (AF-01)

An MES, a handler or `plasmactl` on another host programs through a TLS front on
this host. The Manager and the Console stay on loopback. Off by default.

1. Choose a host name for machines only. The Console is not served on it.
2. `systemctl --user edit plasma-control-station.service`, then restart it:

   ```ini
   [Service]
   Environment=PLASMA_MACHINE_API_ORIGIN=https://machine.example.com
   ```

3. Run the TLS front, for example Caddy:

   ```text
   machine.example.com {
       @machine path_regexp ^/api/machine/([a-z0-9/]+|programming/work-orders(/[A-Za-z0-9][A-Za-z0-9._-]{0,63}(/(close|handler-events))?)?)$
       handle @machine {
           request_body {
               max_size 29MiB
           }
           reverse_proxy 127.0.0.1:18190
       }
       respond 404
   }
   ```

4. Issue a [credential](../development/plasma-manager.md#callers-and-machine-credentials-af-01)
   and use it on the other host:

   ```bash
   plasmactl diagnose --all --manager-url https://machine.example.com --credential-file cell-1.token
   ```

An installation made before the Handler events has a rule without
`handler-events`: its front answers 404 until the line above replaces it.

Rules for any front:

- Point it at the Console port, never at the Manager port. It must run on this host.
- Match the whole path, not only the prefix: `/api/machine/%252e%252e/manager/...`
  passes a prefix rule. The Console refuses it on the machine host name as well.
- Keep `Host` and set `X-Forwarded-Proto` itself; never pass on the client's value.
  Some fronts replace `Host` by default. With `X-Forwarded-Proto` the Console
  then refuses every request; without both it cannot tell the front from the
  local Owner.
- **Only the Caddy configuration above is checked. Any other front or rule is
  BLOCKED** until the same check passes with it: no path below, plain, encoded
  or encoded twice, with or without a credential, may answer anything but 400,
  401, 403 or 404.

  ```text
  /api/machine/../manager/registry
  /api/machine/%2e%2e/manager/registry
  /api/machine/%252e%252e/manager/registry
  /api/machine/programming/work-orders/%252e%252e/%252e%252e/%252e%252e/manager/registry
  /api/machine/programming/work-orders/WO-1/site-cleared
  ```
- Do not publish the Console under any other name. It has no login.

## Deploy

```bash
./scripts/plasmactl deploy local-control-station
```

The profile activates the repository's **current clean committed HEAD**. It does not run `git pull`, merge, checkout, reset, or other source-control mutation. The source may be a primary clone or a linked `git worktree`; either must be clean.

Deployment flow:

```text
clean committed source
        |
        v
build/reuse immutable release
        |
        v
write Manager target + Console/BFF units
        |
        v
switch current release
        |
        v
restart local Manager
        |
        v
restart Console/BFF
        |
        v
local runtime verification
        |
        +-- PASS -> keep activation
        |
        +-- FAIL -> restore previous release/config/units
```

An unreachable PPU does **not** invalidate the Control Station deployment itself. PPU reachability is reported separately because:

```text
Control Station readiness != PPU readiness != Programming readiness
```

However, if the configured PPU is reachable and `/api/health/live` succeeds while `/api/settings/sites` is unavailable, verification fails closed. That condition proves the configured endpoint is not the managed-control Gateway surface, which is a deployment configuration error rather than temporary PPU unavailability.

## Verification

```bash
./scripts/plasmactl verify local-control-station
```

This verifies:

- install evidence and active immutable release agree;
- both user-systemd units are Plasma-owned and active;
- Console is in managed mode;
- Console BFF points to the local Manager;
- fixed PPU alias is injected into the BFF;
- the new Manager unit runs `plasma_manager.asgi` and points at the release Device Selector Catalog;
- `manager.yaml` declares the profile runtime registry state path;
- Manager liveness passes on loopback;
- Manager `GET /api/devices/search` returns HTTP 200 on loopback (Manager-owned Catalog, never relayed to a PPU);
- Console root responds on loopback;
- a reachable configured PPU exposes the managed Site configuration surface rather than only a restricted diagnostics/status surface.

The configured PPU `/api/health/live` is probed as additional evidence. An unreachable target remains non-fatal for **Control Station deployment qualification**, but a reachable target with an incompatible managed-control surface fails configuration verification.

It does not prove:

```text
PPU execution readiness
PYNQ-Z2 / ARM qualification
PS <-> PL integration
FPGA behavior
Site electrical behavior
real IC erase/program/verify
8-Site hardware concurrency
```

Those are separate target/hardware acceptance layers.

## No public name

No tunnel or public name leads to the Console: it has no login. The Cloudflare tunnel on SWPC serves other sites and has no PLASMA route (checked 2026-12-27). For other hosts see "Machines on other hosts (AF-01)".

## macOS / Windows

`plasmactl local-control-station` is **not** the macOS or Windows installer.

The existing macOS/Windows package pilots preserve the same logical runtime contract:

```text
Control Station Console/BFF
        |
        v
Manager
        |
        v
PPU API
```

Only packaging/service integration changes by OS. Product features, Programming workflows, Manager contract, and PPU API remain shared.

## Real Z2 qualification profiles

Real hardware is a separate deployment family:

```text
z2-ps      implemented Real Z2 PS-only deployment/qualification profile
z2-full    future PS + PL + Site/Programming qualification
z2         intentionally unavailable until z2-full is qualified
```

`z2-ps` being implemented does not mean the current revision is qualified on a real board; real-board install/readiness/PS-loopback evidence remains a separate acceptance step.
