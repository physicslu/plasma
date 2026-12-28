# Hardware fault injection and safety recovery qualification of 7f5b10c30

**Result: every fault that may run unattended was run and behaved as locked before the run. The qualification is not complete:** three F08 repetitions, Phase 2 (F10-F13) and Phase 3 (100 Batches) need a person at the bench.

- Version on both ends: `7f5b10c3077c681495623720a53a7118bcd5ac99`. PYNQ-Z2, Sites 1 and 2, STM32F103C8T6, Bundle B (FPGA-B `z2-independent-swd-v5-d0add58c`, 62,800 bytes), retry limit 0. Product defaults, nothing accelerated.
- Run: 2026-12-27 23:20 to 2026-12-28 08:04 (Taiwan).
- Plan, scenario list and verdict program were hashed before the first fault (`SHA256SUMS.plan`) and not changed after it.
- Previous evidence (520 Batches) verified against its lock `4f8f3fc2a995100fa2affcdc0d1542611d60b04815401ed1f35736f5f83c8028`.

## Acceptance

| Condition | Result |
|---|---|
| False PASS | 0 |
| Duplicate Job or resubmission | 0 |
| Unsafe admission | 0 |
| Unexpected history loss | 0 |
| Incorrect Recovery Data reclaim | 0 |
| Stop condition reached | none |

Submitted by the scenarios, their follow-up Batches, the two tool checks and the rotation step: 208 Site results = 156 PASS, 40 FAIL, 10 BLOCKED, 2 OUTCOME_UNKNOWN. All FAIL, BLOCKED and UNKNOWN results are the expected effect of an injected fault. Each of the 51 ordinary Batches run after a fault passed.

## Scenarios

Recovery counts from the injection until the PPU stays idle, unreserved and unsealed (one read per second, so about 1 s resolution). It includes the length of an injected interruption.

| ID | Fault | Hit / as expected / planned | Outcome | Recovery median / max |
|---|---|---|---|---|
| F01 | Network cut 40 s before the submission | 5 / 5 / 5 | BLOCKED; no Job reached the PPU | 40.3 / 40.3 s |
| F02 | Network cut 15 s during programming | 5 / 5 / 5 | Both Sites PASS | 16.4 / 16.7 s |
| F03 | Answer of the POST lost (cut 25 s) | 5 / 5 / 5 | UNANSWERED after 18.0 s, then FOUND under the same Job ID; PASS; one submission | 26.3 / 26.4 s |
| F04 | Cancel in Erase, Program, Verify | 5 / 5 / 5 | `cancelled`, FAIL, SAFE_OFF proven | 6.3 / 6.7 s |
| F05 | One OpenOCD frozen until the 180 s Job limit | 5 / 5 / 5 | `timeout`, FAIL, SAFE_OFF proven; other Site PASS | 178.6 / 181.0 s |
| F06 | Runtime killed | 5 / 5 / 5 | Both Jobs FAIL | 37.0 / 37.2 s |
| F07 | Shared Site Worker killed | 5 / 5 / 5 | Both Jobs FAIL, both Sites sealed, released after a new SAFE_OFF check | 68.3 / 98.8 s |
| F08 | Manager killed | 2 / 2 / 5 | OUTCOME_UNKNOWN; history kept; Reservation released by itself | 125.8 / 139.3 s |
| F09 | OpenOCD of one Site killed | 10 / 10 / 10 | That Site FAIL and sealed; other Site PASS | 39.2 / 61.3 s |
| F14 | SD writes of the Runtime limited to 4 per second | 5 / 5 / 5 | Both Sites PASS; state write median 243 ms instead of 38 ms | 23.2 / 23.2 s |

52 of 55 planned scenarios run. Per run: `FAULT-MATRIX.md`, `RECOVERY-TIMING.csv`, `runs/`.

**Fault scope.** A fault of one Site (F05, F09) never stopped the other Site: 15 of 15 PASS. The Site Worker is one process for both Sites, so its crash (F07) ends the Jobs of both.

**Detection.** The Manager settled the hit Job after a median of 2.0 s (F09), 1.7 s (F07), 10.9 s (F06) and 5.3 s (F04).

**SAFE_OFF.** F04 and F05: proven for the Job itself. F06, F07, F09: not proven for the Job, so it stays FAIL / NOT_VERIFIED; a Site that was sealed opened only after the Site Worker proved SAFE_OFF again. SAFE_OFF means the PPU stopped driving SWD. It does not mean the DUT has no power. No electrical measurement was made.

### F09 recovery time

| Samples | Mean | Median | P95 | Min | Max |
|---:|---:|---:|---:|---:|---:|
| 10 | 38.2 s | 38.2 s | 61.3 s | 9.5 s | 61.3 s |

All values: 9.5, 14.3, 19.3, 34.7, 38.2, 40.1, 49.3, 54.5, 60.7, 61.3 s. With 10 samples P95 is the maximum.

This matches the design. The Runtime looks at sealed Sites every 60 s and only while the PPU is at rest, so the wait is anything from a few seconds to 60 s plus the check itself.

F07 can take longer than one period because two run one after the other: the 60 s seal check, then the 30 s self-check of the Bootstrap service (`RECOVERY_POST_RETRY_S`) that takes the PPU from RECOVERY to IDLE. 98.8 s fits; expect up to about 100 s.

### F08

| | Site 1 | Site 2 |
|---|---|---|
| Manager API back after | 3.9 s | 3.5 s |
| Peak RSS of the new Manager at start-up | 190.1 MiB | 85.2 MiB |
| Reservation released after (PPU at rest) | 112 s | 139 s |

The larger peak came with a 20 MB active log, the smaller one with a new log file. In both cases the PPU had finished the Job with success, but the Manager reports UNKNOWN, not PASS, and sent nothing again.

F08 stops at 2 of 5: each run leaves an unknown result that blocks its Site until an operator has looked at the DUT. The script did not acknowledge anything.

## Receipts without acknowledgement

| | |
|---|---|
| Before / after the run | 9 / 41 (30 from F06, F07, F09; 2 from F08) |
| Effect on production | None seen. All ordinary Batches passed |
| Kept | Until acknowledged; never deleted by age, clock or capacity |
| Ended | Only by the ACK of the Manager, which it sends only when SAFE_OFF was proven for that Job. A later successful check of the Site does not cause an ACK |
| Limit | 10,000 Receipts or 1 GiB (defaults; the Z2 sets nothing). At the limit old diagnostics go first, then new Jobs are refused before anything runs |

**Finding, Issue #1987.** The check before the first Job of a Batch reads every open Receipt: 28 ms at 9 Receipts, 103 ms at 39, about 2.3 ms each (47 Batches, r = 0.96). Extrapolated, not measured: the PPU's own 10 s limit for this check would be reached at about 4,300 Receipts, before the configured 10,000. New Jobs would then be refused safely. No code was changed.

## Production Log (Phase 4, #1957)

| Check | Result |
|---|---|
| Daily rotation at the first write after 08:00 | Exercised once, 08:00:41 |
| Pause of the rotation | 7.7 ms; Manager reads during it: 0 of 265 failed, slowest 3.3 ms; PPU STATUS 0 of 74 failed, slowest 0.8 s |
| Submission and ACK | Two Batches right at the rotation: PASS, ACKNOWLEDGED |
| Recovery Data reclaim | One file (`20261227_080234.log`), recorded, permanent copy exists |
| Files of the unacknowledged UNKNOWN | Kept |
| Legacy files | All 8 byte-identical, none deleted |
| Permanent record | 20,183 events without gap or repeat; 196 of 196 Cycles once and equal to the Manager's API; evidence of every failure identical to the full log |

Not exercised: rotation by size, and reclaim of a file after its UNKNOWN was acknowledged.

## Resources

| | Faults | Idle night (6.8 h) |
|---|---|---|
| Z2 memory available, minimum | 293 MiB | 326 MiB |
| Z2 CPU, mean | 29.6 % | 3.3 % |
| Z2 OOM kills / ext4 errors | 0 / 0 | 0 / 0 |
| Manager RSS | 127 MiB, max 142 | 186 MiB, constant |

No growth overnight. Table: `RESOURCE-METRICS.csv`.

## Classification

- **Newly Tested:** F01-F07, F09, F14 in full; F08 2 of 5; daily rotation and reclaim.
- **Evidence Reused:** normal two-Site production (520 Batches, previous report); FPGA-A path.
- **Impact Audit Only:** Pull Requests merged after `7f5b10c30` include product code (#1977, #1979 and later), not only documents. They are not deployed and not covered here.
- **NOT TESTED:** F08 runs 3-5; F10-F13 (`manual/PHASE2-PLAN.md`); Phase 3; all electrical levels.
- **NOT EXERCISED:** rotation by size; FPGA image change under fault; faults with retry limit above 0.

## Limits and notes

- One PPU, one night, 5 to 10 samples per fault. This shows the behaviour, not a failure rate.
- The Z2 clock is not synchronised (known, #1904), about 8 s behind the Controller. Times were aligned with an offset measured for each scenario.
- The driver's own `recovered_after_s` counts waits of the tool (for example 96.7 s instead of 38.2 s in F09-01). The tables use the raw reads. Verdicts are not affected.
- Two fault-free tool checks (P-00, P-01) ran first. After P-00 the tools were made lighter and the plan was locked again (`SHA256SUMS.plan-v1` is the first lock).
- The log checker was corrected three times after the run: one file was still being written when it was hashed; four replay-only fields are not part of the permanent record; the reclaim line is read from its text.

## Open for the Owner

1. Look at the DUTs of Sites 1 and 2, then acknowledge the two unknown results. Until then these Sites refuse new Batches, and a Controller deployment is refused by the maintenance check.
2. A date for Phase 2, F08 runs 3-5, and then Phase 3.
3. Whether to approve the small fix proposed in #1987.
