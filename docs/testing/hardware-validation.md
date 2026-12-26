# Hardware Validation Policy

Status: approved by the Owner on 2026-12-26. It sets how much hardware testing a change needs and what every run must record. It does not authorize a run: deployment and hardware use still need the approval described in [AGENTS.md](../../AGENTS.md).

## Levels

| Level | Workload | Use for |
|---|---|---|
| **L1** | Unit and regression tests, no hardware | Every change |
| **L2** | 20 Batches | Smoke test |
| **L3** | 100 Batches, 180 Jobs | Ordinary product changes and performance work |
| **L4** | 520 Batches, 920 Jobs | Major architecture changes and formal releases |

A change is tested at the highest level that applies to it. The plan of the change names the level.

**Batch count does not replace a targeted test.** A defect in CANCEL, Recovery, thread pool starvation or a similar path needs its own fault injection or multi-Site test, whatever the level. A clean run without errors leaves these paths `NOT EXERCISED`.

## Workloads

| Level | Stage 1 | Stage 2 | Stage 3 |
|---|---|---|---|
| L2 | 20 × Site 1 | | |
| L3 | 20 × Site 1 | 80 × Sites 1 and 2 | |
| L4 | 20 × Site 1 | 100 × Site 1 | 400 × Sites 1 and 2 |

All levels use the same four Bundles, so every run covers both FPGA images, both BIN sizes, Bundle changes with and without an FPGA load, and repeated Bundles.

| Bundle | FPGA image | BIN |
|---|---|---|
| A | FPGA-A | 18,768 B |
| B | FPGA-B | 62,800 B |
| C | FPGA-A | 62,800 B |
| D | FPGA-B | 18,768 B |

The identities are in the [520-Batch baseline](../evidence/hw-validation-520-batch-2026-12-26/README.md#versions-and-environment).

### Fixed orders

The order is part of the workload. Results are compared only between runs with the same order, Sites and starting Bundle.

```text
20 × Site 1, Bundle A active before the first Batch (L2, L3 and L4)
ABCDCBBDDBADACCAABCC

80 × Sites 1 and 2, Bundle C active before the first Batch (L3)
ADCCDBCAACBABBDDAADBDDACBABBCDCCACCBCDABDDBBADCAABDCDDADBBCCACBAACCADABCDCBBDDBA
```

The 80 Batches are the first 80 of the 400 in L4. They hold each Bundle 20 times and all 16 transitions, with 40 FPGA loads, 21 Bundle changes without a load and 19 repeats.
The orders of L4 are in the column `bundle` of [`batches-520.csv`](../evidence/hw-validation-520-batch-2026-12-26/data/batches-520.csv).

Before Stage 1, one Batch on both Sites leaves Bundle A active. Before the first stage with two Sites, the three Batches A, D, C run on both Sites. These four are reported but not counted.

## Procedure

1. Lock one Git SHA for the Controller and the PPU. A change of version, FPGA images, Bundles or system packages during the run makes it a new run.
2. Record the idle windows before and after the deployment as set in [Idle measurement](#idle-measurement), one of the same length after the last stage, and 5 minutes before and after each stage.
3. Run the stages in order with the product's own retry limit: 0 for the 20 Batches, 2 for every later stage.
4. Report each stage before the next one starts.

Reuse the tools, checks and report format of the 520-Batch run. They are in the folder `h/` of its [`raw-evidence.tar.xz`](../evidence/hw-validation-520-batch-2026-12-26/raw-evidence.tar.xz); `gate.py` takes the number of Batches, the Sites, the order and the starting Bundle as arguments. Paths and the version need to be set for the new run.

## Idle measurement

| Test | Before the deployment | After the deployment |
|---|---|---|
| L1 | None | None |
| L2, L3 | 180 s | 180 s |
| L4 | 600 s | 600 s |
| Any test of CPU, RAM, storage or other resource use | 600 s | 600 s |

- Start only when every service has finished starting and the PPU is in a stable `IDLE`. Record the startup time apart; it is not part of the window.
- Both windows use the same length, sampling rate, statistics, tools and conditions: the same number of PPUs and Mock PPUs, open consoles and other load. Name every difference in the report.
- The gates and stop conditions below also apply to the idle windows.

### Background work and the 180 s window

- **Product:** the regular loops of the PPU and the Manager run every few seconds, so 180 s covers them. Expired upload archives are removed at the next upload, not by a timer, so no idle window shows that cleanup. Check this again when a change adds or slows down a loop.
- **Linux:** package, manual page and log rotation timers run hourly to weekly, so neither length covers them. Record `systemctl list-timers` with each window, and repeat a window in which such a job ran; keep the first record.
- **Log storage:** journald writes ordinary messages to disk at most every 5 minutes by default. A 180 s window can miss that write, so use 600 s to compare idle SD card writes.

In the 600 s windows of the 520-Batch run and of the version before it, every 180 s part gave the same RAM within 0.7 MiB. The CPU differed by up to 0.3 percentage points on the Z2 and 0.4 on the Controller. Treat a smaller CPU difference between two 180 s windows as noise.

### Extension

Extend the window, and keep the complete record, when:

- the CPU load has not settled;
- RAM keeps growing;
- SD card I/O is abnormal;
- Receipt cleanup has not finished;
- a background service, the network or STATUS is abnormal.

Extend the other window to the same length, or compare only equal lengths. If the abnormal state continues, the result is not `PASS`; a longer window alone never makes it one. Report the cause, or that it is unknown.

## Acceptance

The gates are the same at every level. **A shorter run does not relax any of them.**

- Every Batch and every Job `PASS`, each Job submitted once, no duplicate Job.
- SAFE_OFF verified, and the readback SHA-256 equal to the firmware, for every Job.
- FPGA identity correct for every Batch; the number of FPGA loads as expected.
- No RECOVERY, no retry, no `BLOCKED`, no `OUTCOME_UNKNOWN`.
- Every Receipt acknowledged and removed; every Reservation released.
- No ext4 error, no out-of-memory event, no service restart, at least 100 MB of RAM available on the PPU.

An error that the product recovered from is counted and the run may continue, but the stage is `NOT PASSED`.

### Stop conditions

| Event | Action |
|---|---|
| SAFE_OFF not proven, FPGA or Job identity mismatch, readback mismatch, duplicate programming | Stop |
| Receipt, Reservation or state cannot be stored or read; ext4 error | Stop |
| A `FAIL` or `BLOCKED` whose cause is not known to be safe | Stop |
| Out of memory, less than 100 MB of RAM available, PPU reboot, changed system packages | Stop |
| Three Batches in a row end in `FAIL` or `BLOCKED` | Stop |
| `OUTCOME_UNKNOWN`, or the product waits for the operator | Pause. Establish the state of the original Job; never program again blindly |
| RECOVERY without a blocked Site | Wait up to 300 s, then stop |

A test script never bypasses a product safety check. An error of the test tool is reported apart from product errors; its first record is kept.

## Required records

- Result of every Job, retries, RECOVERY, SAFE_OFF and readback verification.
- Total Batch Time and Job Programming Time, kept apart; Bundle upload and FPGA load time.
- STATUS latency.
- CPU, RAM and SD card I/O of the Controller and the PPU.
- Logs and Receipts: number, size and growth.
- The idle windows.
- Full Git SHA, raw CSV files and a verified `SHA256SUMS`.

Statistics are the number of samples, average, P50, P95, P99, minimum and maximum, separated by Sites, BIN size and type of Batch. Missing data is `NOT MEASURED` or `BASELINE UNAVAILABLE`, never an estimate. Evidence published in this repository is redacted as in the 520-Batch archive.

## What a clean run can show

| Level | Jobs | Upper limit of the Job error rate, 95% | Upper limit of the Batch error rate, 95% |
|---|---|---|---|
| L2 | 20 | 13.91% | 13.91% |
| L3 | 180 | 1.65% | 2.95% |
| L4 | 920 | 0.33% | 0.57% |

L3 has 80 Batches with two Sites, about one hour. Earlier versions went into RECOVERY at Batch 75 in one run and at Batch 306 in another, so L3 can miss a rare fault that L4 finds. L3 also cannot rule out slow memory or storage growth; a change that may cause it needs L4 or a test made for it.

## Baselines

- **L4:** the [520-Batch run](../evidence/hw-validation-520-batch-2026-12-26/README.md) of `e4c36f0ac`, 2026-12-25 and 2026-12-26.
- **L3:** the same Batches taken from that run, Stage 1 and Batches 1 to 80 of Stage 3. No separate L3 run was made. In that run, the 100 Batches of L4 Stage 2 came between the two parts.

L3 baseline: 100 of 100 Batches and 180 of 180 Jobs passed on the first attempt, with 50 FPGA loads and 75 uploads.

| Metric | Site 1: n | Average | P50 | P95 | Max | Sites 1 and 2: n | Average | P50 | P95 | Max |
|---|---|---|---|---|---|---|---|---|---|---|
| Total Batch Time, all (s) | 20 | 38.47 | 35.87 | 55.94 | 57.51 | 80 | 38.71 | 38.06 | 54.85 | 57.12 |
| Bundle change + FPGA load (s) | 10 | 54.36 | 54.15 | 57.51 | 57.51 | 40 | 52.36 | 52.17 | 54.92 | 57.12 |
| Bundle change only (s) | 4 | 34.30 | 33.57 | 35.87 | 35.87 | 21 | 33.79 | 33.42 | 36.35 | 38.06 |
| Same Bundle (s) | 6 | 14.76 | 14.24 | 17.82 | 17.82 | 19 | 15.42 | 16.14 | 17.78 | 17.78 |
| Job Programming Time, 18,768 B (s) | 9 | 5.66 | 5.69 | 6.21 | 6.21 | 80 | 6.25 | 6.29 | 6.50 | 6.60 |
| Job Programming Time, 62,800 B (s) | 11 | 8.58 | 8.67 | 8.72 | 8.72 | 80 | 9.21 | 9.26 | 9.49 | 9.79 |
| Bundle upload (s) | 14 | 10.98 | 10.70 | 12.54 | 12.54 | 61 | 8.87 | 8.68 | 10.13 | 11.58 |
| FPGA load (s) | 10 | 16.09 | 15.58 | 18.70 | 18.70 | 40 | 15.92 | 15.61 | 16.67 | 17.69 |
| STATUS during Batches (ms) | 157 | 24.3 | 23.1 | 38.2 | 79.4 | 613 | 27.9 | 25.5 | 44.1 | 83.9 |
| Z2 CPU, average per Batch (%) | 20 | 46.36 | 45.78 | 49.61 | 51.15 | 80 | 57.61 | 55.33 | 68.53 | 70.14 |
| Z2 RAM used, average per Batch (MiB) | 20 | 187.6 | 186.5 | 190.4 | 190.5 | 80 | 191.6 | 192.5 | 196.6 | 197.2 |
| Z2 Runtime RSS (MiB) | 20 | 22.4 | 22.3 | 22.7 | 23.5 | 80 | 27.1 | 27.4 | 27.6 | 28.6 |
| Controller CPU, average per Batch (%) | 20 | 1.34 | 1.26 | 1.48 | 2.04 | 80 | 1.25 | 1.24 | 1.38 | 1.48 |
| Controller Manager RSS (MiB) | 20 | 144.3 | 151.2 | 151.7 | 151.7 | 80 | 145.7 | 151.2 | 151.7 | 152.1 |
| SD card written (MiB per Batch) | 20 | 7.86 | 9.43 | 11.79 | 12.17 | 80 | 8.97 | 10.94 | 12.53 | 13.44 |

Percentiles are nearest rank. The values come from `batches-520.csv` and `jobs-920.csv` (`stage` S1, and S3 with `batch` up to 80); STATUS percentiles come from the raw samples.

`e4c36f0ac` uploads the archive at every Bundle change. Versions with the upload reuse of #1928 upload less often, so compare their upload, Batch time and SD writes per type of Batch and report how many uploads were reused.
