# PLASMA Programming Profile v2 / Provider-neutral Execution Plan — Host-only Contract

**Status:** Phase 1 Host-only contract merged in #1508 (main 726fd475e). **Phase 2
(Managed Runtime Integration, this section below):** wired into Manager Batch → PPU Job →
SiteManager admission → C-3 Site Worker → ABI-v5 adapter → Receipt, Host-only / Mock /
hosted-CI evidence only. Not deployed; no Z2, FPGA, DUT, real OpenOCD session or HIL.
**Phase 3 (Profile Editor + managed Profile selection, section below):** Controller-local
Profiles in the Manager SQLite Catalog database, EMode Editor, PMode selection, Batch-frozen
revision → effective Route → Resource Set → PPU admission → Provider. Host-only / Mock /
hosted CI only; not deployed, HIL NOT_RUN.

A Profile is a Controller-local configuration that its owner creates, edits,
saves and selects. There is **no** Profile approval / review workflow and no
qualification or 5 MHz evidence requirement in this contract.

Source: `software/python/plasma_opf/profile_v2.py`.
Tests: `software/python/tests/test_opf_profile_v2.py`.

## Reused contracts (nothing duplicated)

| Concern | Existing owner reused by v2 |
| --- | --- |
| Job kind, E/P/V list, READ, range, Site | Job Binding `plasma.opf.job-image-binding.v1` (`bundle_v3.job_image_binding`). The Plan takes the Binding document itself and hashes it with `bundle_v3.canonical_json`, so `job.job_binding_sha256` equals `bundle_v3.verify_job_binding`. |
| Legal E/P/V list | `bundle_v3.normalize_operations` (`[erase, verify]`, mis-ordered, repeated, `read`, `flash_cycle` refused). |
| Resource / Package identity | Bundle v3 and `plasma.opf.programming-resource-set.v2`; the Plan only carries `asset_set_sha256`. |
| Electrical Programming Evidence | IC Support manufacturer baseline (`data/ic-support/manufacturer-baseline/*`, `catalog.research.ic_support.ResolvedManufacturerProfile`). The Profile stores only `{manufacturer_baseline_id, sha256}`; no voltage values are copied. |
| Basic provider capability | `plasma.ppu.provider-capabilities.v2` stays. The additive `plasma.opf.provider-execution-capabilities.v1` only describes procedures, segmentation and finalization. |
| Managed Lifecycle | Unchanged. Manager Batch → PPU Job → Site Worker remains the only execution path (U10). |

## Profile (`plasma.programming-profile.v2`)

| Field | Required | Contract |
| --- | --- | --- |
| `identity` | yes | local `profile_id`, local `part_number`, `manufacturer_icpn` |
| `provider` | yes | Provider `id` + opaque `settings`; future PPU admission must still check them against the Provider-owned options schema |
| `memory.regions[]` | yes | 1–16 non-overlapping Regions: `id`, `address`, `size`, `erase_unit`, `program_unit`, `operations` (ordered subset of erase/program/verify/read). `size` and `address` are whole erase units; `erase_unit` is a multiple of `program_unit`. |
| `workflows.programming` | yes | ordered `provider.execute` / `hardware.action` steps for the `programming` Job |
| `workflows.read` | no | exactly one `provider.execute` (operations `["read"]`); without it a READ Job is refused (`WORKFLOW_UNDEFINED`) |
| `completion` | no | `permitted`: the finalizations a Job may explicitly request. `NO_RESET` is always included and is always the default; a Profile cannot set another default. |
| `hardware.power_source` | no | `external` (default) / `ppu` / `fixture`; external power cannot be driven |
| `electrical_evidence` | no | reference to the existing manufacturer baseline |

The snapshot is the normalized document (defaults written in), so the digest
names the effective policy. Provider steps are whole procedures, never
OpenOCD/Tcl or flash commands. When more than one Provider segment exists,
each declares its operations and together they partition erase → program →
verify in order.

## Plan (`plasma.opf.execution-plan.v1`)

`build_execution_plan(profile, provider_capabilities, job_id=, job_binding=,
asset_set_sha256=, hardware_capabilities=None, target_finalization=None,
electrical_evidence=None)`:

1. **Job** from the Binding: `programming` + E/P/V list, or independent
   `read`. Single-operation Jobs (`operation: "erase"`) and `flash_cycle` are
   refused. Site 1–8.
2. **Memory Region eligibility:** the Binding range must sit inside exactly one
   Region that lists every Job operation; erase starts on an erase unit (erase-only
   also ends on one); program starts on a program unit.
3. **Provider Capability Matching:** same Provider ID; every procedure exists;
   each Job operation is assigned to the first segment declaring it and must be
   supported by that procedure; segments with no work are dropped (hardware steps
   stay); several segments require `segmented: true`.
4. **Completion Policy / Target Finalization** (owner-approved, configurable):
   requested = the Job's explicit `target_finalization`, otherwise `NO_RESET`;
   `RESET_HALT` / `RESET_RUN` therefore always need explicit Job intent. It must
   be in the Profile's `permitted` (`FINALIZATION_NOT_AUTHORIZED`) and in the
   finalizing (last) procedure's `finalizations` (`FINALIZATION_UNSUPPORTED`).
   An independent READ is always `NO_RESET` (`READ_FINALIZATION_DENIED`).
   Intermediate segments must support `NO_RESET`. A procedure that always ends
   in `reset run` cannot list `NO_RESET`, so it cannot satisfy the default.
   After the finalizing segment no `reset.set` and no `power.set` may follow,
   except `power.set off` after `NO_RESET` (`FINALIZATION_HARDWARE_CONFLICT`):
   otherwise the declared end state would be contradicted or firmware started.
5. **Hardware actions:** each action and named power/reset/signal resource must
   be declared by the (mock) hardware capabilities.
6. **Exact ICPN:** the Profile `manufacturer_icpn` must equal the Job Binding
   `icpn` (`ICPN_MISMATCH`).
7. **Electrical evidence:** the caller-resolved baseline
   `{manufacturer_baseline_id, sha256, icpn}` (from
   `ResolvedManufacturerProfile`) must equal the Profile reference
   (`ELECTRICAL_EVIDENCE_MISMATCH`) and describe the exact Profile ICPN
   (`ELECTRICAL_EVIDENCE_ICPN_MISMATCH`). A `power.set on` step needs
   it resolved (`ELECTRICAL_EVIDENCE_REQUIRED`, from the Electrical Programming
   Profile TODO in `docs/development/todo.md`). Site electrical compatibility stays
   `not_evaluated`.

The Plan is canonical JSON with a SHA-256: intent and identity, **not**
authorization. PPU exact Active Set, Provider options schema, Job Binding and
Site admission checks remain mandatory at any future integration.

## Requested vs observed finalization

`finalization_record(plan, observed)` returns
`{requested, observed, verified}` with observed ∈ `NOT_OBSERVED` / `HALTED` /
`RUNNING` / `UNKNOWN`. `verified` is true only when an explicit `RESET_HALT` /
`RESET_RUN` request meets the matching observation. `NO_RESET` means
"reset/run not requested" and is never verified as a target state. See
[Target Finalization TODO](opf-target-finalization-controlled-run-todo.md).

## Phase 2 — Managed Runtime Integration

Single execution path, unchanged: Manager Batch → PPU Job → SiteManager admission →
Site Worker C-3 → Provider (ABI-v5 OpenOCD adapter, or the Mock interface) → Receipt →
Manager Batch Ledger. No second engine, scheduler or standalone path.

**Profile authority (no new store).** The Profile is a pure function of the existing
Programming Resource Set (`profile_from_resource_set`): identity = profile package id + ICPN,
Provider = platform-provider package, settings `{}` (the Runtime passes no Provider options
today), one Memory Region = the Route Flash window (`flash_base`/`flash_size`, erase unit;
`program_unit` = erase unit because the existing window already admits Images only on an
erase boundary — nothing is relaxed; Banks are not Regions, so a legal cross-Bank STM32F103
XL window stays one Region), operations = Route operations, `programming` + `read` single-
procedure workflows. The only new data is an optional Route `profile.completion.permitted`
(ordered, must include `NO_RESET`), carried as `plasma-completion.json` in the profile package
and as `constraints.completion_permitted` in the Resource Set (both omitted when absent, so
existing Resource Set digests are unchanged). The Manager derives it from its Controller-local
Route; the PPU re-derives it from its verified Active Set. A Route edited mid-Batch yields
another Resource Set and the plan refuses it (`batch_resource_not_active`), so Repeat / Retry
/ Continue never adopt an edited Profile; `target_finalization` is part of the frozen Batch spec.

**Installed capabilities.** A Site interface declares `EXECUTION_PROCEDURES`
(`SINGLE_SESSION_PROCEDURES`: `programming` E/P/V with NO_RESET/RESET_HALT/RESET_RUN, `read`
with NO_RESET; not segmented, no hardware actions). The capability snapshot uses the Active
Set's provider id and is reported per Site in `/api/status?site=N` →
`ppu.active_resources.execution_capabilities`. The Mock interface declares its own; nothing
crosses between Mock and physical interfaces. The C-3 Worker additionally refuses a
finalization its adapter does not list (`FINALIZATION_UNSUPPORTED`, before the operation guard).

**Execution identity (no circular hash).** `managed_execution_identity(resource,
capabilities, job_id, job_binding, asset_set_sha256, target_finalization)` returns Profile,
Capability and Plan digests plus the requested finalization. The Plan references the Job
Binding digest, so the Plan digest never enters the Binding:

| Step | Carries |
| --- | --- |
| Manager plan | builds the Plan with a preview Job ID to refuse early (`422 execution_plan_denied`); stores Profile / Capability digests + requested finalization (`plan.execution`) |
| Job request | `execution_intent: {target_finalization, profile_snapshot_sha256, provider_capabilities_sha256}` (required with every Job Binding) |
| PPU admission | re-derives Profile (Active Set) + Capabilities (installed interface) + Plan (verified Binding, PPU Job ID, Active Set); refuses `EXECUTION_PLAN_DENIED:<code>` / `EXECUTION_INTENT_MISMATCH:<field>` before any Site work; the admitted identity (Job `job_binding` echo) adds `profile_snapshot_sha256`, `provider_capabilities_sha256`, `execution_plan_sha256`, `target_finalization` |
| Manager Receipt | rebuilds the expected Plan with the PPU's Job ID and compares (`EXECUTION_PLAN_NOT_CONFIRMED`); `terminal_evidence` also requires expected = observed Plan digest |

**Completion Policy matrix (ABI-v5 adapter).**

| Requested | Allowed when | Commands after the listed steps | Receipt `execution` | `observed_target_state` |
| --- | --- | --- | --- | --- |
| `NO_RESET` (default) | always | none → `shutdown` | `NOT_REQUESTED` | `NOT_OBSERVED` |
| `RESET_HALT` | explicit Job request + Route permits + installed procedure + adapter | `verify_image` gate (readback lists), `reset halt` → `shutdown` | `SUCCEEDED` / `FAILED` / `NOT_EXECUTED` | `NOT_OBSERVED` |
| `RESET_RUN` | same | `verify_image` gate, `reset run` → `shutdown` | same | `NOT_OBSERVED` |
| any on `read` | never (`READ_FINALIZATION_DENIED`, Worker `REQUEST_INVALID`, adapter `FINALIZATION_UNSUPPORTED`) | — | — | — |

OpenOCD aborts at the first failing `-c` command, so an E/P/V failure or a `verify_image`
mismatch never reaches the reset. Timeout / Cancel kill the session; the SAFE_OFF cleanup probe
is the fixed `dap init` session without reset. A failed reset after every step is
`FINALIZATION_FAILED` (Flash `steps` kept, `flash_steps_passed: true`, SAFE_OFF verified,
Site not sealed); the Manager reports `FINALIZATION_FAILED`, keeps `flash_steps_verified`, and
the Batch never retries it (`FINALIZATION_FAILED_NOT_RETRYABLE`). The Manager computes
`finalization.verified` itself (`finalization_record`): true only for an explicit request
matched by an observed `HALTED`/`RUNNING`, which the ABI-v5 adapter never reports.

**Evidence classes.** Host-only implementation + Mock validation (Manager FakeGateway, real
SiteManager + Mock interface, REST → C-3 Worker → ABI-v5 argv → fake OpenOCD command recorder).
Installed Runtime: not deployed. Physical HIL: NOT_RUN (real OpenOCD chain-abort behaviour,
`verify_image` on STM32F1, post-`shutdown` target state are NOT_VERIFIED).

## Phase 3 — Programming Profile Editor and managed Profile selection

**Authorities (unchanged, separate).** Production Catalog = Exact ICPN and commercial identity
(Official revisions); IC Support manufacturer baseline = geometry / electrical facts
(`ResolvedManufacturerProfile`, referenced only); Programming Route = supported Provider,
Flash window, operations and Completion Policies the Route permits; **Controller-local
Programming Profile** = the user's execution settings (this phase); installed PPU capability =
`EXECUTION_PROCEDURES` of the Site interface. A Profile never changes a Catalog row,
manufacturer fact or Qualification Level and needs no approval, certification or publication.

**One execution authority.** A user Profile is the same `plasma.programming-profile.v2`
document. `apply_profile(base_route, snapshot)` validates it against its base Route and returns
the *effective Route* the existing Bundle writer, Resource identity, PPU admission and Provider
already consume; the PPU re-derives exactly that Profile from the Active Set
(`profile_from_resource_set`, equal digest required). A Profile may only narrow its Route:

| Profile field | Effective Route field (existing consumer) | Rule |
| --- | --- | --- |
| `memory.regions[0]` (`id` = `flash`) | `flash_profile.flash_base` / `flash_size`, `max_image_bytes` | inside the Route window, on the erase grid; erase / program unit read-only (manufacturer geometry); one Region (the Provider has one Flash window) |
| region `operations` (+ `read` workflow) | `capabilities.operations` | subset of the Route operations; at least one of E/P/V |
| `provider.settings.swd_clock_hz` | `flash_profile.transport_settings.clock_hz` → Site Worker FlashProfile → ABI-v5 `adapter speed` | Provider-owned schema `bundle_v3.PROVIDER_SETTINGS_SCHEMA`: 1 kHz–12.5 MHz, 1 kHz step; absent = Engine default; manufacturer limit = none declared |
| `provider.settings.programming_pacing_us`, `busy_check_enable` (each optional; #2052) | `flash_profile.programming_settings` → Site Worker FlashProfile → arguments of the native Programmer | Only Providers that declare them (native STM32F1); any other Provider refuses them. Pacing 0–1,000,000 us is the least time between two Flash writes; default 0. BSY check: default on; a pacing of 0 always turns it on. The user decides about it, in EMode and in PMode: with the check off the program waits by time and does not confirm each write (risk `BUSY_CHECK_OFF`). A pacing below the manufacturer's longest program time (read-only reference) is allowed with the added risk `PACING_BELOW_MANUFACTURER_PROGRAM_TIME`: writes can be lost and only Verify finds that. The Editor and the START confirmation show the text that applies, and one more when Verify is not chosen; nothing is refused. A pacing that cannot fit into the Job Timeout is refused, never shortened: by the Manager before START for a BIN Image (`pacing_exceeds_job_time`), and by the PPU for every Image before the Site is touched (`PACING_EXCEEDS_JOB_TIME`). The effective values are in the Job evidence (`flash_write`) and the Receipt (`provider_settings.effective`). `constraints.parameters` of a Profile view lists every timing parameter as `CONFIGURABLE`, `READ_ONLY`, `PROVIDER_MANAGED` or `NOT_IMPLEMENTED` |
| `provider.settings.program_unit_timeout_ms`, `erase_unit_timeout_ms`, `busy_polling_interval_us` (each optional; #2052) | the same `flash_profile.programming_settings` | Same Providers and same way as above. The longest wait for one half-word (1–1,000 ms, default 100), for one page (1–2,000 ms, default 200), and the time between two status reads while the chip is busy (0–1,000 us, default 0; the first read never waits). The polling interval must be shorter than both timeouts (`BUSY_POLLING_NOT_SHORTER_THAN_TIMEOUT`). A timeout below the manufacturer's longest time (read-only reference) is allowed with the risk `PROGRAM_TIMEOUT_BELOW_MANUFACTURER_TIME` or `ERASE_TIMEOUT_BELOW_MANUFACTURER_TIME`. Defaults are never written, so an older Bundle keeps its SHA-256. The program prints the values it used; the PPU compares them with the Bundle (`PROGRAMMING_SETTINGS_NOT_OBSERVED`) and keeps them as `flash_waits` |
| `completion.permitted` | Route `completion_permitted` | subset of what the base Route permits; `NO_RESET` always included |
| `hardware.power_source` | — | `external` only (no Site power adapter) |
| `electrical_evidence` | the document itself, as `plasma-programming-profile.json` in the programming-profile package and `programming_profile` in the Resource Set | only when present; must match the IC Support baseline id + canonical SHA-256 + exact ICPN |

A Profile equal to the built-in one returns the base Route itself, so unmodified built-in
Routes keep their Resource and Profile digests (verified for both committed Routes). The
Resource Set gains two optional fields, emitted only when used: `constraints.transport_clock_hz`
(a Route with `transport_settings`) and `programming_profile`; an embedded document must be
canonical (`PROFILE_NOT_CANONICAL`) and agree with every Route field
(`PROFILE_RESOURCE_MISMATCH`). Tampered member bytes fail the manifest SHA-256
(`BUNDLE_FILE_MISMATCH`).

**Job Timeout.** `job_timeout_s` is a Job setting of the Config, beside `retry_limit`, and not
part of the Profile or the Bundle: whole seconds from 10 to 300, default 180, for every Provider
and for a Mock. The Manager sends it to the PPU with every Job (`timeout_s`) and says UNKNOWN only
120 s after it. 300 s is the time of one Programmer session on the PPU, so a longer Job could not
run. At the timeout the PPU kills the Programmer and then proves SAFE_OFF in a new session; the
proof has its own time and does not depend on the Job Timeout. Without the proof the Site stays
closed. A Config, Project or START without the value has the default.

**Storage: Manager SQLite Catalog database, schema v4.** No separate Profile database. Two
tables beside, never inside, the Official Catalog tables:

| Table | Key | Content |
| --- | --- | --- |
| `programming_profiles` | `profile_id` (32 hex, stable) | `exact_icpn` + `icpn_key` (stable Exact ICPN, no Catalog row id), `current_revision` (FK → revisions, deferred), `created_at`, `updated_at`, `deleted_at` |
| `programming_profile_revisions` | (`profile_id`, `revision`) | `display_name`, `base_route_id`, canonical `snapshot_json`, `snapshot_sha256`, `actor`, `created_at` — immutable |

Migration: additive `CREATE TABLE IF NOT EXISTS` + `PRAGMA user_version = 4` inside the first
Profile write only; reads of a v3 database return no Profiles and do not migrate. Official
Publish / Rollback touch only `catalog_*` rows and the active revision pointer, so they never
rewrite, roll back or delete a Profile. Every save is a new revision (`BEGIN IMMEDIATE`,
expected-revision check → `409 profile_revision_conflict`); delete marks `deleted_at` and keeps
every revision readable (`GET …/profiles/{id}?revision=N`). Display name and timestamps never
enter the snapshot digest. Audit: `PROFILE_CREATE` / `PROFILE_UPDATE` / `PROFILE_DELETE` in
`catalog_audit_events`. Backup / restore: `--backup PATH` (SQLite online backup, verified
`integrity_check` / `foreign_key_check` / schema version) and `--restore PATH --actor …`
carry every Profile revision with the Official revisions, overlays and Evidence metadata. Rollback
note: a Manager older than this phase reads only schema ≤ 3, so once a Profile has been saved
the database must be restored from a pre-Profile backup before such a rollback.

**Manager API** (`plasma_manager.programming_profiles`, Manager-owned, not under a PPU):

| Method / path | Result |
| --- | --- |
| `GET /api/programming/profiles?icpn=&ppu_alias=` | built-in (Route-derived) Profiles + user Profiles, each with status `VALID`/`INVALID` + reasons, Catalog presence, constraints and electrical / capability view; `ppu_alias` narrows to the Routes that PPU's class may run |
| `POST /api/programming/profiles` | `{display_name, base_route_id, profile}` → revision 1 (`201`) |
| `GET /api/programming/profiles/{id}[?revision=N]` | current or historical revision (+ revision list) |
| `PUT /api/programming/profiles/{id}` | `{revision, display_name, base_route_id, profile}` → next revision |
| `DELETE /api/programming/profiles/{id}?revision=N` | retire from selection; history kept |

Validation is Manager-side (`422 profile_invalid` + code). A stored Profile whose Route,
ICPN or evidence no longer applies is reported (`BASE_ROUTE_UNAVAILABLE`,
`ICPN_NOT_IN_ACTIVE_CATALOG`, …) and refused at Batch start, never rewritten or deleted.
None of these calls touches a PPU. Web BFF: same paths under `/api/manager/programming`;
reads carry no capability; create / save / delete need the same-origin check and the
maintenance capability of the PPU the Console declares (`?ppu_alias=`), the boundary already
used for issuing a start.

**Batch.** A Batch names `profile: {profile_id, revision[, snapshot_sha256]}` and an optional
`target_finalization`. `ProgrammingBatchCoordinator._start` resolves it **once** (stale revision →
`409 profile_revision_conflict`, other ICPN → `422 profile_icpn_mismatch`, Completion Policy the
Profile does not permit → `422 finalization_not_permitted`, inapplicable → `422 profile_invalid`),
before the start is consumed, and freezes the snapshot into the Batch specification and the
Batch record (`batch.profile`, `batch.target_finalization`). Every Site, Cycle, Repeat and Retry
reuses that snapshot; an edit or delete later changes nothing in a running or finished Batch.
Each Job keeps its own Binding, Plan and Site identity. The Receipt adds
`programming_profile {profile_id, revision, display_name, base_route_id, snapshot_sha256}` and
`provider_settings {planned, reported, adapter_khz}`; Cycle History adds the observed Profile and
Plan digests.

**UI.** EMode: Profile Selector + Editor inside Programming Job field 2-1 (below the Target
IC): built-in / user Profiles, New / Edit / Duplicate / Save / Delete, sections General / IC
Identity, Programming Operations, Memory Regions, Provider Settings, Completion Policy,
Electrical / Hardware, dirty state, revision conflict and capability limits; only a saved
revision is ever sent. PMode: the same Selector without the Editor (select / view / execute).
Both: per-Job Completion Policy select limited to what the Profile permits.

**Not supported (shown read-only / UNSUPPORTED, never offered):** more than one Region,
EEPROM / OTP / Option Bytes backends, user Tcl / target cfg / executable / MMIO, Provider
timeout, programmable VDD / VPP, current limit, V/I measurement, hardware NRST, BOOT control,
Pin Matrix, `ppu` / `fixture` power. Electrical compatibility `NOT_EVALUATED`; measurement
`NOT_MEASURED`.

**Evidence.** Host-only (`tests/test_programming_profile_editor.py`: Profile → Bundle → PPU
re-derivation, SQLite v4 store incl. Publish / Rollback / migration / backup, Manager REST,
Batch freeze + Receipt, REST → C-3 Worker → `adapter speed 2000` recorder), Web BFF / contract
tests, Mock CD (real Manager + Mock PPUs: save → reread → Batch with `RESET_HALT` on a Mock
fixture Route → Receipt → edit → stale revision 409 → READ reset 422 → Manager restart → Batch
r2). Physical HIL: NOT_RUN; a Mock RESET_* permission is never a Physical Route permission
(at Phase 3 the shipped C8T6 Route permitted `NO_RESET` only; since the owner Gate 1 of
2026-11-29 it permits `NO_RESET`, `RESET_HALT` and `RESET_RUN`, default `NO_RESET`).

## Phase 4 — Mock System Acceptance and Deployment Readiness

Acceptance evidence, cross-version (live Controller / PPU code) results and the
lockstep deploy / `--backup` / `--restore` rollback procedure:
[ppv2-phase4-mock-acceptance-2026-11-29](../evidence/ppv2-phase4-mock-acceptance-2026-11-29/README.md).
Controller Side and PPU Side move in lockstep; restore the Catalog database only
with `--restore` (WAL mode), never by copying the file.

## Hardware actions (reserved for a later real Hardware Adapter)

| Action | Typed fields | Notes |
| --- | --- | --- |
| power.set | domain_id, state: on/off | not for external power; `on` needs resolved electrical evidence |
| power.wait_good | domain_id, timeout_ms | observation only |
| reset.set | reset_id, state: assert/release | NRST ownership handover required |
| signal.set | signal_id, state: active/inactive/high_z | logical signal, not raw MMIO |
| signal.read | signal_id | |
| delay | duration_ms | bounded |

No scripting, loops, Tcl, raw register addresses or Pin Routing Matrix.
`hardware_callback` is reserved and must be false.

## Host-only validation and limits

Tests build real Job Bindings from the committed
`z2-site2-stm32f103c8t6-operations` Route, run an independent Mock Vendor
Provider and Mock Hardware recorder through single and segmented Plans, resolve
the real STM32F103C8T6 manufacturer baseline, and cover negative cases
(geometry, overlap, eligibility, alignment, illegal lists, READ shape,
unauthorized/unsupported finalization, electrical mismatch, forged snapshots,
duplicate JSON keys, callback) plus Bundle v3 / Job Binding v1 compatibility.

Phase 1 excluded runtime integration; Phase 2 adds it and Phase 3 the Editor (above). Still excluded: real
power control, hardware actions, segmented Providers, `PROGRAMMING_REQUIRED_RUN_ONCE` /
`TEST_RUN`, SWPC/Z2/FPGA/DUT, deploy, merge. A mocked PASS is not electrical or SWD evidence.
