# PLASMA — Manager / Backend Engineering Contract

> Domain-specific contract. Read with [AGENTS.md](../../AGENTS.md) and [Common](plasma-development-common.md) for Plasma Manager, Controller, Gateway routing and REST backend.

## Scope
- Plasma Manager, Gateway/Controller/BFF, REST APIs, backend routing, deployment coordination and related service behavior.
- SWPC hosts Web/Controller/BFF; PPU/Z2 PS hosts the embedded programming runtime. Do not move live OpenOCD to SWPC.
- Preserve canonical one-based Site identity, Protocol v3.3 and Web REST v3 unless an approved change replaces the contract and all dependents together.
- Manager is bounded managed PPU routing, not an assumed universal scheduler. Inspect actual endpoints, process ownership and ports before edits.
- PPU deployment is not Manager-owned (DPS-01). The PPU Bootstrap owns the one `operation_state` and admits, owns and completes every deployment; the Manager's Bootstrap upload/deployment routes are a stateless signed transport for the Console, and Manager admission only reads `operation_state` (programming admission and Registration changes are refused unless it is IDLE or PROGRAMMING). Do not reintroduce a Manager update lease, update lock, deployment relay ownership or completion check. Contract: [PPU Deployment — Start Here](../deployment/ppu-deployment-start-here.md).
- Changes to PPU-facing API also load [Embedded](plasma-embedded.md); changes to Web-facing API also load [Web](plasma-web.md).
- Update callers, tests, fixtures and documentation in the same change under Replace-by-Default.

## Current software architecture

PPU-local path:

```text
Browser / Plasma PPU Console
        |
        | HTTP REST polling / Web REST v3
        v
Plasma Gateway
        |
        | Plasma Protocol v3.3 / PLASMA33
        v
Plasma Server :9900
        |
        v
SiteManager / SiteWorker
        |
        v
Interface / Handler
        |
        v
MockInterface today; Z2/FPGA/real-target validation is separate
```

Managed Control Station path:

```text
Browser
    |
    v
Control Station Console/BFF
    |
    v
Plasma Manager (registry / fleet observation / bounded managed PPU relay)
    |
    +--> PPU A Plasma Gateway -> local execution
    +--> PPU B Plasma Gateway -> local execution
    +--> ...
```

Implementation facts:

- Plasma Gateway uses Python standard-library `ThreadingHTTPServer`.
- It is **not FastAPI**.
- It does **not use WebSocket**.
- Web Console uses REST polling.
- `plasma_manager` is optional and not required for local PPU execution (standalone PPU only). For a Control Station it is required; see the next bullet (U10, schema v7).
- Manager deployment is required: the Control Station is Manager-managed only (U10); the integration profile accepts only `PLASMA_MANAGER_ENABLED=1` (schema v7).
- Manager fleet observation is read-only, but Manager also owns explicit bounded control relays. The managed allowlist includes health/status/settings surfaces plus current Job, Programming Asset, Engineering session/target, Site Desired/runtime-activation and network-commissioning routes. The legacy PPU `POST /api/batches` and its Batch/Target cancel writes are not relayed through Manager; canonical Batch writes use Manager's `/api/programming/batches` routes. Job relay remains for current Mock/CD and compatibility callers pending separate migration.
- Managed routing is **not** a generic reverse proxy. Exact methods and paths are allowlisted in `controller/manager/src/plasma_manager/server.py`; Browser traffic reaches those routes through the same-origin BFF.
- Job execution remains PPU/Gateway-owned. Programming Batches are Manager-owned (`/api/programming/batches`) and submit their Jobs through Manager's own PPU client, not through this relay. For other allowlisted routes Manager relays commands and observations to the selected PPU; it does not replace the PPU execution engine.
- Site Desired reads/writes remain PPU-owned. Manager relays the allowlisted Site settings routes and the explicit `If-Match`/idempotency/security headers required by that contract.
- Manager still does not provide automatic PPU discovery, a general Fleet write API, or an independent central authentication/scheduling policy layer.
- Mock programming success does not prove hardware programming.

ADR-0012 authorizes FastAPI/Uvicorn for Controller Manager only. The PPU Gateway remains standard-library HTTP; SSE and React EventSource are separate follow-up PRs, and WebSocket is not part of Phase 1A.

## Runtime services and ports

Service management is defined by `scripts/plasmactl`. Port numbers are profile-specific defaults; use `docs/deployment/port-profile-matrix.md` as the canonical cross-profile map rather than assuming one Manager port applies to every deployment.

| systemd service | Default port | Canonical role |
|---|---:|---|
| `plasma-server.service` | 9900 | Plasma PPU Programming Server / Protocol v3.3 TCP Server |
| `plasma-web.service` | 18080 | Full Plasma Gateway |
| `plasma-vite.service` | 5173 | Plasma PPU Console development/demo runtime |
| `plasma-manager.service` | 18180 | Generic/integration/package Manager default; registry, fleet observation, and bounded managed PPU relay |

The Linux `local-control-station` profile intentionally uses Console/BFF `127.0.0.1:18190` and Manager `127.0.0.1:18280`. The former SWPC host `18081` diagnostics/status ingress was retired by Issue #549 and must remain unused. On a real Z2, `:18081` remains the independent Bootstrap/recovery service. These are profile contracts, not accidental drift.

Packaged PPU deployments must bind `plasma-server.service` and `plasma-web.service` to the same explicit canonical PPU configuration path. Site Desired persistence requires directory-level create/rename permission for atomic replacement; grant that write boundary only to the Plasma Gateway service and only for the managed Plasma configuration root. `plasma-server.service` remains read-only for canonical configuration. A successful Save Desired changes persistent desired state only; runtime activation is a separate explicit operation.

Useful commands:

```bash
plasmactl status
plasmactl ports
plasmactl test
plasmactl restart
plasmactl logs
plasmactl deploy
```

`plasmactl test` is the preferred full integration-host validation for cross-stack changes.

Normal deployment flow:

```text
GitHub main
   -> fast-forward update
   -> re-exec latest plasmactl
   -> full relevant validation
   -> regenerate/reconcile systemd units
   -> restart configured services
   -> health check
```

Do not bypass failed tests and restart new code as if validation succeeded.

## Site execution invariants

The PPU Runtime owns Flash outcome policy, `JobRequest.max_retries`,
`attempt_history`, `retry_backoff_s`, and any decision to mark a Job failed
or block a Site after exhausted retries. Each attempt creates a fresh hardware
session. Plasma Manager only relays and observes PPU Jobs; PPU HTTP retry is
separate from Flash retry.

Unless a real shared resource requires synchronization:

- Sites execute independently.
- A Site must not wait for an unrelated Site pipeline.
- Per-Site cancellation must not cancel unrelated Sites.
- Batch cancellation is authoritative for batch classification when it races terminal Job success; the underlying final Job result remains truthful.
- `program` means write only.
- A complete programming flow is composed explicitly, e.g. `erase -> program -> verify`.
- Batch operation selection may include any subset of Erase / Program / Verify / Read.

For Program/Verify, a PPU-wide Normalized Image lease may synchronize Sites because one physical PPU must not execute different target Images concurrently when they share programming resources.

## Python environment and domain rules

Python project:

```text
software/python/
```

`pyproject.toml` is authoritative. Baseline is Python >= 3.11.

Preferred test command:

```bash
cd software/python
.venv/bin/python -m pytest -q
```

Canonical Python/domain vocabulary includes:

```text
PPUConfig
SiteConfig
SiteManager
SiteWorker
SiteState
ppu_id
facility_id
site_id
ProgrammingAsset
ProgrammingAssetType
ProgrammingAssetFormat
NormalizedImage
JobRequest.image
image_size
image_sha256
```

Retired Programmer/Channel domain vocabulary and old programming-data vocabulary must not appear in canonical production code. Do not create compatibility aliases unless an explicit new architecture decision reintroduces a real compatibility requirement.

## Manager and backend architecture boundaries

These facts must not be mistaken for implemented capabilities:

1. Python supports >=3.11; CI and integration host may use different allowed minor versions.
2. Integration deployment uses Plasma Gateway port 18080 while `plasma_web.gateway` retains a code-level local default of 8080.
3. Plasma Gateway is standard-library HTTP + REST polling, not FastAPI/WebSocket.
6. Only binary Image Asset normalization is implemented; other declared Asset formats/types are extension points, not validated functionality.
7. Programming Recipe/Package is an architectural direction, not yet an implemented execution contract.
8. Plasma Manager implements registry/fleet aggregation, Manager-owned programming Batch coordination, and bounded managed PPU command routing for the current Control Station contract. The PPU legacy Batch POST relay is denied; Job, Programming Asset and Site/network relays remain independently allowlisted. It is not a generic reverse proxy; automatic discovery, general Fleet write orchestration, and an independent central auth/scheduling policy remain outside the current contract.
10. Site Desired persistence and Runtime activation are separate contracts. Current P3-capable deployments support explicit bounded runtime activation through the activation helper/server-control sockets; saving Desired state alone never implies that runtime activation occurred.

Web-specific boundaries are owned by [plasma-web.md](plasma-web.md); hardware validation limits by [plasma-embedded.md](plasma-embedded.md). Global validation evidence requirements remain in [AGENTS.md](../../AGENTS.md).

## Python validation commands

```bash
cd software/python
.venv/bin/python -m pytest -q
```

## Programming operations (one Job, `operations` list)

Erase / Program / Verify run as ONE `programming` Job with an ordered `operations` list (one Job ID, lease, Job Binding and receipt); `read` is an independent Job submitted as its own one-Site, one-Cycle Manager Batch (`operation: "read"`; the alias-scoped single `programming/plans` + `runs` retired in U2 with `410 programming_route_retired`); `flash_cycle` is retired and rejected by current admission. Normative detail: [OPF Programming Operations v1](../architecture/opf-programming-operations-v1.md). Host-only tests are not a hardware qualification of any operation.

Completion Policy / Programming Profile v2 (Phase 2): a programming request may carry `target_finalization` (`NO_RESET` default, `RESET_HALT`, `RESET_RUN`; `read` → `422 read_finalization_denied` unless `NO_RESET`). The plan derives the Profile from the Route Resource Set, reads the installed `execution_capabilities` from site-scoped `/api/status`, refuses an invalid Plan (`422 execution_plan_denied`) and sends `execution_intent` with the Job; the Receipt confirms the PPU's Plan digest (`EXECUTION_PLAN_NOT_CONFIRMED`) and the requested/executed/observed finalization (`FINALIZATION_NOT_CONFIRMED`, `FINALIZATION_FAILED`, never retried by the Batch). Contract: [Programming Profile v2](../architecture/opf-programming-profile-v2-provider-neutral.md).

Programming Profile v2 Phase 3: the Manager owns Controller-local Profiles (`plasma_manager.programming_profiles`, stored in the Manager SQLite Catalog database `PLASMA_CATALOG_SQLITE_DB`, schema v4 tables `programming_profiles` / `programming_profile_revisions`) at `GET|POST /api/programming/profiles` and `GET|PUT|DELETE /api/programming/profiles/{id}` (revision-checked, `409 profile_revision_conflict`; delete keeps history). A Batch may carry `profile {profile_id, revision[, snapshot_sha256]}` + `target_finalization`; `_start` freezes the exact snapshot once (before the start is consumed) and every Site / Cycle / Retry uses it through `profile_v2.apply_profile` → effective Route → Resource Set. Receipts carry `programming_profile` and `provider_settings`. No Profile call touches a PPU.

EMode Batch Retry / Stop Policy is Manager-owned (`programming_batch.py`): [EMode Batch Retry / Stop Policy v1](../architecture/emode-batch-retry-stop-policy-v1.md). Manual Repeat and its statistics (cumulative attempt counters, cursor-paged Cycle History `GET programming/batches/{id}/cycles`): [Batch Statistics v1](../architecture/unified-8site-scheduler-repeat-work-order-v1.md) §4.2. A Job the Site Worker refused before any hardware access is a BLOCKED Run (`SITE_DENIED_BEFORE_HARDWARE`, SAFE_OFF `NOT_TOUCHED`), never a Cycle FAIL; the Site waits for Continue. Only the structured Worker statement counts, judged identically by Manager and PPU: [Site Safety Evidence v1](../architecture/site-safety-evidence-v1.md).

A Start whose HTTP answer was lost is reconciled against the Manager journal by its Manager-issued `start_id` (read-only `GET programming/starts/{start_id}`): [Programming Start Outcome Reconciliation v1](../architecture/programming-start-reconciliation-v1.md).

### Callers and machine credentials (AF-01)

| Caller | How the Manager knows it | May do |
|---|---|---|
| Local Owner | loopback request without `Authorization` ([ADR-0008](../adr/0008-local-owner-mode.md)); trust in the host, not an identity | everything, as before |
| Machine | `Authorization: Bearer plasma_mc_<id>.<secret>` | only the routes below, inside its scope |
| Anything else in `Authorization` | — | `401 machine_credential_refused`; it never becomes the Owner |

The PPU pass-through routes (`/api/ppus/...`, `/api/registry/{alias}/network-commissioning`)
still hand a caller's own PPU `Authorization` to the PPU; a machine credential
is refused there and never forwarded. A write with an `Origin` header is
refused (`403 browser_write_refused`): browsers write through the BFF.

| Action | Routes |
|---|---|
| `observe` | `GET /api/fleet` (scoped view), `/api/devices/search`, `/api/programming/history`, `batches/{id}`, `batches/{id}/cycles`, `starts/{id}`, `work-orders`, `work-orders/{id}` |
| `submit` | `POST /api/programming/starts`, `starts/{id}/void`, `batches`, `work-orders`, `work-orders/{id}/close`; `GET starts/{id}`, `work-orders`, `work-orders/{id}` |
| `stop` | `POST batches/{id}/stop` |

Every other route is `403 machine_action_denied`, Manual Continue and UNKNOWN
acknowledgement included. The scope names PPUs, their Sites and the operations;
one target outside it refuses the whole Batch (`403 machine_scope_denied`). A
machine sees only the starts, Batches, Cycles and history it submitted, and the
Work Orders it submitted or is the Handler of; another client's look like unknown IDs. Its records carry `submitted_by:
"machine:<id>"`, taken from the credential; Owner records carry no such field.

Credentials live in `machine-credentials.json` next to the registry state (0600,
SHA-256 digests only). They are managed on the Manager host; no route does it:

```text
python -m plasma_manager.machine_auth --config manager.yaml issue cell-1 \
    --site ppu-01:1,2 --action observe --action submit \
    --operation erase --operation program --operation verify --token-file cell-1.token
python -m plasma_manager.machine_auth --config manager.yaml renew  cell-1 --token-file new.token
python -m plasma_manager.machine_auth --config manager.yaml revoke cell-1
python -m plasma_manager.machine_auth --config manager.yaml list
```

Run it as the user the Manager runs as: a file of another user is unreadable
for the Manager, and then every machine is refused. Lifetime: 90 days, at most 365. The secret is written only to the new token
file. Changes apply to the next request without a restart; an accepted Batch
goes on. `renew` ends the old secret and keeps the identity; a revoked ID is
never used again. A damaged file refuses every machine and leaves the Owner.

Loopback only, without an option: a configuration with any other `manager.host`
(wildcard, LAN address, name) is refused at start-up, and a request whose peer
address is not loopback gets `403 loopback_required` on every route, with or
without a credential. No proxy header is read. A tunnel or proxy on this host
still makes its remote callers look local, so none may point at the Manager
port. Other hosts use `https://<machine host>/api/machine/<resource>`, which the
BFF relays to `/api/<resource>` for the routes above and no others:

- off (503) unless `PLASMA_MACHINE_API_ORIGIN` holds an HTTPS origin and the
  Console listens on loopback, behind a TLS front on the same host;
- 403 unless the front reports `X-Forwarded-Proto: https` for that host name;
- 401 without a machine credential, before anything is sent to the Manager.
  The Manager alone verifies it and its scope, on every request;
- only `Authorization`, `Accept`, `Content-Type`, `Idempotency-Key` and
  `If-Match` are passed on; no forwarded or identity header is.

That host name serves nothing but `/api/machine/`: the Console and every Owner
route answer 404 there. Setup: "Machines on other hosts" in [Local Control Station](../deployment/local-control-station.md).

Unused starts: at most 16, of them 4 for one machine and 12 for all machines.
More are refused (`429 programming_start_capacity`); none is dropped for another
client. A client that will not use a start voids it; otherwise it ends after 30 minutes.

### Customer Programming Routes (#2012)

`icpn` names the physical IC, `route_id` the resources that program it. A
customer Route is one `plasma.opf.programming-route.v1` file whose `route_id`
starts with `customer.`; no official Route may use that prefix. The files are in
`customer-routes/` next to the registry state, so an update keeps them. They are
managed on the Manager host, as the user the Manager runs as; no route of the API does it:

```text
plasmactl route add    --manager-config manager.yaml --file my-route.json
plasmactl route list   --manager-config manager.yaml
plasmactl route remove --manager-config manager.yaml --route-id customer.my-route
plasmactl program submit --route-id customer.my-route --icpn MY-IC ...
```

In the Web the choice is on both Consoles (`/fleet` and `/fleet/mock`), each with
its own selection: Target IC also offers the ICs of the local list, and
Programming Resources offers the customer Routes of the chosen IC next to the
official one, each marked `CUSTOMER / NOT QUALIFIED`. `GET
.../programming/routes` lists as `customer_routes` those for the class of that
PPU; for a PPU of unknown class the field is absent.

Before a customer Route runs on a real IC, the customer makes sure of what PLASMA
does not check: that the Site supplies the voltage this IC needs, and that the
Flash addresses, sizes and target configuration in the file are those of the IC.
A wrong file can erase the wrong range or lock the IC. The PPU cannot prove which
IC is in the socket.

- Without `route_id` only official Routes are considered. A customer Route is
  used only when a Batch names it, and never instead of an unknown one.
- The Manager refuses it (`403 customer_route_ppu_class`) unless every PPU is
  proven to be of its class: a Route for the Mock platform runs on Mock PPUs only,
  any other on physical PPUs only, and none on a PPU of unknown class. This is
  read again before a Bundle is activated and before every Job.
- A damaged file refuses its own `route_id` only (`422 customer_route_unavailable`);
  `route list` shows why. A damaged official file still stops all programming.
- A Batch reads the file once at its start. Its record keeps the Route, its
  SHA-256, the Bundle and FPGA Image hashes and `CUSTOMER / NOT QUALIFIED`; every
  Cycle of the permanent history names the Route.
- A saved Programming Profile may have a customer Route as its base. The Batch
  names both; the Profile alone never chooses the Route (`422
  profile_route_unavailable`). The Web selects such a Profile but does not edit it:
  create it with `POST .../programming/profiles`.
- A Work Order may name a `route_id`; its Batches name the same one. The order
  keeps the SHA-256 of a customer Route, so a Route removed and added again with
  another content is refused (`409 work_order_binding_mismatch`).
- A Batch may name the content it means as well: `route_sha256`, as the Route list
  shows it. Another content is refused (`409 customer_route_changed`) before
  anything starts. The Web always sends the hash the operator confirmed.
- `route add` never replaces a Route, also when two run at the same time. A Route
  appears complete or not at all; an add cut off by a power loss can leave a
  hidden `.tmp` file, which is never read.
- Every Route, official or customer: `target/stm32f1x.cfg` is one bank, 512 KiB
  from `0x08000000`; base and end must lie inside it. A larger STM32F103 names `target/plasma_stm32f103xl.cfg`, for which the
  PPU compares the real size. For other ICs the size is as configured, not observed.

### Configs, Projects and Quick Programming (#2052)

| Object | What it is | Kept as |
|---|---|---|
| Customer Config | A Programming Profile revision with its `job`: `fpga_package_sha256`, `operations`, `target_finalization`, `retry_limit` (0 to 5) | the Profile, and one file for each revision in `programming-config-jobs/` |
| Official Config | Read-only. One exact ICPN, official Route (with its SHA-256), FPGA Image, `job` and the evidence for it | `data/opf/programming-routes/official/`, part of every Controller package |
| Project | One Config and one firmware, frozen | one file that the user keeps; the Controller keeps none |
| Quick Programming | Official Config and one firmware for one Batch; no Project is saved | the Batch record |

The state folder is next to the registry state.

A Project file is a ZIP with the members of its Bundle v3 and `project.json`
(schema `plasma.opf.project.v1`). The document holds only what the Bundle does not:
exact ICPN, Route with its SHA-256, the frozen Profile, `job`, the identity of the
programming engine and the SHA-256 of the Bundle. The name, folder, copies and
backups of the file are the user's; there is no list and no limit of their number.
One file may hold one Bundle of at most 21 MiB.

```text
GET  /api/programming/fpga-images
POST /api/programming/projects        icpn, config, image_base64, image_filename
                                      -> project, project_base64 (the file)
POST /api/programming/projects/open   project_base64 -> project
POST /api/programming/projects/export project_base64 -> project, export_base64
POST /api/programming/projects/import export_base64 -> project, project_base64
```

`config` is `{"profile_id", "revision"}`, `{"official": "physical" | "mock"}`, or
`{"project_base64"}` for the frozen Config of a Project with another firmware. Both
POST routes keep nothing. A Batch names `project_base64` (and `project_filename` for
the record), or `"quick": true` with `icpn`, `image_base64` and `image_filename`.
Beside it only `start_id`, `targets`, `repeat`, `replace_ic_before_next_cycle`,
`stop_policy`, `work_order` and `truncation_approval` are accepted: everything else is
decided by the Project or the Official Config. Both become the one Batch request with a
Bundle, so admission, activation, FPGA decision and Receipt are the same as for any
Batch. The Batch holds what it read at START; the file may then move or go.

- A file can come from anywhere, so nothing it says is believed. Open and START use
  the same check: the Bundle is written again from Route, Config and firmware and
  every byte is compared; the FPGA Image must be the one the Config names; Profile and
  `job` follow the rules for saving a Config here; the programming engine must be a
  released one. `OFFICIAL` is derived from the installed Official Config, never read
  from the file. Nothing proves who made a file: the IDs of a customer Config in it
  are a statement of the file.
- The Route must exist on this Controller with the same SHA-256. The Config and the
  FPGA Image need not: the file holds both. The PPU admits an Image by its own rules.
- The PPU must run the programming engine that the Project names. This proves the
  program file, not a complete package. The Project holds the identity of that engine,
  not its files.

**Export and Import.** An export (`.plasma-export`) is a ZIP with the unchanged Project
file, the Programmer Package it needs and, for a customer Route, `route.json`. It is
never started itself: Import checks every part, keeps the Package and gives the Project
file back. Import installs no Route and no Programmer. A customer Route that is missing
is refused; an administrator takes `route.json` out of the file and adds it with
`plasmactl route add`. An export may have at most 21.7 MiB, what one request can carry.

A **Programmer Package** is one released Programmer, unchanged, with its licence texts
and source (`scripts/programmer-package.py`). Its SHA-256 and size are pinned in
`programmer_identity.PACKAGES`; the whole file is compared before anything in it is
read, and no other file is ever kept. Packages are in `programmer-packages/` next to
the registry state; `plasmactl programmer-package list|add|remove` manages them on the
host. They do not reach a PPU: a PPU gets its Programmers with its own release.
- A Profile saved without `job` still runs as before, but no Project can use it
  (`422 config_incomplete`). `job` is never taken over from an earlier revision.
- An Official Config exists only where Route, FPGA Image and direct hardware
  evidence name the same exact ICPN. The L3 level alone creates none: today it is
  STM32F103C8T6. A saved copy with other values is a Customer Config and `CUSTOMER
  / NOT QUALIFIED`.
- FPGA Images beside the official one are added on the Manager host; no API route
  does it. The source is any Bundle v3 file that holds one. Adding an Image grants
  nothing: the PPU admits it by its own rules.

```text
plasmactl fpga-image add    --manager-config manager.yaml --file image.zip
plasmactl fpga-image list   --manager-config manager.yaml
plasmactl fpga-image remove --manager-config manager.yaml --sha256 ...
```

- Deleting a Config or Image changes no Project file and no record of a Batch.

### Intel HEX files (#2015)

`image_filename` declares the format: `.hex` / `.ihex` is Intel HEX, `.s19`, `.elf`
and the like are refused, any other name is raw binary. The Manager stores and hashes
the file as it is and parses nothing. A Mock PPU refuses HEX (`422
image_format_unsupported`), as does a PPU older than this format. Official and
customer Routes are treated the same.

- The Job Binding names the Flash window of the Route. The Site Worker decodes the
  file before any Site access: it checks every record, asks OpenOCD for the sections
  (`test_image`) and goes on only when both agree. A malformed, empty, overlapping
  or fully outside file, more than 64 sections, or a page that leaves the window is
  refused (`IMAGE_HEX_REFUSED`); no approval changes that.
- Only the pages that hold bytes of the file are erased; the rest of the Flash keeps
  its content. A page is erased as a whole.
- Bytes outside the window: the Batch ends `BLOCKED` with `TRUNCATION_REQUIRED`
  before any erase or write. `truncation` of the Batch lists the dropped ranges, their
  byte count and `plan_sha256`. To accept, start a new Batch with the same file and
  settings and `truncation_approval` = that `plan_sha256` (Web: Accept truncation;
  CLI: `--accept-truncation`). The plan covers the file SHA256, the Resource Set, the
  window and every range, so any change needs a new approval, and an approval for a
  file that needs none is refused (`TRUNCATION_APPROVAL_UNEXPECTED`).
- OpenOCD gets a file that holds the kept bytes only; it never decides what is dropped.
- The Receipt keeps the SHA256 of the original file, `image_plan` (sections kept and
  dropped), its SHA256, `truncated` and `truncation_approval`.
- `result_note` of the Batch and the Receipt says what a `PASS` does not prove:
  `TRUNCATED` (HEX), `VERIFY NOT_PERFORMED` (no `verify` in the list, so nothing was read back) or
  both. The Web, the CLI and the log show it after the result, for example
  `PASS — VERIFY NOT_PERFORMED`; `outcome` stays `PASS`. `verification` of the Receipt says
  the same as `PERFORMED` / `NOT_PERFORMED`, for HEX and raw binary files.
- A verified file has no single readback SHA256: `verified_sections` of the Cycle
  Receipt lists each range that was read back with its SHA256, and `bytes_verified`
  counts decoded bytes, never the size of the HEX text.
- Without `verify`, OpenOCD's count of written bytes must be exactly the bytes of the
  file plus the padding it reports; an IC with less Flash than the Route states fails
  with `PROGRAM_RANGE_NOT_OBSERVED`. The same rule holds for a raw binary file: an odd
  length is allowed, and `bytes_written` is the length of the file without the padding.
- One `truncation_approval` covers the Repeat Cycles and Retries of its Batch: every
  Job carries the same file, Resource Set and plan, and is checked against it again.

Three different proofs: the Bundle SHA256 (the package is intact), the file SHA256 (it
is the operator's file) and the readback SHA256 of each section (the IC holds the
decoded bytes). A HEX file's SHA256 is never compared with a readback.

Older Controller: a version from before this format opens these records and keeps the
outcome, but shows a plain `PASS` for a truncated or not verified HEX Batch. The note
is still in the record and is shown again by a newer version.

Rollback: a PPU version from before this format reports no Resource identity while a
Bundle with a HEX file is active, so it refuses every Job. The next Batch with a BIN file
activates its own Bundle and ends that; an erase-only Batch cannot.

Limits: 1 MiB of HEX text (about 370 KB of Flash content). A HEX file renamed `.bin`,
or sent without a name, is programmed as raw binary; the content is not inspected.

### Work Orders (AF-02)

A Work Order is a number of good units to make on a set of Sites, over as many
Batches as it takes. Clients: REST, `plasmactl work-order`, and machines on
other hosts at `/api/machine/programming/work-orders`. There is no Console page.
Checked with Mock PPUs only.

```text
POST /api/programming/work-orders
{"work_order_id": "WO-1", "revision": 1, "lot": "L-7", "icpn": "STM32F103C8T6",
 "operations": ["erase", "program", "verify"], "source_sha256": "<firmware>",
 "targets": [{"ppu_alias": "ppu-01", "site_ids": [1, 2]}],
 "target_quantity": 1000, "max_makeup": 20}
GET  /api/programming/work-orders            open orders this caller may read
GET  /api/programming/work-orders/{id}       counts; also the result after the end
POST /api/programming/work-orders/{id}/close {"close": "CLOSE_WORK_ORDER"}
```

`max_makeup` (0), `target_finalization` (`NO_RESET`) and `profile` are optional.
A Batch works for an order when its body also has
`"work_order": {"work_order_id", "revision", "load_seq"}`. Everything else of
the Batch, its start and its outcome is as before.

**Binding.** ICPN, operations, firmware SHA-256, Profile, lot and Sites never
change; the first unit also fixes the Asset set. A different one needs a new
Work Order (`409 work_order_conflict`). Revision + 1 may change
`target_quantity` and `max_makeup` only. If the PPU assets change, units are
`BLOCKED WORK_ORDER_ASSET_CHANGED`: close the order and make a new one.

**One unit.** One Site of one Batch is one physical unit, with its Retries; so
`repeat` is refused. `load_seq` must rise for each PPU: a load that was already
sent is refused (`409 work_order_load_repeated`). An IC that stays in its
socket and is announced with a new `load_seq` is **not** detected; see the
Handler events below for what they add.

**Quota.** A unit starts only while both hold, checked under the lock that
records its attempt:

```text
PASS + running + UNKNOWN not acknowledged    < target_quantity
PASS + FAIL + UNKNOWN + running              < target_quantity + max_makeup
```

`RUN.INTENT` holds the reservation and is on disk before the Job is sent.
Otherwise the Site is `BLOCKED WORK_ORDER_QUOTA_RESERVED` or
`WORK_ORDER_MAKEUP_EXHAUSTED`. A PASS or FAIL is counted when its Cycle settles,
in the same log group (`CYCLE.SETTLED`, `WORK_ORDER.COUNTED`): so `counts` rises
while the Batch still runs, and a FAIL gives its place back at once. Everything
else is counted in the durable group that ends the Batch. After a restart the
Manager counts from the Run results what the log does not have yet. No unit is
counted twice.

| Result of a unit | Counted as | Uses make-up |
|---|---|---|
| PASS | `pass` | no |
| FAIL after its last Retry | `fail` | yes |
| UNKNOWN | `unknown`, for good. The acknowledgement only lets its place be used again; it never becomes PASS or FAIL and is not counted twice | yes |
| Not started, or refused before the IC was touched | `blocked` | no |

**Sites.** An open order owns its Sites: a Batch without it, and another order,
are refused there (`409 work_order_owns_site`) for the Owner and for machines.
Other Sites work as before. Closing the order frees them.

**End.** `COMPLETED` when PASS equals the target and no Batch of the order
runs. `status` shows `SHORTAGE` (no make-up left; a revision can add some) or
`UNKNOWN_UNRESOLVED`. An order cannot be closed while a Batch runs or an UNKNOWN
is not acknowledged. The result is permanent: the same statement again, or a
`GET`, returns it and starts nothing. If history files were removed by hand, the
Manager cannot know their orders; a new order then names them in
`history_missing_files`.

#### Handler events (AF-03, Mock PPUs only)

An order with `"handler": "<machine credential ID>"` is loaded and unloaded by
that machine, one Site at a time. Such an order, and each session of it, is
refused on a physical PPU (`409 handler_requires_mock`): PLASMA has no evidence
that a socket is without power (AF-06). `handler` never changes.

A **session** is a Batch with `"work_order": {"work_order_id", "revision"}`,
without `load_seq` and `repeat`, for Sites of one PPU. The submitter of the order
or the Owner opens it. It lasts until the order needs no more ICs, it is
stopped, or its PPU is blocked, and at most 10,000 loads per Site.

```text
GET  /api/programming/work-orders/{id}                 "sites": one entry per Site
POST /api/programming/work-orders/{id}/handler-events  {"event", "ppu_alias", "site_id", "cycle_id"}
                                                       and "load_seq" with PresentationReady
POST /api/programming/work-orders/{id}/site-cleared    Owner only
```

| `state` | Logical event | What the Handler does |
|---|---|---|
| `EMPTY`, `session` is set | `NextPresentationReady` may come | Put an IC in, then send `PresentationReady` with this `cycle_id` and a `load_seq` above the last one |
| `LOADED` | `PresentationReady` was accepted | Wait |
| `GRANTED` | `CycleGranted`: the unit has its place in the quota | Wait |
| `RUNNING` | `JobStarted`: `RUN.INTENT` is on disk | Wait |
| `TERMINAL` | `CycleTerminal`: `result` and `proof` are there | **Wait** |
| `UNLOAD` | `SafeToUnload`, see below | Take the IC out, then send `UnloadAcknowledged` |
| `HELD` | UNKNOWN, or no proof of SAFE_OFF | Leave the Site alone. A person acts |

- **One number for each load.** The Manager makes a new `cycle_id` when the
  socket is reported empty, and when a session starts on an `EMPTY` Site: in one
  durable step with the start of the session, so that no message from before it can
  start a Job, however late it comes. A Site in any other state keeps its number.
  The same message again is answered with
  `"duplicate": true` and changes nothing. Any other `cycle_id`, or a second IC,
  is `409 handler_event_stale`. After a lost answer: read the order, send again.
- **`PresentationReady` refused** with `handler_session_not_open` (or the order
  has ended): PLASMA never had this IC; it was not programmed. Before you take it
  out, read "Before you take out an IC that PLASMA never took" in the
  [guide](handler-integration.md); a waiting time proves nothing.
- **Two statements.** `site_released` means that the PPU showed, not more than
  3 s ago, this Site idle, without a Job, not sealed and under this session's
  Reservation. `electrical_safe_to_unload` is always `false` until AF-06. Only
  `unload_permitted` lets a Handler act; it is true for Mock PPUs only.
- **Early `UnloadAcknowledged`** is `409 handler_unload_not_permitted` and leaves
  the lasting `alarm` `UNLOAD_REPORTED_WITHOUT_RELEASE` on this load. After a
  restart of the Manager this can also happen to a correct Handler: open a
  session and send it again when the Site shows `UNLOAD`.
- **`result`** is `PASS`, `FAIL`, `OUTCOME_UNKNOWN` or `NOT_PROCESSED` (no Job
  was sent: stop, quota, refusal). `NOT_PROCESSED` is counted as `blocked`.
- **Nothing happens by time.** A Site waits for its Handler without limit;
  `since` shows for how long. Other Sites go on. An UNKNOWN stops new loads on
  its whole PPU, as before; the other Sites there may still be unloaded.
- **Restart.** The state of every socket is kept. Nothing may be unloaded until
  a new session has the Reservation and the PPU shows the release again.
- **`site-cleared`**: `{"clear": "SITE_CLEARED", "reason", "ppu_alias",
  "site_id", "cycle_id"}`, sent when a person has emptied a `HELD` or `TERMINAL`
  socket. It is refused while a Job may run or its UNKNOWN is not acknowledged,
  changes no count, and is kept for good with its reason. The next Job still
  needs a new Reservation, which the PPU grants on its own evidence.
- The order completes, and can be closed, only when all its sockets are empty.

**What this cannot see.** PLASMA knows only what the Handler reports. If it
reports an exchange that did not happen, the same IC is programmed and counted
again. That needs a socket sensor or an IC identity.

A machine on another host sends the same events to
`/api/machine/programming/work-orders/{id}/handler-events`; `plasmactl work-order
event` does it from a shell. `site-cleared` has neither: the Owner sends it on
the Manager's host. For the builder of a machine:
[Handler integration](handler-integration.md).

**Going back to an older Manager.** An older Manager does not know the Handler
events and would accept a load without them: end every order that has a
`handler` first. An older Manager refuses to start
(`PRODUCTION_LOG_CORRUPT`) while the active log has Work Order lines. Nothing is
lost; start the newer one again. To go back on purpose:

1. Stop the Batches of all orders and wait until each is `finished`. An older
   Manager would close an unfinished one without counting it; the first
   Work Order version (AF-02) would count its settled units a second time.
2. Acknowledge the UNKNOWN units, or leave them: they stay latched.
3. `POST /api/programming/production-log/rotate`, then stop the Manager at once.
4. Start the older Manager. It keeps open orders in every new log, unchanged,
   but does not show them **and does not protect their Sites**: run nothing on
   those Sites that belongs to an order.
5. After the return, the orders continue with their counts. Units made in
   between are not in them.

Never delete `production-log/` or `production-history/`: they hold the counts,
the results and the open UNKNOWN units.

### Phase 1B candidate SSE contract

Manager `GET /api/events` is a server-to-server stream. It requires
`Authorization: Bearer <service token>` matching
`PLASMA_MANAGER_SSE_SERVICE_TOKEN` (32–128 base64url characters, provisioned
out of band); no default, query credentials, browser Origin or maintenance
authority. Absent configuration returns 503; invalid credentials return 401.
The BFF alone uses the service token on its fixed loopback Manager route.
Never log, commit or expose either SSE credential.

A subscription is installed before the first event, which contains
`{"v":1,"topics":["resync"]}` (possibly coalesced with other topics).
Named `invalidate` events contain version 1 and a bounded set of
`fleet`, `batch`, `cycle`, `resync` topics. Heartbeats are SSE comments.
The consumer must subscribe before fetching authoritative REST snapshots and
resume durable Cycle History from its saved cursor on every reconnect.
Events are not execution receipts, persisted replay or exactly-once delivery.
At most 64 subscribers by default; overload returns 503. A separate bounded
wait capacity avoids starving the REST worker pool. Disconnect releases the
subscription and service shutdown closes the broker before graceful HTTP drain.
This is Controller-only; PPU polling and programming ownership are unchanged.
No deployment or performance qualification is implied by this candidate.

Fleet invalidation suppresses Manager observation-clock-only changes
(`observed_at`, observation `last_success_at` / `stale_age_s`, and
last-known `observed_at`). The complete REST snapshot remains fresh.
PPU/Site state, stale/current status, persistence health, refresh error
transitions and recovery still invalidate. Phase 1C may display age locally
and use low-frequency REST reconciliation; no PPU polling change.
