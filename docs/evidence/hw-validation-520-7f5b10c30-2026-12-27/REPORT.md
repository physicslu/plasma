# PLASMA — Reliability Final Qualification: `7f5b10c30`

2026-12-27, 15:43 – 22:49 (Taiwan). Controller (SWPC) and PPU (Z2) both ran `7f5b10c3077c681495623720a53a7118bcd5ac99` from 16:04 to the end.

## 1. Verdict

**Formal gate (#1931 / #1929 rules, unchanged): PASS.** 520 of 520 Batches and 920 of 920 Jobs passed on the first attempt.

| Stage | Batches | Jobs PASS at first attempt | Gate lines | Retries | RECOVERY |
|---|---|---|---|---|---|
| 1: Site 1, retry limit 0 | 20 / 20 | 20 / 20 | 19 / 19 | 0 | 0 |
| 2: Site 1, retry limit 2 | 100 / 100 | 100 / 100 | 19 / 19 | 0 | 0 |
| 3: Sites 1 and 2, retry limit 2 | 400 / 400 | 800 / 800 | 19 / 19 | 0 | 0 |
| **Total** | **520 / 520** | **920 / 920** | | **0** | **0** |

Five more Batches (short tests T1 and T4, three before Stage 3; 10 Jobs) also passed. They are not counted.

### Rates

| Rate | Result | Samples | 95 % limit of the true error rate |
|---|---|---|---|
| First-attempt success | 100 % (920) | 920 Site programmings | 0.40 % |
| Final success | 100 % (920) | 920 Site programmings | 0.40 % |
| Product error | 0 % (0) | 920 Site programmings | 0.40 % |
| Batch error | 0 % (0) | 520 Batches | 0.71 % |
| Retry / Recovery success | NOT EXERCISED | 0 | - |
| STATUS failure (no HTTP 200) | 0 % (0) | 4,493 reads, idle windows of the stages included | 0.08 % |

The limit is the upper end of the two-sided 95 % Clopper-Pearson interval. Zero failures do not show that the rate is zero. "Site programming" is one Site in one Batch.

### Not shown by this run

- Retry, automatic safety recovery (#1956), cancel, timeout, lost answer of a Job submission, power loss, PPU or Manager restart during programming: **NOT EXERCISED**. They need the separate fault tests.
- Rotation and reclaim of the log during the run: **NOT EXERCISED**. No rotation came due (next one at the first write after 08:00 on 2026-12-28; 16.9 MB of 64 MiB used). Shown only on a copy, section 6.
- More than about 5 hours in one stage, more than one PPU, other ICs.

## 2. Deployment

| Step | Result |
|---|---|
| Controller, 16:01:26 | `plasmactl deploy`, 69.5 s, `verify` PASS |
| Z2, 16:02:49 | `plasmactl ppu update`, 123.7 s, state `succeeded`, POST PASS |
| Kit | SHA-256 `cc6988125a3220e60b4080cbdbb2213f0dbf3f8eff2ccbc572f812774a901398` |
| Read back on the Z2 | 52 of 52 release files equal the kit; the resident Bootstrap file has the hash of the kit |
| Kept | 8 log files, configuration, 9 old Receipts (23 files) byte-identical, also after the run |
| Backups | `$PROJECT/backup/{controller,z2}-2e0798eb3-pre-7f5b10c30-20261227`, mode 0700, hold credentials, not part of this evidence. `/etc/plasma` of the Z2 needs root and was not copied |

Short tests of #1976:

| Test | Result |
|---|---|
| `restart` while two Jobs ran | Refused, Manager kept its process, Batch PASS |
| `deploy` while two Jobs ran | Refused, both services kept their processes, Batch PASS |
| `restart` + `verify` with nothing running | PASS |

A refused `restart` stops the Console for the last check and starts it again (design of #1976), although the message says "nothing was changed". Wording only; recorded, not changed.

## 3. Performance

Full tables with P50, P95, P99, minimum and maximum: `COMPARISON.md`. Per Batch: `S*/per-batch-resources.csv`. Per Job: `S*/jobs.csv`, `write-state-latency.csv`.

Stage 3, 400 Batches on both Sites, and the equal first 80 Batches of the L3 run (#1953):

| Mean | #1929, 400 | New, 400 | Change | #1953, 80 | New, 80 | Change |
|---|---|---|---|---|---|---|
| Total Batch Time (s) | 38.27 | 36.20 | -5.4 % | 36.69 | 36.37 | -0.9 % |
| Job, Site 1 (ms) | 7,733 | 7,660 | -0.9 % | 7,756 | 7,660 | -1.2 % |
| Job, Site 2 (ms) | 7,690 | 7,613 | -1.0 % | 7,714 | 7,598 | -1.5 % |
| Bundle upload (s) | 8.65 | 5.57 | -35.5 % | 5.59 | 5.62 | +0.5 % |
| FPGA load (s) | 15.84 | 15.84 | 0.0 % | 16.19 | 15.83 | -2.2 % |
| STATUS, mean / P95 / max (ms) | 28.1 / 45.0 / 83.9 | 28.3 / 45.4 / 115.0 | +0.6 % (mean) | 28.0 / 46.0 / 65.0 | 28.2 / 44.1 / 76.4 | +0.7 % (mean) |
| Z2 CPU (%) | 57.9 | 58.9 | +1.8 % | 58.4 | 59.1 | +1.3 % |
| Z2 RAM used (MiB) | 189.5 | 186.0 | -1.8 % | 186.1 | 189.0 | +1.6 % |
| Runtime RSS (MiB) | 26.1 | 24.5 | -6.2 % | 23.7 | 25.3 | +6.8 % |
| Manager RSS (MiB) | 142.8 | 126.5 | -11.5 % | 130.6 | 125.6 | -3.9 % |
| Controller CPU (%) | 1.44 | 1.22 | -14.9 % | 1.35 | 1.16 | -13.9 % |
| Production Log per Batch (KiB) | 37.2 | 34.8 | -6.6 % | 37.3 | 34.8 | -6.6 % |

| Total Batch Time, mean (s) | #1929 | New | Change |
|---|---|---|---|
| Stage 1, 20 Batches | 38.47 | 35.30 | -8.2 % |
| Stage 2, 100 Batches | 38.78 | 35.60 | -8.2 % |
| Stage 3, 400 Batches | 38.27 | 36.20 | -5.4 % |

Pace: 92 to 93 Jobs per hour on one Site, 182 on two. Full uploads 23, reused 367 in the 520 Batches; every reuse was within the 1 h limit of the product (`reuse.txt`). FPGA loads 259, all as expected.

### SD card

| Per Batch, mean | Stage 1 old / new | Stage 2 old / new | Stage 3 old / new |
|---|---|---|---|
| Write I/Os | 502 / 327 | 522 / 333 | 556 / 357 |
| Written (MiB) | 7.86 / 3.61 | 8.35 / 3.39 | 8.93 / 3.83 |
| Time per write (ms) | 67.1 / 55.1 | 58.1 / 70.9 | 39.5 / 57.9 |
| Read I/Os (stage average) | 48 / 83 | 68 / 68 | 98 / 26 |
| Read (MiB, stage average) | 3.10 / 4.69 | 3.59 / 4.34 | 5.17 / 1.28 |

"Old" is #1929. Reads per Batch were not recorded there; its stage average comes from the 20 s counters, and both columns use that method. New per-Batch read values are in `COMPARISON.md`.

Job state write, 920 Jobs: mean 65.9 ms, P50 46.1, P95 150.3, P99 362.6, **max 1,471.9 ms**; 7 over 500 ms, 2 over 1,000 ms (Stage 2 Batch 82, Stage 3 Batch 345 Site 2). All seven Jobs passed.

| Stage 3 | #1929 | New |
|---|---|---|
| Mean / P95 / P99 (ms) | 44.5 / 127.8 / 258.9 | 64.8 / 149.5 / 305.9 |
| Max (ms) | 526.2 | 1,471.9 |

**This is worse than #1929** and equal to #1953 on the same 80 Batches (59.6 against 59.7 ms). The change came with `2e0798eb3` or before, or from the card; the cause is UNCONFIRMED. It did not lengthen the Jobs. A slow card is the known risk behind the lost answer of a Job submission (#1918).

### Growth

| Per 100 Batches in Stage 3 | #1929 | New |
|---|---|---|
| Runtime RSS (MiB) | -0.34 | -0.04 |
| Manager RSS (MiB) | -1.41 | +0.29 |
| Z2 RAM used (MiB) | -1.21 | -0.91 |
| Total Batch Time (s) | -0.16 | -0.11 |

The Runtime grew from 20.3 to 24.3 MiB in Stage 2 (#1929: about the same slope, +5.0 per 100) and stayed at 24 to 26 MiB in all 400 Batches of Stage 3. The Manager stayed at 125.7 to 126.7 MiB. No sign of a leak in this length.

### Idle, 600 s each

| | Before (`2e0798eb3`) | After the deployment | After the 520 Batches |
|---|---|---|---|
| Z2 CPU (%) | 2.66 | 2.64 | 2.56 |
| Z2 RAM used (MiB) | 171.8 | 149.8 | 170.2 |
| Runtime / Bootstrap RSS (MiB) | 23.3 / 39.7 | 21.2 / 25.3 | 24.9 / 35.0 |
| SD writes | 1,715 I/Os, 9.98 MiB, 51.9 ms | 1,684 I/Os, 9.95 MiB, 46.8 ms | 1,804 I/Os, 10.76 MiB, 50.2 ms |
| SD reads | 0 | 125 I/Os, 3.55 MiB, 6.5 ms | 146 I/Os, 5.77 MiB, 3.5 ms |
| Controller CPU (%) | 1.29 | 1.20 | 1.05 |
| Manager RSS (MiB) | 140.5 | 84.1 (just started) | 126.6 |
| STATUS P50 / P95 / max (ms), 121 reads | 20.3 / 25.4 / 38.1 | 16.4 / 21.0 / 35.1 | 20.6 / 24.8 / 49.8 |

Idle SD reads were 0 before and are not 0 afterwards; cause UNCONFIRMED.

### Limits of the comparison

- #1929 had eight idle Mock PPUs on the Controller (9 PPUs); this run and #1953 had none. The Controller CPU and RAM, the Manager RSS and the log are therefore only partly comparable with #1929.
- #1929 sent every Bundle in full. The upload reuse (#1928) came later and explains the shorter Batches; Batches without an upload took the same time (15.44 / 15.66 s).
- #1953 has no stage of 100 Batches on one Site and only 80 on two.
- Reuse leaves other writes on the card, so the time per write is not the same quantity in both runs.
- The Z2 clock is not synchronised (#1904, known); times of the two sides are aligned by the measured offset.
- Two Ubuntu timers ran on the Z2 during Stage 3 (`ua-timer` 18:43, `motd-news` 20:08).
- The Controller is also a workstation; no other session used it for tests.

## 4. Safety and integrity

- SAFE_OFF verified and readback equal to the firmware for 920 of 920 Jobs. FPGA identity right in every Batch.
- Every Job submitted once; 920 of 920 submissions answered (`S*/submits.csv`).
- No blocked Site, no `OUTCOME_UNKNOWN`, no `BLOCKED`, no service restart, no reboot, no out-of-memory event, ext4 errors 0, system packages unchanged.
- One late acknowledgement: Stage 3 Batch 87, both Jobs, 0.5 s, then ACKNOWLEDGED. Allowed by the Owner's rule of 2026-12-25 (90 s); #1929 had none. At that moment the card needed about 169 ms per write.
- 876 receipt folders ended in Stage 3 for 800 Jobs: the other 76 are the product's short-lived `.pruned-job-…` names; #1929 shows them too.

## 5. Permanent record (#1957)

`history_check.py` on the copied record (`history-check.txt`): **PASS**, all 9 checks. 930 Cycles (520 Batches plus the five others), each exactly once, with outcome, Job ID, SAFE_OFF, readback and image hash equal to the Manager's API; 17,266 events without a gap; the 8 older log files byte-identical. Older results are unchanged: 2,324 PASS, 3 FAIL, and the two acknowledged unknown results stay.

Size: 7.8 KiB per Batch on two Sites, 4.6 on one. The full log takes 34.8 and 19.6. Total now 4.6 MB and 62 MB.

## 6. Log rotation, tested on a copy only

The candidate's own log program wrote the recorded L3 events again while its clock passed four UTC midnights (`h/offline/midnight-result.txt`). Pause at a rotation 5 to 17 ms on SWPC; the product removed 3 files; the test's mirror kept the full evidence of all 188 Jobs. This is not a hardware result.

## 7. Errors of the test tools

No product error among them. First records are kept.

1. Offline test before the approval: 3 refused SSH logins to the Z2, no command ran. Fixed.
2. A wait looked for the wrong word; about 5 minutes lost before the deployment.
3. `short.sh` reported PROTECTION FAILED because the Console had a new process. That is the design of #1976 (`T2/NOTE.md`). `deploy` was then tested in T4.
4. While I tested a helper, the line that starts T1 ran again. `go.sh` refused, nothing was sent; `T1.log` was overwritten, the records in `T1/` are intact.
5. `history_check.py` counted Cycles of an older file as new. Found by the midnight test and fixed before the run.

## 8. Newly tested, reused, not tested

| Class | Items |
|---|---|
| Newly tested | Deployment of both ends, refusal of `restart` and `deploy`, 520 Batches, permanent record of 930 Cycles, SD reads per Batch |
| Evidence reused | Baselines #1929 and #1953; Mock acceptance of #1956 (128 mixed faults, 512 Batches) |
| Impact audit only | OpenOCD engine, Python and system packages (byte-identical to the version before) |
| Not tested | Everything in "Not shown by this run" |
