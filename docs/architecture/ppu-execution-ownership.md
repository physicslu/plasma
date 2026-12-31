# PPU Execution Ownership

## Purpose

A physical PPU is one execution resource even when it exposes multiple independent Programming Sites. Plasma therefore enforces this backend invariant:

```text
one PPU -> at most one active execution owner
```

The invariant is enforced at the Plasma Server / `SiteManager` boundary rather than only in React or the Web Gateway. A UI guard is useful for operator experience, but it is not an execution safety boundary because a future Plasma Manager, another browser, CLI, or direct Plasma Protocol client may reach the same PPU through another path.

## Owner model

One logical owner may run multiple Site Jobs concurrently on the same PPU. A different owner is rejected while any Job belonging to the active owner remains non-terminal.

Owner resolution is deterministic:

1. Explicit `execution_owner_kind` + `execution_owner_id` metadata, when both are supplied.
2. A server-side Batch uses its immutable `batch_id` as owner identity.
3. Web `startJob()` supplies one page-instance execution-owner ID so concurrent direct Site Jobs from one Browser page can share the PPU while a different page/PC receives a different owner identity.
4. Unscoped raw Web REST Jobs whose process-global client label is `plasma-web` or `plasma-web-engineering` fail closed to one `rest_job` owner per Job ID. A fixed Gateway client label is not treated as proof that two requests came from the same operator/client.
5. Other direct Plasma Protocol Jobs fall back to their explicitly supplied logical `client_id`.

The explicit owner fields must be supplied as a pair. Partial owner metadata is invalid.

Examples:

```text
Batch A / SITE-01  ----+
Batch A / SITE-02  ----+--> allowed: same PPU owner

Batch B / SITE-03  --------> rejected while Batch A owns the PPU

Browser Page A / SITE-01 ----+
Browser Page A / SITE-02 ----+--> allowed: same page-instance owner

Browser Page B / SITE-03 --------> rejected while Page A owns the PPU

Protocol Client X / SITE-01 ----+
Protocol Client X / SITE-02 ----+--> allowed for one explicit logical client owner

Protocol Client Y / SITE-03 --------> rejected while Client X owns the PPU

Unscoped raw REST Job A ------------> owns PPU as rest_job:A
Unscoped raw REST Job B ------------> rejected until A is terminal
```

The Browser page-instance owner is intentionally an execution/concurrency label, not a security principal. It exists so the current direct multi-Site Web workflow can express one logical owner without trusting the process-global Gateway `client_id`. A page reload creates a new owner; if previous Jobs are still active, the new page must wait for their authoritative terminal state rather than silently taking ownership.

Until Remote Write Authentication / Authorization supplies a trustworthy principal identity, the backend must not treat a client-supplied owner token as authorization. Raw REST requests that omit an explicit owner continue to fail closed per Job. Server-side PMode/EMode Batch execution uses immutable `batch_id` and does not depend on the Browser token.

## Admission and lease lifecycle

Admission is deliberately ordered to protect duplicate Job IDs:

1. validate the request and Site;
2. create the new `JobRuntime` in `JobRegistry`, which fails immediately on a duplicate `job_id`;
3. acquire or join the PPU execution lease;
4. persist initial Job state and dispatch to the Site worker.

Registry creation is not PPU execution. Lease acquisition still happens before any worker dispatch. This ordering means a duplicate `job_id` cannot mutate or release the existing Job's lease during rollback.

The first admitted Job for an idle PPU acquires the lease. Additional Jobs from the same owner are added to the lease. If lease admission or worker preparation fails after creation of the new registry record, only that newly created record is discarded and its lease membership is rolled back.

Every accepted Job registers a terminal callback. When a Job becomes terminal it is removed from the lease. The lease is released when the last owned Job becomes terminal. Cancellation follows the same rule: requesting cancellation does not release ownership; terminal Job state does.

This prevents another owner from entering while the original owner's work is submitting, queued, running or cancelling.

Browser or network loss does not release the lease. Ownership is tied to authoritative PPU Job lifecycle rather than a browser connection, so a disconnected client cannot cause valid PPU work to be silently re-owned.

## Conflict contract

A conflicting submission is rejected before worker dispatch with the stable Plasma error:

```text
E4010 PPU_BUSY
```

The error is recoverable and includes the active/requested owner identity in structured context for diagnostics. A PPU-level STATUS snapshot exposes operational ownership state:

```text
execution.busy
execution.owner_kind
execution.owner_id
execution.active_job_count
```

The ownership state is execution/control-plane state. It is not a manufacturing PASS/FAIL result.

The canonical REST surface preserves `PPU_BUSY` as an explicit admission conflict:

```text
HTTP 409 Conflict
E4010 PPU_BUSY
```

The PPU protocol error remains authoritative; HTTP 409 is its Web REST representation.

## Batch behavior

All Jobs created by one server-side Batch already carry `batch_id` metadata. This makes PMode and EMode server-side Batch Jobs share one PPU owner even when they run concurrently across multiple Sites.

Two different Batch IDs cannot have active Jobs on the same PPU at the same time, even though both use the common `plasma-batch-runtime` client identity.

The legacy/direct Browser multi-Site workflow does not create server-side Batch records. Its calls therefore carry the page-instance owner ID generated by `plasma-api.ts`, allowing its parallel Site Jobs to share one execution owner without weakening raw REST fail-closed behavior.

## Manager admission layering

The Plasma Manager's canonical Batch asks three separate questions before it operates a Site, and never answers one with another's evidence:

| Question | Authority | Refusal |
| --- | --- | --- |
| PPU Execution Ownership: is the PPU free or held by **this** Batch? | the PPU lease above, read live (`/api/status` `execution`) and finally enforced atomically at Job admission | `PPU_BUSY` (another owner) |
| Site Programming Admission: is **this** Site released? | the PPU Site row (idle, no Job, nothing queued) plus the Manager's own runs of that Site | `SITE_NOT_READY_OR_BUSY`, `RUN_IN_PROGRESS`, `SITE_BUSY` |
| Platform state: may this PPU be programmed at all? | Bootstrap state (Runtime active, no recovery required), a current trusted fleet observation, Runtime quiesce | `PPU_RECOVERY_REQUIRED`, `PPU_PLATFORM_STATE_INVALID`, `BOOTSTRAP_AUTHENTICATION_UNAVAILABLE` (the authenticated status was not read), `BOOTSTRAP_AUTHENTICATION_REJECTED`, `BOOTSTRAP_PAIRING_REQUIRED`, `PPU_OBSERVATION_UNTRUSTED`, `PPU_RUNTIME_QUIESCED` |

A busy **peer** Site of the same Batch is not a reason to hold a released Site: the Manager's fleet snapshot (polled every few seconds) is not used to judge Site activity for programming. Platform maintenance (Bootstrap deployment, Runtime activation, Asset Set changes, FPGA reload) is a different gate: it still requires the whole PPU idle (`ppu_busy` / `ppu_idle_state_unproven` in the Manager; quiesce refused while any lease is held on the PPU; Reload Fence and Root Guard unchanged).

## Loaded FPGA image under a Batch Reservation (U8 / U11, 2026-11-27)

A Batch Resource Reservation (#1521) also pins the **loaded FPGA image** of the PPU:

* **Pin.** The Reservation's first Job records the identity the root Site Worker reports from the Root journal: `image_id`, `session_id`, `boot_id` and `firmware_sha256`. The Runtime account cannot read that journal itself. `GET /api/status` shows the pin as `resource_reservation.fpga_image_id`.
* **Check.** Every later Job of the Reservation must report the same identity. The executor checks it after the Worker `status` read and before any Site session (`RESERVED_FPGA_IDENTITY_REFUSED`). A different identity isolates the PPU as `RECOVERY_REQUIRED` with reason `RESERVED_FPGA_IDENTITY_CHANGED`, the same treatment as a changed Resource identity. The isolation, the refused Job's error and the recovery line in `server.log` name both Images: `pinned_fpga_image_id` and, if the Worker reported one, `observed_fpga_image_id`. They are equal when only another part of the identity changed. A Job outside a Reservation is not affected.
* **Root Entry.** `download`, `test` and `restore` refuse while the Runtime's Reservation file (`/run/plasma-server/ppu-resource-reservation.json`) is `ACTIVE`, with the code `RUNTIME_RESOURCE_RESERVATION_ACTIVE`.
  * The file is opened without following links. Only a small regular file is read. An unreadable or malformed file fails closed (`RUNTIME_RESERVATION_UNREADABLE`).
  * The file is used only to refuse; it never authorizes anything.
  * `RECOVERY_REQUIRED` and released Reservations do not block operator recovery.
  * The Runtime writes the file before it hands out the token and deletes it before the PPU counts as free. Both run without `_execution_lock`; meanwhile the Reservation reads `ACQUIRING` or `RELEASING` and nothing is admitted.
  * An isolation (`RECOVERY_REQUIRED`) is in memory only and removes the file. After a Runtime restart the Site Worker's markers, or for unreadable Receipts the startup scan, refuse the same work again.
  * If the delete fails, the release is not confirmed: the Reservation reads `EXPIRED`, the PPU stays BUSY and the delete is tried again.
* **B3.** The B3 FPGA load was already excluded: it needs the Runtime's asset quiesce lease, which a held Reservation refuses.
* **Residual window.** A Root load between a Job's Worker `status` read and its own `open_job_session` is still caught by the Worker's per-session identity comparison and the Reload Fence. That comparison is not against the Reservation pin.

## Mandatory Resource Reservation (U7, 2026-11-28)

Every Programming Job (Erase, Program, Verify, Read Memory and the `programming` operations list), Mock or physical alike, is admitted only under the PPU's **ACTIVE Resource Reservation** (#1521). `SiteManager._reserve_execution_job()` checks, under `_execution_lock` and before any Job Binding, route admission or worker dispatch:

* a Reservation exists and is `ACTIVE` (not `EXPIRED`, released or `RECOVERY_REQUIRED`);
* the Job carries the Reservation token; and
* the Job's execution owner is `rest_client:<Reservation owner_id>`.

Otherwise it is refused with `E4010 PPU_BUSY` (`PPU Resource Reservation required` / `expired` / `belongs to another execution`). A refused Job leaves no registry entry, queue entry, lease or Reservation membership. Only the Manager Batch Coordinator acquires a Reservation, so it is the only Programming ingress; the Manager itself refuses to submit a Job without its Batch Reservation (`RESOURCE_RESERVATION_MISSING`, BLOCKED).

**Admission runs off the event loop.** The lease, registry entry and Reservation membership are taken first; the Bundle, Binding and route checks and the `QUEUED` write then run in a thread, so STATUS is answered meanwhile. The submitter still gets one answer, after all of them: accepted, or the reason of the refusal with nothing left behind. The same holds for the `RUNNING` state: nothing runs before it is durable. A failed stage has no state write of its own: a restart ends the Job as `ABORTED` either way, and the outcome carries the stage.

The single exception is the root-only Stage C Package Action: its authority is the `TrustedProviderAction` object created behind the root `SO_PEERCRED` runtime control socket and the owner `asset.execute` authorization, never request metadata. It still cannot enter another owner's Reservation, and while it runs no Reservation can be acquired. No diagnostic, Mock or client label in request metadata bypasses admission.

**One Job at a time per Site (ISO-01).** Under the same lock the PPU also refuses a Job with `E4003 SITE_BUSY` while the Site's previous Job of this Reservation:

* has not ended (`context.blocking_reason = JOB_ACTIVE`, recoverable); or
* ended without its own SAFE_OFF proof (`SAFE_OFF_NOT_PROVEN`, not recoverable). Only this Site is refused; releasing the Reservation then isolates the PPU as before.

The Job is refused, never queued: the Manager submits only to a Site that reports idle. Mock and physical Sites follow the same rule. `max_queue_depth_per_site` is still accepted in `ppu.yaml` but no longer admits a second Job. A Job that failed before any hardware access is proven safe without SAFE_OFF evidence, but only when it was observed: its interface sent the Site Worker nothing except the read-only `status` in any attempt, and the last attempt ended by itself (not by timeout or cancel). The Site Worker's own seal stays the final guard of a physical Site and is the only one for Package Actions.

Removed direct ingress: the Manager PPU relay no longer forwards `POST /api/jobs`, `/api/jobs/{id}/cancel`, or the Engineering target `jobs`, `jobs/{id}/cancel` and `programming-assets` writes; `scripts/plasma_program.py flash|run` is retired. The Owner model above (page-instance and raw REST owners) describes owner identity only; none of those owners can program without a Reservation.

## Scope and limitations

This change establishes the active-work non-overlap invariant at the PPU execution boundary. It does not persist leases across a Plasma Server process restart; restart reconciliation belongs to the separate Persistent Batch State / Gateway Restart Recovery work.

Authentication and authorization are also separate. Execution ownership prevents accidental/concurrent control-plane overlap; it is not an identity security mechanism. Remote write authentication is required before treating owner identity as a security principal.

The current lease is tied to active Jobs. A Batch may have short orchestration gaps between terminal Jobs and its next Job submission. Cross-PPU all-or-nothing reservation for an entire Batch is not claimed by this contract; the guaranteed invariant is that two different owners never have submitting, queued, running or cancelling Jobs on the same PPU simultaneously.

## Reservation closure is separate from the Job outcome (ISO-01, 2026-12-24)

* **Proof outlives the registry window.** The Runtime keeps the last 128 terminal Jobs in RAM. When a reserved Job ends, its SAFE_OFF proof is recorded for the current Reservation, so a Batch of any admitted `repeat` settles on the same evidence. A Job without proof still isolates the PPU, however long ago it ran.
* **Batch `resource_release`.** Per PPU: `RELEASED`, or `NOT_CONFIRMED` with `reason` and the PPU's own `detail`. It is absent for a PPU that never held a Reservation. The request is sent once and never repeated.
* **Job results are not changed by it.** An all-PASS Batch keeps `outcome: PASS`; its `reason` is then `RESOURCE_RELEASE_NOT_CONFIRMED`, the Web UI shows a warning and `plasmactl program` exits `1`. The PPU's live `resource_reservation` says whether it is `RECOVERY_REQUIRED`.
* **Renewal (#1918).** The Manager renews every 30 s. A request without an answer is not a lost Reservation: it asks again every 5 s while one more request still ends inside the PPU's own `ttl_s`, counted from the start of the last answered one. After that, and at once after a refusal, another identity or an untrusted answer, the PPU gets no further Job (`RESOURCE_RESERVATION_LOST`). No Job is sent again, and the PPU checks the token of every Job itself.
* **Manager restart.** The token is lost with the process, so an interrupted Batch reads `NOT_CONFIRMED` / `MANAGER_RESTARTED`; the PPU settles the Reservation itself after the TTL ends.
* **Receipt look (Persistence P3).** Every submission command looks at all open Receipts once, in a thread. A Receipt that cannot be read isolates the PPU before the command's Jobs are queued. Job admissions and ACKs wait at most 10 s for the Receipt storage. After that they are refused as `PPU_BUSY` with `receipt_storage_timeout`; nothing has run. STATUS never waits for it. A Job is never refused as "full" on an old look.
* **Log lines (Persistence P2).** `server.log` and a Job's `events.jsonl` explain; they never decide. The Job state, result and Reservation files do. A line is held in memory until a thread has appended it, so a killed Runtime can lose the lines of a stalled disk. At most 512 INFO lines are held per log, 1024 with WARNING and ERROR; more are dropped and counted in `log_lines_lost`. A Job waits for its trail before its first attempt, after each attempt, and before its outcome is made durable, so an outcome is written once. A trail that cannot be written ends the Job: a success becomes an error that keeps its SAFE_OFF proof, a failure keeps its own error, and no further attempt starts. An operator recovery is answered after its line is written.
* **Export and removal of FAIL evidence (#1870).** Only an operator removes it, with the local root tool `/opt/plasma/bootstrap/ppu_site_evidence.py` on the PPU: no HTTP, no daemon, nothing by itself. `list` shows every record that retention has not closed. `export` sends chosen records as a tar stream whose last file, `SHA256SUMS`, is the manifest; it changes nothing. `remove` needs the hash of that manifest and the operator's name, and deletes only if the files on the PPU still give exactly this manifest, every record is a complete FAIL whose Job was acknowledged as FAIL, and the whole PPU is idle (the same gate as retention). Before the first deletion it writes a record to `/var/lib/plasma-site-worker/evidence-removals/`, which nothing removes; every run checks that record and syncs it and its folders before it deletes, and a record, of any operator, that is damaged or does not name exactly the Jobs of its manifest with one FAIL ACK each stops the removal. UNKNOWN, PASS, damaged and older records are export only, and so is a failed attempt of a Job that has a PASS ACK. The files are read and hashed before the gate is taken; inside it a file is only compared by its identity (inode, size, times) and deleted. A Batch that starts meanwhile waits for one deletion at most; the removal stops, and the same command goes on later, also after a crash. Limit: a deletion that hangs in the disk for more than 3 s cannot be stopped, and that Reservation is then refused as `PPU_BUSY` before any Job has run. The PPU cannot prove that the copy still exists; the operator confirms it with the hash. For this the Runtime writes one line per verified FAIL ACK to `evidence-acks/fail.acks`, about 150 bytes, without an age or size limit (one million failed Jobs: about 150 MB; there is no clean-up, and nobody may shorten the file by hand); a FAIL that was acknowledged before this release has no such line and stays export only.
* **OpenOCD evidence (#1870).** The Site Worker keeps the raw output of every OpenOCD run with its Job ID and final result (PASS, FAIL or UNKNOWN). For each verified PASS ACK the Runtime writes one line to `/var/lib/plasma/evidence-acks/<UTC day>.log`, kept 30 days. Only such a line lets the Worker move a complete, undamaged PASS record of that Job to `openocd-evidence/closed/<UTC day>`; an absent Receipt proves nothing. The native Programmer has the same records, rules and limits in its own folder, `native-evidence`. Only files in `closed` are ever removed: after 30 days, above 12 GiB for each Programmer (so up to 24 GiB for both; provisional, not yet checked on a real PPU), or when less than 5 GiB of the disk is free, oldest day first. Only a real `closed/<UTC day>` folder is touched: a link, or a size list (`retention.json`) that names anything else, leads to no removal there. FAIL, UNKNOWN, unacknowledged, damaged, unknown and older records are never removed automatically, and the Controller History is not touched. Nothing is moved or removed while a Site works: this, the `server.log` limits and the removal of old ACK files need the whole PPU idle. The Runtime (for its own files) and the Worker (through `hold_asset_activation` on the Runtime control socket, plus all its Site locks) take the existing admission gate, with `"purpose":"retention"`; it is refused while any Job or Batch Reservation exists, and no Job runs while it is held. Work is done in short rounds (at most 512 records closed, 512 files removed and 0.5 s), round after round while the PPU stays idle, and the gate is given back after each. Production comes first: a Batch, time sync, Package Action or deployment that comes during a round is not refused. The Runtime asks the holder to stop once; the holder ends its current step, begins no other step for any Programmer in that round, and the caller goes on; no round begins for the next 5 s, or until the Batch that took the PPU has ended. Only a holder that does not answer within 3 s leads to the normal `PPU_BUSY`. While work waits, the PPU is looked at every second for an idle moment. Age is judged by the PPU clock or by the Controller time in the ID of the last acknowledged Job, whichever is earlier, and not at all without such a Job; so a PPU clock that runs ahead removes nothing early. Below 5 GiB of free space the Runtime logs `ppu_storage_low` and the Worker tells how much no limit may remove. Below 1 GiB (`ppu_storage_full`) new Jobs are refused through the existing Receipt backpressure; running Jobs go on, and FAIL and unacknowledged evidence stays. Retention never decides an outcome or SAFE_OFF, and on any error keeps the files.
* **Storage state (#1870).** `ppu.storage_state` (`OK`, `LOW`, `FULL`, `UNKNOWN`) tells the Console how the free space is; every change gives a new PPU `revision`. It never decides: a Job is refused by the measurement of its own admission.
* **Who settles (#1902).** STATUS only reports `EXPIRED`. The next Reservation request or the periodic maintenance settles it: at the latest after one maintenance interval (`receipt_maintenance_interval_s`, 60 s by default), plus the maintenance round and the settling itself. Until then the PPU stays BUSY.
