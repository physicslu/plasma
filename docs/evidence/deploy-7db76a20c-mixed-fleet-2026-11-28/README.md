# Built-in Mock PPU (#1557) — deployment and mixed-fleet validation (2026-11-28)

Owner-authorized deployment of the built-in Mock PPU (PR #1557) to the SWPC Control Station, with the needed Z2 compatibility update, followed by Mock, mixed-fleet and Z2 Site 2 checks.

**Overall: PASS** (completed 2026-11-28 15:59Z).

- The first attempt at `7db76a20c` was BLOCKED. The Control Station deployment refused a pre-#1557 active release (section *Defect*, kept below).
- Owner Gate 1 approved the fix, and it was merged as #1559 (`ef94e985d`).
- On Gate 2, the owner merged #1558 and #1559 and chose to deploy **CS only** at main `ce74da9f6`. That commit also contains #1551 (STM32F103 XL route). Z2 stays at `0.2.1-7db76a20c648`, so #1551's Z2 adapter/OpenOCD changes are **not** deployed.

## Completion at CS `ce74da9f6` (phases 3–7)

| Phase | Result | Evidence |
|---|---|---|
| 3 CS deployment | **PASS**: `plasmactl deploy local-control-station`; `7d77b39d7825` → `ce74da9f6218`; preflight PASS (journal 32 Batches / 64 Runs / 98 Starts kept, no `--dev-fresh-state`); `verify` and `status` PASS. `plasma-mock-ppu.service` is enabled and active, with 0 restarts. `mock-ppu-01` was auto-registered and enrolled. Registry has exactly `z2` and `mock-ppu-01`; fixed alias `z2` and its endpoint are unchanged. Mock listens on `127.0.80.1:18080/18081/18082`, so no port collision. Manager MACed classes: `z2` = **physical**, `mock-ppu-01` = **mock**. Fleet: 2 PPUs, 0 identity conflicts. | [`cs-ce74da9f6/`](cs-ce74da9f6/) |
| 4 Mock 8-Site E/P/V | **PASS**. Batch `56d39075`, `ppu_class: mock`, 8/8 PASS, `outcome PASS`, 0 unknown. All 8 receipts check out: image and readback SHA256 `8d3ffb02…` (`plasma-blue-pill-cdc-v0.1.bin`), observed Job binding = expected binding, `execution_owner_id` = Batch, SAFE_OFF `VERIFIED` (Mock). Reservation `NONE` afterwards. | [`mock/`](mock/) |
| 4 Independent Read | **PASS**. Read Batch `d2554abd` (`ppu_class: mock`) on Site 1, `0x08000000`, 18768 bytes. The downloaded bytes are **byte-identical** to the image. While it ran, polling saw Reservation `ACTIVE` with `owner_id` = `d2554abd…`, then `NONE` after settlement. | [`mock/p4-read-summary.txt`](mock/p4-read-summary.txt) |
| 4 STOP_QUEUING | **PASS**. Batch `f3765289` (8 Sites × Repeat 20, same IC): STOP was accepted. Result: `STOPPED` / `PARTIAL` / `STOP_REQUESTED_NOTHING_SUBMITTED`; 34 settled Cycles (all PASS), 126 not submitted, 0 UNKNOWN. Reservation `NONE` and Mock idle afterwards. | [`mock/p4-stop-summary.txt`](mock/p4-stop-summary.txt) |
| 5 Mixed Batch refusal | **PASS**. `mock-ppu-01:1` + `z2:2` → `plasmactl` exit 4, `REFUSED`. A raw POST with the same start returned **HTTP 409 `mixed_mock_physical_batch`**. The start stayed `START_STILL_ADMISSIBLE` (not consumed). Both PPUs' execution, Reservation (`NONE`, same epoch) and Site jobs were identical before and after, so the refusal came before any Reservation or hardware access. | [`mixed-fleet/`](mixed-fleet/) |
| 5 Isolation | **PASS**. Console BFF `/api/fleet` lists `z2` physical and `mock-ppu-01` mock. Mock Batches use Route `mock-site-simulated`; the physical Batch uses Route `z2-site2-stm32f103c8t6-operations` with target `linux-armv7`. Batch and Cycle records carry `ppu_class`. The historical Batch `9ed60fab` still reads `unknown`; it was not rewritten as physical. | [`mixed-fleet/`](mixed-fleet/) |
| 6 Site 2 E/P/V v0.1 Repeat 3 (same IC) | **PASS**. Batch `9a654b8b`, `ppu_class: physical`, 3 planned / 3 settled / 3 PASS, retry 0. Batch statistics count 1 Site with 3 attempts; they are not counted as 3 ICs. Each Cycle: image = readback `8d3ffb02…`, Job binding matches, owner = Batch, SAFE_OFF `VERIFIED` (the existing receipt evidence; not electrical). No OpenOCD left afterwards, Reservation `NONE`. Mock Site jobs were unchanged by the physical Batch. | [`hil-site2/`](hil-site2/) |
| 7 Post-deploy | **PASS**. CS `ce74da9f6218`; Z2 `0.2.1-7db76a20c648`. Root `e3830a03`, guard `d5ab228e`, FPGA journal `986446e7`, FPGA `operating`, Active Set `957ac4e6` gen 25 and `max_concurrent_jobs: 2` are unchanged before and after the HIL. Both PPUs are idle with Reservation `NONE`. Z2 `plasma-bootstrap`, `server`, `web` and `site-worker` are active. Rollback: CS release `7d77b39d7825` and Z2 release `0.2.1-7d77b39d7825` are still installed. | [`hil-site2/`](hil-site2/) |

Statistics: the Manager keeps no cross-Batch production total. Statistics are per Batch (Batch Statistics v1), and the Console labels a Batch whose `ppu_class` is `mock` as MOCK (`MOCK YIELD`, ...). So Mock execution cannot add to any physical count. The Console's visual MOCK labelling in a browser was NOT_VERIFIED in this run; it is covered by #1557's Hosted e2e.

Not exercised: the Z2 parts of #1551 (XL route), Read on the physical Site, multi-Site physical, Replace-IC, the FAIL path, electrical or production qualification.

# First attempt at `7db76a20c` (BLOCKED, kept for record)

## Phase results (first attempt)

| Phase | Result | Summary |
|---|---|---|
| 0 Preflight | PASS | CS `7d77b39d7825`; Z2 `0.2.1-7d77b39d7825`; Active Set gen 25; Z2 idle, Reservation `NONE`, no OpenOCD, deployment journal `runtime_active` (no recovery). The CS `status` command already fails on this install (see defect). |
| 1 Bootstrap compatibility | PASS (finding) | The installed and the running Z2 Bootstrap (running since 2026-11-27) did not report `target`, so the new Manager would class Z2 as `unknown`. The device-local package target is `linux-armv7` / `pynq-z2`. |
| 2 Z2 deployment | **PASS** | `plasmactl deploy z2-ps` (Full-Copy coordinator). Details below. |
| 3 CS deployment | **BLOCKED** | Refused at `require_owned_installation` with `active release failed integrity validation`. No state changed. |
| 4 Mock acceptance (8 Sites, Read) | NOT_RUN | Depends on phase 3. |
| 5 Mixed-fleet isolation, `409 mixed_mock_physical_batch` | NOT_RUN | Depends on phase 3. |
| 6 Site 2 E/P/V Repeat 3 | NOT_RUN | Held back for the order in the authorized plan (after the isolation checks) and its one-bounded-test limit. |
| 7 Post-deploy | PARTIAL | Z2 invariants checked (below); CS unchanged at `7d77b39d7825`. |

## Z2 deployment (phase 2)

| Item | Value |
|---|---|
| Kit | `Z2 PS release candidate` push run `46154908820`, head `7db76a20c648ac077590dec97af457f6ba91ea91`, kit `plasma-z2-ps-kit-0.2.1-7db76a20c648` (sidecar and `SHA256SUMS` OK on SWPC and on Z2) |
| Runtime | `0.2.1-7d77b39d7825` → `0.2.1-7db76a20c648`, release archive `7e409515…` |
| Transaction | `ddd84ed4-0125-487d-a682-ece1fe8aee43`, result PASS, local readiness PASS (G13 bound, controller generation 2) |
| Control plane | manifest `24617f30…` → `9b8591ec…`; `changed_files: [ppu-bootstrap-service.py]`; `bootstrap_service_restart_required: true` |
| Identity arguments | the live values: `--ppu-id z2-hil --facility-id lab --display-name z2-hil --site-count 8`; upgrade keeps the existing `ppu.yaml` |
| Bootstrap restart | after re-checking idle (no Job, Reservation `NONE`, journal `runtime_active`, no OpenOCD), only `plasma-bootstrap.service` was restarted, which is the documented step. It is `active` and `bootstrap_ready`. |
| Running Bootstrap target | `{"platform": "linux-armv7", "board": "pynq-z2", "fpga_part": "xc7z020clg400-1"}` → `physical` under #1557 |
| Current Manager (`7d77b39d7`) | still `paired`, `device_authenticated`, `device_match` after the restart. It does not read `target`. |

Invariants after the deployment compared with before (`z2/z2-state-*.txt`): Root manifest `e3830a03`, Root guard `d5ab228e`, FPGA journal `986446e7`, FPGA `operating`, Active Set `957ac4e6` gen 25, `max_concurrent_jobs: 2`, 2 enabled Sites out of 8, no OpenOCD, no admission records. Only `/opt/plasma/current` changed. Rollback target: `0.2.1-7d77b39d7825`.

Note: the read-only idle re-check that the operator ran right before `deploy z2-ps` had a parsing error and did not execute. Idle had been observed at 14:34Z, 4 minutes earlier, and the coordinator runs its own quiesce preflight. The idle re-check before the Bootstrap restart did execute.

The `MACed target → physical` classification by the **new** Manager is NOT_VERIFIED, because the new Manager is not deployed.

## Defect blocking the Control Station deployment

`utilities/plasmactl/backends/plasmactl-local-control-station` at `7db76a20c`:

- `validate_release()` (line 202) now requires `$release/ppu-control-plane/ppu-bootstrap-service.py`.
- `require_owned_installation()` (line 605) runs `validate_release` on the **currently active** release.
- `deploy_profile()` calls `require_owned_installation` (line 806) before `prepare_release`.

Any release built before #1557 has no `ppu-control-plane/`. So the first upgrade from such a release is always refused: `deploy`, `status`, `verify`, `restart` → `active release failed integrity validation` (`cs/`). Commit `509f588bf` ("first upgrade without a Mock unit") covers only the missing unit backup. The tests in `test_builtin_mock_ppu.py` use a release that already has the control plane, so they do not catch this.

Smallest fix (new Gate 1 / PR needed; not done here): stop requiring the control plane in the integrity check of the **active** release. For example, check it only for the release being prepared (the reuse branch of `prepare_release` and after `build_release_control_plane`) and in `verify_mock_ppu`. Add a regression test: upgrade from an active release that has no `ppu-control-plane/`.

What was not done: hand-editing the live release, `--dev-fresh-state`, or re-installing to get around the check. Each of these would change or skip live state or an integrity guard.

## Not committed

The downloaded kit, SSH helpers and raw logs stay in the SWPC evidence root `<swpc-evidence-root>/deploy-1557-mixed-fleet-20261128`.
