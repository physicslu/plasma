# Programming Profile v2 Phase 4 — Mock System Acceptance (2026-11-29)

Base: main `52e19c58a` (#1508, #1562, #1563, #1564, #1565). Host-only / Mock /
loopback. **No deployment, no live Catalog database, no physical PPU, FPGA,
DUT or ST-LINK.** Nothing here is physical HIL evidence.

Product terms follow #1564: Controller Side (Console, BFF, Plasma Manager,
Controller-local Storage incl. IC Catalog + Programming Profiles) and PPU Side
(Gateway, Runtime, Site Worker, Provider). SWPC / Z2 appear only as the live
deployment targets in the procedure below.

## 1. Existing evidence reused

| #1563 evidence | Reused because | Re-run on `52e19c58a` |
|---|---|---|
| `test_programming_profile_editor.py` (33) + `test_opf_profile_v2.py` | Profile code unchanged since #1563 | 100 passed |
| Mock CD `programming_profile_save_select_execute_restart` (save, reread, RESET_HALT Receipt, stale 409, READ reset 422, Manager restart r2) | Manager / PPU / Mock code unchanged | Mock CD 12/12 PASS |
| Playwright Phase 3 Profile spec (New/Save/Batch body, conflict, PMode no Editor) | `software/web` unchanged since #1563 | 3/3 PASS |
| Playwright EMode/PMode/mode-section/factory/persistence (132) | `software/web` unchanged | not re-run (no Web source delta) |

Delta since #1563: #1564 is AGENTS.md only; #1565 adds F101 qualification data
(L2 45 → 75 in the imported Catalog). The Phase 3 SQLite tests already import
the post-#1565 Catalog, and §2 adds the F101 publish/rollback case explicitly.
No IC Qualification code or data was modified.

## 2. Delta Verification Matrix

### Controller Side

| Item | Evidence | Result |
|---|---|---|
| EMode Create / Save | Playwright Phase 3 spec 1 | PASS (reused) |
| EMode Edit / Duplicate / Delete | **new** Playwright `EMode Edit / Duplicate / Delete, then PMode runs the saved revision` | PASS |
| PMode selects the Profile EMode saved, Batch sends `{profile_id, revision 2, snapshot_sha256}` | same new Playwright test | PASS |
| Controller restart persistence | `test_profile_store_crud…`, REST restart test, Mock CD restart r2 | PASS (reused) |
| SQLite v3 → v4 migration (lazy, additive, reads never migrate) | `test_v3_database_migrates…`; cross-version A2 (`user_version` 4 only after first Profile save) | PASS |
| Backup / Restore | `test_backup_and_restore…`; cross-version A0 `--backup`, B3 `--restore` | PASS |
| Official Publish / Rollback keep User Profiles | `test_official_publish…`; **new** `test_f101_qualification_publish_and_rollback_keep_v4_profiles` (#1565 F101 30 ICPNs L1→L2 on a v4 DB) | PASS |
| Profile revision conflict | store / REST / Batch 409 tests; Playwright conflict | PASS (reused) |
| Old Manager rollback compatibility | cross-version B1–B3, Selector probe (§4) | PASS with constraints (§5) |
| History / Batch Receipt traceability | Receipt `programming_profile`, Cycle History `profile_snapshot_sha256` (Mock CD fleet), soft-delete history | PASS |

### PPU Side

| Item | Evidence | Result |
|---|---|---|
| 8-Site Mock Batch | **new** Mock CD `programming_profile_8site_multi_ppu_frozen_revision`: ppu-a Sites 1–8 | PASS |
| Multi-PPU Mock Batch | same: ppu-a (8) + ppu-b (4), one Batch; also new host tests on 2 fake PPUs | PASS |
| One Profile Snapshot per Batch | Mock CD: 24/24 Cycle records = one snapshot SHA, one Resource Set per PPU | PASS |
| Edit/delete during a running Batch | Mock CD (PUT r2 + DELETE while running, asserted not finished); host retry/stop/unknown tests | PASS |
| Repeat / Retry use the original revision | Mock CD repeat=2; **new** `test_retry_resends_the_frozen_revision_after_the_profile_changed` | PASS |
| SWD clock reaches the Provider Adapter | `test_profile_swd_clock_reaches_the_openocd_adapter_argv` (`adapter speed 2000`); Mock Receipts `provider_settings.reported` | PASS (reused + Mock) |
| Memory Region limit | same test: Job outside Region refused before any Site work | PASS (reused) |
| NO_RESET / RESET_HALT / RESET_RUN | Mock CD: RESET_HALT (r1), NO_RESET (r2), RESET_RUN (12 Sites × 2); Phase 2 host tests | PASS (Mock Route permission only) |
| READ forced NO_RESET | Mock CD READ + RESET_HALT → 422 `read_finalization_denied`; `test_read_never_requests_a_reset` | PASS (reused) |
| Execution Plan / Resource Set / Receipt digest | every Mock CD fleet Receipt: observed Plan == expected Plan, observed snapshot == frozen | PASS |
| SAFE_OFF / STOP_QUEUING / OUTCOME_UNKNOWN / Recovery | **new** `test_stop_queuing_keeps_the_frozen_revision…`, `test_outcome_unknown_and_manager_restart_keep…`, `test_a_restart_during_a_profile_attempt_is_unknown_and_resends_nothing`; Mock CD `safe_off is True` on all 24 Cycles | PASS (Mock SAFE_OFF is not electrical) |
| PPU Runtime version capability rejection / compatibility | cross-version D1, D2, B2, E1 (§4) | PASS fail-closed; see F-2 |

Every path above is the single Managed Lifecycle (Manager Start → Batch → Reservation → Job → Receipt); nothing new was added.

## 3. 8-Site / Multi-PPU Mock results

Mock CD (real Manager `bootstrap_server` + 2 product Mock PPU launchers, loopback):
Batch `0d1cb02a…`, Profile r1 snapshot `b2b60286…`, 12 Sites (ppu-a 8 + ppu-b 4)
× repeat 2 = 24 settled Cycles, all PASS, RESET_RUN SUCCEEDED, reported
`swd_clock_hz` 1 000 000 on every Receipt, one Resource Set `62815e1a…` on both
PPUs. The Profile was edited to r2 and deleted while the Batch ran; the Batch,
its Receipts and Cycle History still name r1; `GET` of the deleted Profile is
404. Raw: [`mock-cd-acceptance.json`](mock-cd-acceptance.json).

## 4. Cross-version experiment (live code versions, isolated)

Controller Side `ce74da9f6` (live SWPC Control Station) and PPU Side
`7db76a20c` (live Z2 Runtime) checked out read-only and run against this branch
on loopback with isolated SQLite / journals. Raw: [`cross-version.json`](cross-version.json).

| Step | Controller | PPU | DB | Result |
|---|---|---|---|---|
| A1 / A2 | new | new | v3 → v4 on first save | PASS / PASS with Profile r1 |
| B1 | **old** | new | v4 | old Manager reads the new Batch journal (Profile Batch) — HTTP 200 |
| B2 | **old** | new | v4 | FAIL `JOB_SUBMISSION_REJECTED_HTTP_400` (PPU requires `execution_intent`; refused at admission, no Site work) |
| Selector probe | **old** | — | v4 | IC Selector `DEVICE_SELECTOR_UNAVAILABLE: unsupported SQLite Catalog schema` (fail-closed); v3 → OK |
| B3 | **old** | new | v3 restored by `--restore` | still FAIL HTTP 400 (version mix, not DB) |
| C1 | **old** | **old** | v3 restored | PASS (full lockstep rollback; reuses the Active Set) |
| D1 | new | **old** | v3 | BLOCKED `execution_plan_denied` after B1–B3 activation; no Job |
| D2 | new + Profile | **old** | v4 | BLOCKED `ADMISSION_RESOURCE_RESERVATION_REQUIRES_ACTIVE_SET` after activation; no Job |
| E1 | new | new (after old ran on the same roots) | v3 | PASS |

## 5. Discovered defects and findings

No product defect was found; **no product code changed**. Findings:

- **F-1 (operational, real hazard): file-copy restore resurrects v4.** The Catalog DB runs in WAL mode; after a Manager stop `catalog.sqlite3-wal/-shm` remain (observed). Copying a v3 backup over the main file left the WAL to replay v4 pages (first run: `user_version` back to 4 with the Profile row). The product `--restore` (SQLite online backup) restored v3 correctly. Procedure §6 mandates `--backup` / `--restore`, never `cp`.
- **F-2 (compatibility): Controller Side and PPU Side must move in lockstep.** Since #1562 the PPU requires `execution_intent` and the Manager requires PPU `execution_capabilities`. Every mixed pair fails closed (B2 FAIL at admission, D1/D2 BLOCKED), never UNKNOWN or a DUT operation. In D1/D2 the new Manager replaced the old PPU's Active Set (B1–B3) before detecting the missing capability; E1 shows it is recoverable. A pre-activation capability check would be a new blocking check → not added (owner rule); listed as an option.
- **F-3 (rollback cost): old Controller cannot read v4.** After the first Profile save an old Manager loses the IC Selector (fail-closed). Rollback = restore the pre-deploy v3 backup, which also discards Profiles **and any Official Catalog publish made after the backup**. Keeping v3 until the first real Profile save keeps rollback free (reads never migrate). Changing the v4 version semantics is a design change for the owner, not made here.
- Test-only: a Phase 4 Playwright step had to select the General tab after Duplicate (the Editor keeps the last tab) — test fix, not a product defect.

## 6. Deployment Readiness (procedure only — nothing executed)

Order: **PPU Side and Controller Side together, PPU first**; no Programming between the two steps (F-2).

Pre-checks
1. Versions: Controller release and PPU Runtime built from the same main SHA (≥ `57f31228b` for Phase 2, ≥ `2aa20be66` for Profiles). Record current: Controller `ce74da9f6218`, Z2 Runtime `0.2.1-7db76a20c648` (rollback targets).
2. No running / OUTCOME_UNKNOWN Batch on any Target (`plasmactl status`, Manager Batch list); reconcile first.
3. Catalog SQLite backup with the **new** release's CLI before the new Manager starts:
   `python -m plasma_web.catalog_sqlite_repository --db $PLASMA_CATALOG_SQLITE_DB --backup <dir>/catalog-pre-ppv2-<date>.sqlite3` (online, WAL-safe, integrity/FK/version-verified, never overwrites). Record `PRAGMA user_version` (expect 3) and the active revision.
4. Active Resource Set: built-in Routes keep their Resource digests (Phase 3), so the PPU's VERIFIED Set is reused; a user Profile Batch activates its own effective Set (normal B1–B3).

Upgrade
5. PPU Side: `plasmactl deploy` (Z2 backend, owns Root Guard + rollback) → `plasmactl verify`.
6. Controller Side: `plasmactl deploy` (local-control-station backend) → `plasmactl verify`. Schema migration is lazy: the DB stays v3 until the first Profile save.
7. Mock smoke (Built-in Mock PPU only): built-in Profile E/P/V Batch on the Mock PPU. **Do not save a smoke Profile into the live DB** unless accepting v4 (F-3); a Profile smoke uses an isolated `PLASMA_CATALOG_SQLITE_DB`.

Rollback
8. Lockstep: PPU Runtime to `7db76a20c648` and Controller to `ce74da9f6218` via the backends' rollback.
9. If `user_version` is 4: stop the Manager, `--restore <pre-deploy backup> --actor <owner>` with the **new** CLI (never `cp`; F-1), check `user_version` 3, then start the old Manager. Profiles saved after deploy (and any Official publish after the backup) are lost; export by `--backup` first if they matter.
10. Re-run the Mock smoke on the old pair (C1 shows PASS with Active Set reuse).

## 7. Physical HIL test matrix (later, separate authorization)

| ID | Scope | Expected |
|---|---|---|
| H1 | Site 2 built-in Profile E/P/V NO_RESET after lockstep deploy | PASS, Resource reused, no `reset run` |
| H2 | User Profile SWD 2 MHz / 5 MHz on Sites 1+2 concurrent | Receipt `adapter_khz`, LA-confirmed SWCLK |
| H3 | Profile Region narrower than Flash; Job outside Region | refused before Site work |
| H4 | RESET_HALT / RESET_RUN — needs owner to permit them on the C8T6 Route first | observed target state recorded |
| H5 | Repeat 10 × 2 Sites with Profile edited/deleted mid-Batch | one revision in all Receipts |
| H6 | Lockstep rollback + `--restore` on SWPC, Site 2 E/P/V | PASS on old pair |

## 8. PASS / FAIL / NOT_RUN

- PASS: all §2 rows; Mock CD 13/13 scenarios; Python full suite 4750 passed.
- FAIL (environment, identical to #1562/#1563): 7 control-station release/installer packaging tests.
- NOT_RUN: physical HIL (§7); full Playwright regression set (no Web source delta); real Control Station / Z2 deployment; electrical SAFE_OFF.
