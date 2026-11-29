# C8T6 RESET_HALT / RESET_RUN and H2 live Profile — Site 2 HIL (2026-11-29)

Owner Gate 1 (2026-11-29): **R-1 = a** (the shipped C8T6 Route permits
NO_RESET / RESET_HALT / RESET_RUN, default NO_RESET), **R-2 = a** (SWD clock
judged by the Provider-reported `adapter_khz`, no logic analyser). Route change
#1574 (main `8323b2d43`). Hardware: Z2 `z2-hil` Site 2, STM32F103C8T6 Blue
Pill, image v0.2 `e691ab23…` (62 800 B). Raw logs stay in the owner's
evidence store (`plasma-evidence/c8t6-reset-hil-20261129`).

## Deployment (Controller Side only)

- Runtime delta `3786d44f0` → `8323b2d43`: the C8T6 Route JSON only. Z2 Runtime stays `0.2.1-3786d44f0199`.
- Pre-checks: z2 and mock-ppu-01 idle, no open or UNKNOWN Batch. Catalog `--backup` verified, `user_version` 3 ([b2-catalog-backup.txt](b2-catalog-backup.txt)).
- Control Station `3786d44f0199` → **`8323b2d436a7`**, deploy + verify PASS. The built-in Profile reports `route_permitted` = NO_RESET, RESET_HALT, RESET_RUN.

## DUT observation method

[`cdc_observe.py`](cdc_observe.py) passively reads the Blue Pill USB CDC ports on SWPC (presence, enumeration time, bytes in a 3–4 s window). Firmware v0.2 prints `HB version=0.2 seq=N uptime_ms=…` while running.

- Baseline (after today's NO_RESET flash): `8D8C067A5749` was present but sent **0 bytes** (core halted). The other board kept its heartbeat ([b3-0-baseline.json](b3-0-baseline.json)).
- B3-2 below proves `8D8C067A5749` is the Site 2 DUT.

The PPU's own `observed_target_state` stays `NOT_OBSERVED`; the DUT state below is external CDC evidence only.

## Part B — RESET

| # | Job | PPU Receipt | External DUT observation | Result |
|---|---|---|---|---|
| B3-1 | E/P/V, RESET_HALT, batch `dd6c5db7`, `job-20261129-134859-8133bfd8` | PASS; finalization RESET_HALT `SUCCEEDED`; Plan observed == expected; readback = image; SAFE_OFF; Resource re-activated (new Route digest → Active Set gen 26) | 0 bytes, no re-enumeration (halted) | **PASS** |
| B3-2 | E/P/V, RESET_RUN, batch `83027ffd`, `job-20261129-134925-1c40daae` | PASS; RESET_RUN `SUCCEEDED`; Plan match; Active Set reused | `8D8C067A5749` **re-enumerated 13:49:33Z** (8 s after the Job); `HB version=0.2 seq=1 uptime_ms=1434` → freshly booted v0.2; other board unaffected | **PASS** |
| B3-N | Read 1 KiB with RESET_HALT | HTTP **422** `read_finalization_denied`; no Batch, no Job (Site 2 latest Job is still B3-2) | — | **PASS** |

Details: [b3-1-summary.txt](b3-1-summary.txt), [b3-1-cdc.json](b3-1-cdc.json), [b3-2-summary.txt](b3-2-summary.txt), [b3-2-cdc.json](b3-2-cdc.json), [b3-n-summary.txt](b3-n-summary.txt).

## Part A — H2 live Programming Profile (live Catalog DB → v4)

- **A0** Pre-Profile `--backup` `catalog-pre-profile-20261129.sqlite3`, `user_version` 3, sha256 `73713c64…` ([a0-catalog-backup.txt](a0-catalog-backup.txt)).
- **A1** Profile `7de34845…` r1 created via the Manager API: SWD 1 MHz, Region 0x08000000 + 64 KiB, NO_RESET only. Status VALID; DB migrated to **v4** on this first save.
  - Site 2 E/P/V, batch `afc366d1`, **PASS**.
  - Receipt: `programming_profile` r1, observed snapshot `952824ef…` == saved, Plan match, **`adapter_khz` 1000**, readback = image.
  - Resource re-activated (effective Route).
- **A2** Same Profile edited to r2 (SWD 4 MHz, snapshot `e64f004a…`). Site 2 E/P/V, batch `40e80178`, **PASS**.
  - Receipt: r2, **`adapter_khz` 4000**, Plan match.
- **A3** After `plasmactl restart local-control-station`, both the Manager and the Console BFF list r2 as VALID.
  - Live Console, read only ([a3-console-view.json](a3-console-view.json)): EMode lists and selects "H2 Site 2 SWD 4 MHz · r2" with New/Edit/Duplicate/Delete ([a3-emode.png](a3-emode.png)).
  - PMode lists and selects it with **0** editor buttons ([a3-pmode.png](a3-pmode.png)).
- **A4** Closing Batch: built-in Profile, E/P/V, RESET_RUN, batch `60cf1ab0`, **PASS**.
  - Active Set back to the built-in Resource Set `05b3e967…` (gen 29).
  - Site 2 DUT re-enumerated 13:52:06Z with `HB version=0.2`; it is running at the end.

`provider_settings.reported` is `null` on the physical PPU (the Mock PPU reports it). `adapter_khz` comes from the Provider's execution evidence. Per R-2 this was not checked with a logic analyser.

## End state

| Item | State |
|---|---|
| Control Station | `8323b2d436a7` |
| Z2 Runtime | `0.2.1-3786d44f0199` |
| Root / guard / journal / FPGA | `e3830a03` / `d5ab228e` / `986446e7` / operating (unchanged) |
| Active Set | `05b3e967…` gen 29 (built-in) |
| Catalog DB | **v4**, one Profile (r2) |
| Site 2 DUT | running v0.2 |

[z2-state-after.txt](z2-state-after.txt).

## Rollback (not executed)

1. Controller → `3786d44f0199` (the Route then permits NO_RESET only). The DB being v4 is fine for that release.
2. Further back to `ce74da9f6218`: stop the Manager, then `--restore` `catalog-pre-profile-20261129.sqlite3` (never `cp`). This discards the H2 Profile. Z2 must also go back to `0.2.1-7db76a20c648` (lockstep).

## Not run

Site 1, multi-Site, Repeat; logic-analyser SWCLK (R-2); RESET_HALT followed by an observed halted PC via SWD; Power Control or electrical SAFE_OFF; ST-LINK.
