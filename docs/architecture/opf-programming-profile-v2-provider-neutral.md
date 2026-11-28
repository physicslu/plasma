# PLASMA Programming Profile v2 / Provider-neutral Execution Plan — Host-only Contract

**Status:** additive Host-only contract and tests (Draft PR #1508); NOT wired into
Manager, Console, PPU Runtime or Site Worker. No deployment, live Provider
invocation, hardware control, FPGA access, DUT operation, Live Catalog change or
change to the existing OpenOCD ABI-v5 adapter.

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
| Electrical Programming Evidence | IC Support manufacturer baseline (`data/ic-support/manufacturer-baseline/*`, `plasma_core.ic_support.ResolvedManufacturerProfile`). The Profile stores only `{manufacturer_baseline_id, sha256}`; no voltage values are copied. |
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

Excluded: Manager REST, Provider/Runtime integration, OpenOCD adapter change
(it still ends with `reset run`), real power control, SWPC/Z2/FPGA/DUT, deploy,
merge. A mocked PASS is not electrical or SWD evidence.
