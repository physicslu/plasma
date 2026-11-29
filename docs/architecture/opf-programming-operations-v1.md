# OPF Programming Operations v1 — one Job, an ordered `operations` list

Status: implemented Host-only (Gate 1, 2026-11-11). **No hardware qualification yet**: every
statement below about Z2 / Site 2 is a contract, not evidence. See "Qualification" at the end.

## Model

| Job kind (`operation`) | Selector on the wire | What runs | Receipt |
| --- | --- | --- | --- |
| `programming` | `operations: [...]` (never an `operation`) | the ordered list, in ONE Job | per-step evidence |
| `read` | `operation: "read"` + `address` / `length` | one independent read | bytes + SHA256 + binary |

* The basic operations are `erase`, `program`, `verify`. The order is always
  **erase → program → verify**; only the listed ones run.
* Every legal selection is the **same** Job kind: one Job ID, one PPU execution lease, one C-3
  Site session, one OpenOCD run, one Job Binding and one final receipt. `erase + program +
  verify` is `operations: ["erase","program","verify"]`; it is **not** mapped to `flash_cycle`
  and has no special branch.
* A single `erase` / `program` / `verify` is never a Job of its own (the PPU and the Manager
  refuse `operation: "erase"` etc.); send `operations: ["erase"]`.
* `flash_cycle` is retired. API, enum, Profile schema, Job Binding, Provider and C-3
  admission reject it. Current callers submit the explicit ordered list; there is no
  compatibility executor or implicit complete-cycle selector. Historical HIL receipts remain
  immutable evidence of the implementation that actually ran.
* `read` is not part of a list and not part of a Batch.

### Legal lists

`[erase]`, `[program]`, `[verify]`, `[erase, program]`, `[program, verify]`,
`[erase, program, verify]`.

Refused everywhere (UI, Manager plan `422 operations_invalid`, Job Binding, PPU, Worker):

* `[erase, verify]` — Verify compares the IC with the Programming Image; an IC that was only
  erased can never equal it, and a successful erase must not be reported as an Image verify.
  Erase alone already proves the erased range blank.
* an empty list, a repeated or mis-ordered entry, `read` / `flash_cycle` inside a list.

### Step semantics (C-3 OpenOCD reference Provider)

Preamble unchanged: `reset halt` → `poll off` → `flash probe 0`. The ending is the Job's
A user Programming Profile (Phase 3) may narrow the Route's operations and Flash window; each Job
still runs one ordered list over one legal Range of its Job Binding.

Completion Policy ([Programming Profile v2](opf-programming-profile-v2-provider-neutral.md),
Phase 2): `NO_RESET` (default) → `shutdown` only, no `reset run` / `reset halt` / `resume`;
an explicit, Profile-permitted `RESET_HALT` / `RESET_RUN` → OpenOCD `verify_image` of the
expected bytes (when the list ends in a readback), then `reset halt` / `reset run`, then
`shutdown`. OpenOCD stops at the first failing command, so a failed step never reaches the
finalization. `read` is always `NO_RESET`. Host-only / Mock evidence; not deployed, no HIL.

| Step | Action | Never does |
| --- | --- | --- |
| `erase` | `flash erase_address` over the Image's erase window (Image size rounded up to erase units); erase-only: the explicit Job range, then a full readback that must be all `0xFF` | program |
| `program` | `flash write_image` of the bound Image at the Job address, without the `erase` keyword | erase (programming a non-erased NOR cell fails in OpenOCD and is a FAIL) |
| `verify` | `dump_image` of the Image range, byte compare with the bound Image | erase, write |
| `read` (own Job) | `dump_image` of the bound range | erase, write |

## Identity

* A Route Profile declares the **basic** operations it supports (`erase`, `program`, `verify`,
  `read`); it never declares `programming`. Every operation of a Job must
  be declared by one Route (Manager) and by the Active Profile descriptor (PPU).
* The Manager picks one Route whose Profile declares every operation of the Job. The committed
  `z2-site2-stm32f103c8t6-operations` Route declares `erase, program, verify, read`.
  The former cycle-only Route is deleted. A previously active cycle Profile cannot be reused:
  operators must activate the current Resource Set through B1/B2/B3 under separate authorization.
* Job Binding (`plasma.opf.job-image-binding.v1`): a `programming` Binding has
  `operation: "programming"` plus `operations: [...]`; the list is part of the Binding SHA256.
  A `read` Binding has no `operations` field.
* Range: a list with `program` or `verify` requires the Image Asset and acts on exactly its
  range; an erase-only list and `read` take an explicit range and no Image. Erase ranges are
  whole erase units; every range must lie inside the Profile Flash bank. There is no MMIO or
  unbounded read.

## Layers

1. **Manager Batch** (`POST /api/programming/batches`): exactly one of `operations` or
   `operation` (`read` only). Every Job, Read Memory included, is an attempt of a
   Manager-owned Batch; the Batch plans each attempt internally (the alias-scoped
   `programming/plans` + `runs` retired in U2). Unchanged: Registry, pairing, Recovery,
   Resource Reuse / B1–B3 (before the Reservation, U1), one plan → one run,
   OUTCOME_UNKNOWN latch, `auto_retry = DISABLED`.
2. **PPU Gateway** `/api/jobs`: `operations` (+ `job_binding`) → `Operation.PROGRAMMING`.
3. **SiteManager**: re-derives the Resource Set, re-validates the list and verifies the exact
   Binding under the Job lease; `max_retries` must be 0.
4. **Execution router / OpenOCD interface**: `programming` and `read` run only under an
   admitted Binding; a separate erase / program / verify Job is `OPERATION_UNSUPPORTED`.
5. **OPF reference executor**: Active Set, Profile descriptor (every operation declared),
   selected engine and FPGA identity; the ordered list is pinned in the Provider
   route of the C-3 session.
6. **C-3 Site Worker** (`plasma.ppu.site-worker.v3`): operation `programming` with
   the route's `operations`; `bind_image` when the list programs or verifies, `bind_range` for
   erase-only and `read`. One operation guard, one Site lock, SAFE_OFF, FPGA identity checks.
7. **ABI-v5 adapter**: one admitted OpenOCD session; evidence per step from what actually ran.

The OpenOCD session emits read-only Erase / Program / Verify transitions through the
existing Site Worker control connection when the Runtime opts into stage events.
Each event has Job, Site, Session, attempt and sequence identity. The PPU Job retains
the ordered event history across attempts; Manager copies it into the Run and each
Batch Site's latest progress projection. E Mode renders the selected stages from
this history. These events are for display only. The final Receipt, verified
SAFE_OFF and existing PASS/FAIL checks remain authoritative. Manager polls PPU Job
status once per second. E Mode UI retains its one-second Batch cadence; P Mode UI
and polling remain unchanged.

## Receipts and failure classes

* PPU Job result: `details.programming = {result, operations, steps: {erase, program, verify},
  safe_off, safe_off_evidence, job_binding_sha256, …}`; `details.read = {read_address,
  read_length, bytes_read, sha256, safe_off, safe_off_evidence, …}` and the bytes as the Job
  output file.
* `safe_off` is an observation, not a declaration. The ABI-v5 adapter proves a safe release in
  exactly one place — the OpenOCD session, which refuses to return without the native ps_owner
  `SAFE_OFF_MODE_OFF_VERIFIED` line — and every receipt reports that one observation.
  `safe_off_evidence = {marker_present, admission_revoked, termination_reason}` carries the
  three conditions behind it, so `safe_off` is true only with the marker observed, the root
  Site admission actually revoked and no cancellation or timeout. This is the same record the
  root evidence file keeps; the receipt and that file cannot disagree. Four downstream gates
  check `safe_off` (root Site Worker seal, Runtime `recoverable`, Manager receipt verify, Batch
  receipt); they guard against *any* adapter, while this adapter fails closed on its own.
* Manager receipt `plasma.manager.programming-receipt.v3`: `operations`,
  `observed_operations`, `expected_steps` / `observed_steps`, `range`, `read_output`. PASS needs
  SAFE_OFF, the echoed Binding (including the list), one attempt, exactly the planned list
  (nothing skipped, nothing added) and matching evidence for every step.
* A PASS whose erase / program evidence is not the bound range seals the Site
  (`OUTCOME_UNKNOWN`). An unproven verify-only or read result is a safe failure (no write
  happened). A failing OpenOCD step with verified SAFE_OFF is a definite FAIL.
* Read Memory: the Manager fetches the Job output file through the PPU Gateway, checks length
  and SHA256 against the PPU evidence, retains it next to the run journal and serves it at
  `GET …/programming/runs/<run_id>/output` (re-hashed before every download). The Console
  downloads through the same-origin BFF only and re-hashes the bytes against the receipt.

## Qualification

Host-only tests use a fake root admission and a Flash simulator in place of OpenOCD. They prove
the contract, the argv and the evidence logic. They do **not** prove that the OpenOCD command
sequences above work on a real STM32F103 through `plasma_swd`. Until Site 2 HIL passes:

* `programming` (every list) and `read`: **NOT hardware qualified**;
* Historical HIL and cycle receipts are retained unchanged; they do not qualify this retirement.
* Retirement HIL / deployment: **NOT_RUN**, outside PR #1469 Gate 1.

Nothing here is deployed by merging. The operations Route is used only after its Resources are
activated on a PPU by an explicit programming run.
