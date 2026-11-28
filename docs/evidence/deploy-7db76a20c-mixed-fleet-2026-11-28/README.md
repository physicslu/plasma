# Built-in Mock PPU (#1557) — deployment and mixed-fleet validation (2026-11-28)

Owner-authorized deployment of main `7db76a20c` (PR #1557, built-in Mock PPU) to the SWPC Control Station, with any needed Z2 compatibility update, followed by Mock, mixed-fleet and Z2 Site 2 checks.

**Overall: BLOCKED.** The Z2 part is done and PASS. The Control Station deployment is refused by the canonical `plasmactl deploy local-control-station` before it changes anything, because of a defect in #1557 (details below). Every check that needs the new Manager or the Mock PPU is NOT_RUN.

## Phase results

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
