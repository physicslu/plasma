# Programming Profile v2 Phase 2–4 deployment — main `3786d44f0` (2026-11-29)

Owner Gate 1 (2026-11-29): deploy Phase 2–4 in lockstep; **D-1 = a** (accept
NO_RESET: no unconditional `reset run` after programming), **D-2 = a** (built-in
Profile only; the live Catalog database stays schema v3). Procedure:
[Phase 4 Deployment Readiness §6](../ppv2-phase4-mock-acceptance-2026-11-29/README.md).

Environments: SWPC local Control Station (Controller Side), Z2 `z2-hil`
(PPU Side), built-in Mock PPU `mock-ppu-01`. Raw logs stay in the owner's
evidence store (`plasma-evidence/deploy-ppv2-3786d44f0-20261129`).

## Result

| Step | Result | Evidence |
|---|---|---|
| 0 Pre-check | PASS: no open / UNKNOWN Batch (32 journalled, all settled), z2 + mock idle, no Reservation | — |
| 0 Catalog backup (new CLI `--backup`) | `BACKUP_VERIFIED`, `user_version` 3, active `b2e27bd4…`, integrity ok, sha256 `73713c64…` | [p0-catalog-backup.txt](p0-catalog-backup.txt) |
| 1 PPU Side | Z2 `0.2.1-7db76a20c648` → **`0.2.1-3786d44f0199`**, tx `a06ddffd`, PASS; kit run 46264495058 (sha256 `f324186f…`, sidecar match) | [z2-deploy-summary.txt](z2-deploy-summary.txt) |
| 1 Services | Site Worker, package-control, plasma-server restarted by the deployment; `plasma-bootstrap` restarted (flagged `bootstrap_service_restart_required`; changed: `ppu_opf_reference_openocd.py`, `ppu_site_adapter_abi5.py`, `ppu_site_worker.py`) | — |
| 1 Invariants | Root manifest `e3830a03`, Root guard `d5ab228e`, journal `986446e7`, FPGA operating, Active Set `957ac4e6` gen 25 — unchanged | [before](z2-state-before.txt) / [after](p5-z2-state-after.txt) |
| 2 Controller Side | Control Station `ce74da9f6218` → **`3786d44f0199`**, deploy + verify PASS, Selector healthy, z2 READY, mock-ppu-01 enrolled | — |
| 2 Catalog | still `user_version` 3, no Profile tables (D-2 = a) | — |
| 3 Mock smoke | mock-ppu-01 Sites 1–8 E/P/V batch `f554ca80`, 8/8 PASS; every Receipt Plan observed == expected, NO_RESET / NOT_REQUESTED, SAFE_OFF | [p3-mock8-receipts.txt](p3-mock8-receipts.txt) |
| 4 H1 (physical) | z2 Site 2 E/P/V, image v0.2 `e691ab23…` 62 800 B, batch `3bd85e98`, job `job-20261129-130110-9099c959`, **PASS**; readback = image; Plan `93c89d44…` observed == expected; NO_RESET, finalization `NOT_REQUESTED`; `adapter_khz` 2000; SAFE_OFF; Active Set **reused** (built-in Route digest unchanged, no activation) | [p4-h1-receipt.txt](p4-h1-receipt.txt) |
| 4 H1-R (physical) | z2 Site 2 Read 64 KiB, batch `15b7ad98`, job `job-20261129-130141-43159ad7`, **PASS**; first 62 800 B == image; NO_RESET; Plan match; SAFE_OFF | [p4-h1r-summary.txt](p4-h1r-summary.txt) |
| 4 H2 | NOT_RUN (D-2 = a) | — |

## Notes

- **D-1 consequence:** the PPU reports finalization `NOT_REQUESTED`; the DUT is not reset after programming and needs a manual reset / power cycle to run. The DUT's actual state was not observed (`NOT_OBSERVED`).
- **Execution note:** the idle check before the `plasma-bootstrap` restart failed to parse (wrong JSON shape) and the restart ran anyway. Afterwards: Sites 1/2 idle, no Job since the runtime restart, Controller Batch/Run journals unchanged since 2026-11-28 — no impact.
- Not in scope / not run: Catalog content publication (#1561, #1565–#1570 data stays unpublished in the live DB), RESET_HALT/RESET_RUN on hardware, multi-Site or repeat stress, ST-LINK.

## Rollback (not executed)

Lockstep: Z2 → `0.2.1-7db76a20c648`, Control Station → `ce74da9f6218` via the backends. The Catalog database is still v3, so no restore is needed; the verified backup `~/.local/state/plasma/local-control-station/backups/catalog-pre-ppv2-3786d44f0-20261129.sqlite3` stays in place (restore only with `--restore`, never `cp`).
