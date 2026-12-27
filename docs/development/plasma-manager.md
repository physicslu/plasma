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
| `observe` | `GET /api/fleet` (scoped view), `/api/devices/search`, `/api/programming/history`, `batches/{id}`, `batches/{id}/cycles`, `starts/{id}` |
| `submit` | `POST /api/programming/starts`, `starts/{id}/void`, `batches`; `GET starts/{id}` |
| `stop` | `POST batches/{id}/stop` |

Every other route is `403 machine_action_denied`, Manual Continue and UNKNOWN
acknowledgement included. The scope names PPUs, their Sites and the operations;
one target outside it refuses the whole Batch (`403 machine_scope_denied`). A
machine sees only the starts, Batches, Cycles and history it submitted;
another client's look like unknown IDs. Its records carry `submitted_by:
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
route answer 404 there. Setup: [Machines on other hosts](../deployment/local-control-station.md#machines-on-other-hosts-af-01).

Unused starts: at most 16, of them 4 for one machine and 12 for all machines.
More are refused (`429 programming_start_capacity`); none is dropped for another
client. A client that will not use a start voids it; otherwise it ends after 30 minutes.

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
