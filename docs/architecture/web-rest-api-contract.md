# Plasma Web REST API Contract

> **API-layer distinction:** This document governs PPU-facing REST v3, not the Web application's Manager BFF routes (`controller/web/app/api/manager/`) or the separate `/api/fleet` frontend aggregation route. Route availability and authorization must be checked against `software/python/plasma_web/gateway.py`, `secure_gateway.py`, and endpoint tests; a documented route alone is not deployment evidence.

## Scope

This document defines the browser-facing **Plasma Web REST API contract**. It is separate from:

- Plasma Protocol v3.3 / `PLASMA33`, the canonical PPU wire protocol;
- the Facility -> PPU -> Site domain contract;
- Engineering operator-log rendering and audit grammar;
- future Programming Recipe / Package semantics.

REST and wire contracts are versioned independently even when one architectural change intentionally updates both.

## Current contract version

The canonical Web REST contract is:

```text
rest_contract_version = "3"
```

`GET /api/node` publishes `rest_contract_version` independently from the fleet `contract_version`.

`GET /api/node` is an identity read. Its `ppu.active_resources` is `{"state": "NOT_OBSERVED"}` (`UNSUPPORTED` when no resolver is wired), and the PPU entries of the Manager's `GET /api/fleet` carry the same value. It never means verified. Its `sites` are the current `GET /api/status` Site rows with `execution_capabilities: null`, because those derive from the verified Resources; it has no `terminal_evidence`. Clients that need the verified resource state must read `GET /api/status`, which fully verifies the Active Set.

`GET /api/node` and `GET /api/status` also carry `ppu.storage_state` (#1870), the free space of the disk with the Job evidence: `OK`, `LOW` (less than 5 GiB), `FULL` (less than 1 GiB; the PPU refuses new Jobs as `PPU_BUSY`) or `UNKNOWN` (it cannot be read, or the last look is overdue; never shown as `OK`). It is optional: an older PPU does not send it, nor does a PPU without a Site Worker, such as the Mock PPU, where the limit does not apply. The PPU looks once per `receipt_maintenance_interval_s` (60 s by default). It is for display only: no client admits or refuses a Job by it, and each Job admission measures the disk itself.

## Remote-write security contract

PPU Gateway writes are bound to the PPU's **current enrolled controller** (LOM-P2A-2 G13, [enrollment spec](../development/opf-local-owner-mode-p2a0-enrollment-spec.md) §6.1): every `POST` is classified into an operation class (unclassified routes fail closed with `403 CONTROLLER_OPERATION_UNCLASSIFIED`), carries the `PLASMA-PPU-HMAC-V1` request proof over a nonce from `GET /api/auth/challenge`, and is verified by the root Bootstrap controller admission socket; responses carry `X-Plasma-PPU-Response-Auth`. The proof is produced by the Manager from its enrolled credential — browsers never hold a PPU credential. Refusals: `401 CONTROLLER_UNAUTHENTICATED` (with the non-secret `controller_generation`), `403 CONTROLLER_RECOVERY_ONLY`, `503 CONTROLLER_NOT_ENROLLED`.

The former opt-in Bearer-principal Gateway (`SecurePlasmaWebHandler`, `Authorization: Bearer`, `Idempotency-Key` replay ledger, `E4103`/`E4104`, `GET /api/security/me`) is retired; no deployment used it. Host labs without a PPU Bootstrap run the Gateway with `--host-lab-unauthenticated-writes`.

## Gateway communication settings

PMode and EMode share one persistent Gateway policy resource:

```text
GET  /api/settings/gateway
POST /api/settings/gateway
```

The writable POST body contains exactly:

```json
{
  "ppu_request_timeout_ms": 10000,
  "ppu_retry_count": 3
}
```

`revision` is server-owned. `ppu_response_budget_ms` is also server-owned, read-only, and derived from the configured attempt count plus Gateway communication backoff. Clients must not persist or POST the derived response budget.

Canonical GET semantics include:

```json
{
  "revision": 1,
  "ppu_request_timeout_ms": 10000,
  "ppu_retry_count": 3,
  "ppu_response_budget_ms": 47000
}
```

With the default policy, four 10-second attempts plus 1 s, 2 s, and 4 s backoff produce a 47-second Gateway response budget. The Browser may derive an outer HTTP transport watchdog from that response budget plus a transport margin; the Browser does not own a second PPU timeout/retry policy.

Each server-side Batch freezes the current persistent Gateway policy revision at START. Direct Engineering PPU status observations use the current Gateway settings for each request. Defaults, validation ranges, retry boundaries and failure containment are defined in [Gateway Communication and Recovery](gateway-communication-recovery.md).

## Engineering PPU status observation

Canonical status routes are:

```text
GET /api/engineering/targets/{facility_id}/{ppu_id}/api/status
```

Each response observes the whole PPU: PPU Resource identity, all Site states and
capabilities, and bounded terminal Job evidence. Site and Job query filters are
retired. An older terminal Job can be recovered by its exact receipt route.
The Gateway owns the PPU request deadline, transient retry/backoff, stable
communication error normalization, and response budget for this route.

When transient PPU communication retries are exhausted, the Gateway returns:

```text
HTTP 503 Service Unavailable
E2001 CONNECTION_FAILED
or
E2002 CONNECTION_TIMEOUT
```

An HTTP 503 carrying one of these stable codes is proof that the Browser received a Gateway HTTP response. It is not evidence that the Gateway itself was unreachable. A Browser transport failure with no HTTP response is a different failure boundary and must not be collapsed into the same semantic state.

PPU-level status diagnostics distinguish provider completion from Gateway response writing. `engineering_ppu_status_ok` means the provider payload was obtained; `engineering_ppu_status_response_sent` means the Gateway handler response-write call returned. Neither event by itself proves end-to-end Browser receipt. See [Gateway Communication and Recovery](gateway-communication-recovery.md) for the diagnostic boundary and interpretation rules.

## PPU Job command and recovery

> **Status: retained, not the product path.** The bare PPU `POST /api/jobs`
> route below is still implemented in
> `software/python/plasma_web/gateway_base.py` (1–32 Sites, HTTP 202). It is
> **not** the PMode/EMode product path: product programming starts at the
> Manager `POST /api/programming/batches`. Direct Jobs exist only for
> direct / Mock / CD / compatibility callers.

`POST /api/jobs` accepts one PPU command with `jobs` (1–32 distinct Sites).
Each Site entry carries its own `job_id`, operation, target, Profile and Job
Binding. The Image fields, when needed, are shared at the command level. The
response contains an `admissions` entry for every Site; HTTP 202 does not mean
every Site was accepted. A rejected Site is explicit in its own entry.
An admission with `accepted: false` proves no new Worker enqueue only when it
also carries `not_enqueued: true`, the exact Site and Job IDs, and a matching
`error` identity. A duplicate persisted Job ID reports `not_enqueued: false`:
the previous Job may have executed and requires exact-ID reconciliation.
Gateway validation errors before Runtime dispatch carry
`submission_state: "not_dispatched"`. An HTTP error without that explicit
marker may occur after partial Runtime admission and must be treated as an
unknown submission outcome. A lost or malformed response is likewise unknown;
neither condition permits a blind resend.

`GET /api/status` observes all Sites and carries bounded recent terminal Job
evidence. `GET /api/jobs/{job_id}/receipt` reads an exact persisted terminal
Job when its evidence has aged out of the status response. Once submission
may have reached the PPU, a lost reply requires read-only reconciliation by
the preassigned `job_id`; it never permits a blind resend. The former
single-Site POST body and Site/Job status query filters are retired.

## Server-side Batch routes

```text
POST /api/batches
GET  /api/batches/{batch_id}
POST /api/batches/{batch_id}/cancel
POST /api/batches/{batch_id}/targets/{facility_id}/{ppu_id}/cancel
```

> **Status: retired at the PPU.** The PPU `POST /api/batches` route answers
> `410 Gone` (`software/python/plasma_web/gateway.py`, `_batch_retired`).
> Canonical Batch writes use the Manager `POST /api/programming/batches`
> routes. The routes above are listed here only as the retired PPU surface;
> do not submit new Batches to them.

The browser-facing PMode and EMode action is whole-Batch ABORT. The PPU-target cancel route supports server/runtime containment and diagnostics; it must not be presented as permission to mutate Batch membership after START.

## Programming data model

Plasma separates source inputs from execution data.

```text
Programming Asset                    What data is supplied to the workflow?
    |
    +-- Image Asset
    +-- Key Asset
    +-- Option Asset
    +-- Serial Number Asset
    +-- Calibration Asset
    |
    v
Parser / normalizer
    |
    v
Normalized Image                    What bytes/sections are actually programmed to
                                    or verified against target IC memory?

Programming Recipe                  What should the PPU do?
                                    Separate control-plane concept; not an Asset.
```

A source file format is not the same thing as Asset semantics. For example, an Image Asset may eventually arrive as BIN, Intel HEX, S-Record or ELF. A Serial Number may arrive from a file today and from MES or an API later.

Current Asset types:

```text
image
key
option
serial_number
calibration
```

Declared Asset formats:

```text
binary
intel_hex
srec
elf
csv
text
json
pem
```

Only `asset_type=image` + `asset_format=binary` has an implemented normalizer today. Unsupported type/format combinations fail closed rather than pretending to be programmable Images.

## Engineering Programming Asset routes (retired) — and the retained bare PPU Job route

### (a) Retired

The Engineering session (`POST /api/engineering/session`), Programming Asset cache (`.../api/programming-assets/check`, `.../api/programming-assets`) and the Engineering-prefixed Job write routes are retired. They existed only to feed the standalone Engineering Job path, which U7 made unreachable: every Programming Job needs an ACTIVE Resource Reservation, held only by the Manager-owned Batch. The Gateway answers `404` for these paths, G13 controller admission leaves them unclassified, and neither the Manager relay nor the managed ingress forwards them. The PPU `/api/batches` route is likewise retired and answers `410 Gone` (see "Server-side Batch routes"). Programming starts at the Manager `POST /api/programming/batches`.

### (b) Retained, not the product path

The bare PPU route `POST /api/jobs` (with `.../api/jobs/{job_id}/cancel`, receipt and evidence-ack routes) is **retained** — it is still implemented in `software/python/plasma_web/gateway_base.py` (1–32 Sites, HTTP 202) — but it is **not** the PMode/EMode product path. It exists only for direct / Mock / CD / compatibility callers. Do not read the retired list in (a) as retiring the bare `POST /api/jobs` route; see "PPU Job command and recovery".

## Job submission

> **Status: direct REST Job submission (retained, not the product path).**
> The `startJob()` client described below is a direct client, not a Batch.
> PMode/EMode product programming uses Manager Batches
> (`POST /api/programming/batches`).

Inline Program/Verify submits one materialized Asset directly:

```json
{
  "site_id": 1,
  "operation": "program",
  "asset_name": "target.bin",
  "asset_type": "image",
  "asset_format": "binary",
  "asset_sha256": "...",
  "asset_base64": "..."
}
```

The Gateway validates the Asset and normalizes it before creating the wire-level `JobRequest.image`.

**Programming** uses one Job with `operations: ["erase", "program", "verify"]` (or another legal ordered subset), an exact `job_binding`, and an `image_asset` plus `asset_base64` when programming or verifying. Read is an independent `operation: "read"` Job on its bound range. `flash_cycle` is retired and rejected; cycle-only Bundle references are no longer admitted. C-3 consumes the same admitted Binding. See [OPF Programming Operations](opf-programming-operations-v1.md).

**Target (exact ICPN).** A Job may carry `"target": "<ICPN>"`; otherwise the operator's explicit Site `target` is used. A real-hardware Job with neither is rejected `E1001 INVALID_ARGUMENT`; there is no product default ICPN (the Mock workflow simulator needs none).

A direct REST Job may declare an execution-owner token:

```json
{
  "site_id": 1,
  "operation": "erase",
  "execution_owner_id": "client-scoped-token"
}
```

The current Web `startJob()` client automatically supplies one random page-instance token and reuses it for direct Jobs issued from that loaded Browser page. This lets an existing direct multi-Site workflow express one logical execution owner while another Browser page or PC receives a different owner. A page reload creates a new token; it does not inherit ownership from Jobs that may still be active.

The Gateway maps an explicit token to `execution_owner_kind=rest_client`. This name is an execution-source label only. The token is a concurrency label and is **not** an authenticated security identity or authorization credential.

If a raw REST Job omits `execution_owner_id`, the fixed Gateway process label (`plasma-web`) is not trusted as client identity. The PPU fails closed by treating each such Job as a separate `rest_job` owner. Server-side PMode/EMode Batch execution uses immutable `batch_id` as its shared owner and does not depend on the Browser page token.

## PPU execution ownership conflict

The physical PPU is the backend admission authority. While one execution owner has submitting, queued, running or cancelling Jobs, a different owner cannot enter the same PPU.

Canonical conflict response:

```text
HTTP 409 Conflict
E4010 PPU_BUSY
```

The error payload includes `error_type=PPU_BUSY`, `recoverable=true`, and structured context containing the PPU identity plus active/requested owner identity. This is a control-plane admission conflict, not a manufacturing FAIL and not a Gateway reachability failure.

PPU STATUS exposes read-only operational ownership state under:

```text
ppu.execution.busy
ppu.execution.owner_kind
ppu.execution.owner_id
ppu.execution.active_job_count
```

See [PPU Execution Ownership](ppu-execution-ownership.md) for lease resolution and lifecycle semantics.

## Session and catalog fields

Canonical REST v3 fields include:

```text
GET /api/engineering/targets
  programming_asset_scope
  supported_asset_types
  supported_asset_formats
  implemented_normalizers
```

These catalog fields describe the Asset model only; the session Programming Asset cache they once scoped is retired with the Engineering Job path.

## Concurrency authority

PPU execution ownership and Programming Image compatibility are separate constraints.

The primary control-plane invariant is:

```text
one PPU -> at most one active execution owner
```

Within one permitted execution owner, Program/Verify also enforces the existing shared-resource rule based on the **Normalized Image SHA**:

```text
Asset -> normalize -> Image SHA -> PPU-wide active Image lease
```

The execution-owner lease prevents unrelated Batch/client work from overlapping. The normalized-Image lease prevents multiple permitted Sites from concurrently programming different target Images while allowing Sites within one owner to share the same normalized Image.

## Serial Number

`serial_number` is a first-class Programming Asset type for per-device identity. It is distinct from security keys.

A Serial Number may eventually originate from MES, a database, API, generated allocation or operator input. It is normally per-device/per-Site and must not inherit PPU-wide Image-cache sharing semantics merely because both are Programming Assets.

Current Program/Verify does not consume Serial Number Assets directly; attempting to normalize a Serial Number as an Image is rejected.

## No legacy compatibility surface

Plasma is still in development and there is no external REST compatibility requirement. REST v3 therefore has one canonical vocabulary and does not preserve retired REST aliases.

New code must use Programming Asset fields/routes. The Gateway does not provide a second firmware-oriented REST contract or a Programming-Image REST alias layer.

## Contract boundaries

REST v3 does not change these domain invariants:

- Facility / PPU / Site identity;
- one-based `site_id`;
- Program = write-only semantics;
- selected Sites execute independently except for real shared-resource constraints;
- per-Site cancellation does not cancel unrelated Sites;
- Provider selection and hardware validation remain separate concerns.

Plasma Protocol v3.3 carries the **Normalized Image** execution representation using `image_size` and `image_sha256`; REST v3 carries the broader **Programming Asset** source/input representation.

### Terminal evidence confirmation

`POST /api/jobs/{job_id}/evidence-ack` carries exactly `ppu_id`, `site_id`,
`job_id`. Gateway relays it to Runtime, which validates its own PPU identity and
persisted terminal receipt Site/Job/Binding before atomically writing an
idempotent confirmation marker. This stops Status broadcast only; receipt files
and exact-ID recovery remain. Wrong identity and incomplete/mismatched receipts
are rejected. Manager sends confirmation only after trusted verification and
durable result storage, for a PASS, FAIL or BLOCKED Job whose binding and plan
the PPU confirmed; UNKNOWN is never confirmed (see "What the ACK means").
Lost ACK leaves a durable pending intent, retried only by the periodic Fleet
observation of that PPU (time-bounded per round) including after restart; a
Status read for planning or admission never waits for it. Pending ACK runs are protected from pruning;
admission bounds their backlog using the existing run retention limit until
reconciliation. Only unresolved intents count as backlog: the first ACK is
claimed atomically with the durable terminal update, is never sent twice
concurrently, and is not backlog while in flight. PPU ACK never makes a
Manager Run prunable by itself: a Batch-owned Run (`execution_owner_id`) stays
lane-held in the run journal until its Batch has settled the Cycle (ledger and
Controller archive durable), recorded a blocked dispatch, or finished; a
Manager restart closes interrupted Batches from held Runs and then releases
them. ACK-pending and OUTCOME_UNKNOWN Runs stay protected independently.
Status selects bounded pending evidence from RAM and disk,
including evicted/restarted Jobs. Overflow is explicit and stays pending.

### Controller production history storage boundary

Since UEL-01 (`unified-event-log-v2.md`), Controller Batch Cycle
History, Production History, transaction evidence and the Run/Batch working
set are one append-only, Controller-local event log:
`production-log/YYYYMMDD_HHMMSS.log` (UTC; 64 MiB default per file,
configurable; new file at Manager start, UTC day change, size limit or user
request). Pre-PERF-04-01 journals, v1 `.jsonl` log files and the
`programming-history/` archive are not read; their presence refuses Manager start-up. These files are
independent of Batch working-set pruning and PPU Receipt retention. The Log
Window can load historical dates from `GET /api/programming/history?date=YYYY-MM-DD&offset=0&limit=200`;
existing per-Batch `/cycles` queries fall back to history after the Batch
leaves the working set. Restart, PPU replacement and PPU receipt cleanup never
remove production records. `production-history/` (#1957) keeps the text of every
event, the JSON that Production History needs and the whole evidence of every
result that is not PASS. It has no total size cap and
PLASMA never deletes a file of it: the Console lists and downloads these files
through `/api/programming/production-log/files` (state ACTIVE / HISTORY; every
chunk has a `file_id`, and chunks with different ones must not be joined), and
the user manages old ones on the Control Station file system. There is no delete
route. Files of `production-log/` that no open work needs are deleted at
rotation. `/history` and `/cycles`
answer from it, and `/cycles` reports `missing_records` and `missing_files`. A
finished Batch whose log files are gone answers 404
`programming_batch_detail_unavailable`. Clear Console only hides what the view shows. Below `min_free_bytes` (256 MiB default),
new Starts and Batches are refused with 507
`production_log_storage_unavailable`, and in-flight evidence is still written.
Page limits bound responses; log files legitimately accumulate production
history and are not a PPU storage leak.

### PPU Receipt lifecycle

The PPU keeps a Receipt only until the Manager holds the evidence durably; the
Controller production history is the permanent record.

**What the ACK means (#1987).** The Controller has taken over the evidence of
this Job, durably. Nothing else: it does not prove SAFE_OFF, does not release a
Site, a seal, a Reservation or an isolation, and does not say that the Job
succeeded. A FAIL stays FAIL and an UNKNOWN stays UNKNOWN. Whether a Site is
safe is answered by the Site Worker's own marker and the Reservation rules,
which never read a Receipt or an ACK.

Server configuration:
`receipt_abnormal_ttl_days=30`, `receipt_max_count=10000`,
`receipt_max_storage_bytes=1073741824`, `receipt_maintenance_interval_s=60`, all
positive (count/bytes are integers). `server_log_max_days=30` and
`server_log_max_bytes=1342177280` limit `server.log`, oldest file first, only while the whole PPU is idle, and
by age only up to the Controller time of the last acknowledged Job; the file
in use is never removed. `receipt_pass_ttl_days` is still accepted
and has no effect.

| Receipt | On the PPU |
|---|---|
| Active, unacknowledged, UNKNOWN | Kept, never deleted by age, clock or capacity |
| Acknowledged PASS | Ends at the ACK (deleted) |
| Acknowledged FAIL or BLOCKED, SAFE_OFF proven or not | Ends at the ACK; its files stay as diagnostics |

Before the ACK the Manager retrieves the complete exact-ID Receipt, checks
Binding identity, and fsyncs the original Binding, Stage Events, Attempt
History, Provider Result Details and Error Context in its daily structured
archive. If that evidence cannot be fetched, is incomplete, does not match or is
not durable, no ACK is sent. The ACK carries PPU/Site/Job identity,
`verified_outcome` (PASS, FAIL or BLOCKED), `safe_off_verified` (what the
Manager found proven for this Job) and `debug_evidence_sha256`. The PPU checks
the identity against its own terminal result, and that a PASS belongs to a
successful Job and states `safe_off_verified:true`. For FAIL and BLOCKED it
accepts `false`. It does not verify that statement or the digest, and uses
neither for a safety decision. An UNKNOWN is never acknowledged. One atomic, fsynced rename then ends
the Receipt, so a crash leaves it either still offered or ended.

**Diagnostics** are `.diag-<job_id>` directories (Job state, result and
`events.jsonl`). They are kept for `receipt_abnormal_ttl_days` and given up
first, oldest first, when capacity is needed. They are not Receipts: they take
no part in replay protection, recovery or Status, and a damaged one is logged
once as `ppu_job_diagnostics_unreadable` and never isolates the PPU or refuses a
Job. The exact-ID Receipt route still serves them. A later Job with the same ID
replaces them. `PLASMA_M0_TIMING=1` on the Runtime keeps a PASS the same way.

If unacknowledged Receipts alone fill the capacity, new Jobs are rejected before
enqueue with `receipt_backpressure:true`; the Manager reports BLOCKED.

Every other `PPU_BUSY` refusal with `not_enqueued: true` is BLOCKED too, not FAIL:
no IC was touched (#1918). The reason is `PPU_STORAGE_NOT_ANSWERING` with
`receipt_storage_timeout:true` in the context, else `PPU_BUSY_NOT_STARTED`. A
refusal that does not prove this stays OUTCOME_UNKNOWN.

**ACK reply.** `evidence_ack` is `ACKNOWLEDGED` (this ACK ended the Receipt) or
`EXPIRED`: the PPU holds no Receipt for this ID, because an earlier ACK ended it
or it was never here. EXPIRED proves neither. The Manager ends its lost-ACK retry
on either and records the value. A Receipt request for an ID the PPU does not
hold answers 410 `receipt_expired`.

**A PPU that is removed (#1871).** `DELETE /api/registry/{alias}` answers 409
`ppu_open_items` with `open_items` (`pending_acks`, `unknown_runs`; null when
they cannot be read) while results of this PPU are open. With
`?open_items=confirmed` it is removed anyway; the pending ACKs then wait, and are
delivered when the PPU is added again under the same alias. If it never comes
back, a person closes them: `GET /api/programming/removed-ppu-acks` lists them,
`POST` with `ppu_alias`, `reason` and `close: "PPU_REMOVED_FOR_GOOD"` records
`evidence_ack: CLOSED_WITHOUT_ACK`. That is never an ACK: nothing is sent to a PPU
(its Receipts stay open there), the results and the history stay, and an UNKNOWN
still needs its own acknowledgement. It is refused (409) while the alias is
registered. Nothing closes by itself.

**Versions.** Update the PPU before the Controller, and roll back in the
opposite order. A PPU before #1987 refuses `safe_off_verified:false` and
`BLOCKED` with 400: it keeps the Receipt, the Manager keeps the ACK pending and
delivers it after the PPU was updated. Until then such ACKs count as backlog.

### Replay protection

A Job runs only under the token of the ACTIVE Batch Reservation. The token is
random, exists only in Runtime memory, and ends with release, TTL, Runtime
restart or recovery, so no earlier request can run again.

| Case | Refused by |
|---|---|
| Same Reservation, Receipt already ended | The Reservation's own list of Job IDs: `DUPLICATE_JOB` |
| Any other or no Reservation | The token: `PPU_BUSY` |
| New token, ID with an open Receipt | The Receipt: `DUPLICATE_JOB` |
| New token, ID acknowledged earlier | Not refused: a new Reservation is a new authorization, and its Controller answers for unique Job IDs |

The PPU keeps no history of Job IDs, no Sequence and no time window. A Job ID
must be the canonical `job-YYYYMMDD-HHMMSS-xxxxxxxx` (lower-case hex) that
`new_job_id()` produces; otherwise `INVALID_ARGUMENT`, `not_enqueued:true`,
`context.job_id_admission` = `NON_CANONICAL`. The timestamp is not evaluated.
The Manager mints an ID immediately before one submit and never resends it.
A trusted root Package Action keeps its 32-hex transaction ID, protected by its
permanent C-2 launch journal; its Receipts and tombstones from earlier releases
are never removed by the upgrade.

**Upgrade.** Earlier releases kept acknowledged Receipts and tombstones. The
startup and periodic scans end up to 512 of them each, and an admission that
needs capacity ends as many more as it needs. An ACK file alone is not enough:
it must be complete and match the PPU, Site, Job ID and terminal result, else
the Receipt stays open and unchanged. `replay-floor.json` is neither read nor
deleted, and neither is a `ppu-resource-reservation.json` in the output root.

**Rollback.** An earlier release starts normally on this store, keeps open
evidence and refuses old requests by the same token rule.

**Unreadable Receipt storage (ISO-01 R2).** A Receipt whose directory entries
cannot be read is neither absent nor acknowledged: it is kept unchanged, counts
against the receipt cap (its size is unknown and counts as 0), and its Job ID
stays refused. The Runtime starts, or keeps running, but the PPU becomes
`RECOVERY_REQUIRED` / `RECEIPT_STORAGE_UNREADABLE`, because no
new Job record can be trusted to be kept: no new Job, Package Action or
quiesce; Status, other Receipts and ACKs still work. The Reservation snapshot
lists the first 64 names in `unreadable_receipts` and the total in
`unreadable_receipt_count`. `recover_resource_reservation` accepts the damage
known at that moment until the next restart; newly found damage isolates again
under a new `recovery_id`. A PPU that is already `RECOVERY_REQUIRED` keeps its
reason. It is found by the existing startup, periodic and admission scans. An
unreadable output root still fails closed: the Runtime does not start.

**Runtime restart and reboot (#1956).** A Reservation and its isolation live in
the memory of the Runtime. `ppu-resource-reservation.json` lies beside the Runtime
control socket (`/run/plasma-server`), exists only while a Reservation is
`ACTIVE`, and lets the Root FPGA loader refuse a manual load. A new Runtime
removes a leftover file and starts without a Reservation: old tokens are refused
and unreadable Receipts isolate again. It does not claim that a Site is safe. The
Site Worker keeps the marker of an unproven Site in `/run/plasma-z2-swd05/seals`
and refuses that Site until SAFE_OFF is verified. A reboot empties `/run`; then
Root admits no Site before an Image was loaded in this boot, and no load before
this boot loaded Golden. A Reservation whose file cannot be written is refused
with `PPU_BUSY`. Storage errors are logged with their errno name.

Clock correction itself remains the best-effort pre-start sync, with the
Controller as the time base
([pre-start time sync](pre-start-time-sync-v1.md)); no time service is added.
