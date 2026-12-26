# L3 Hardware Validation of `daa002aa4` (#1928 Bundle upload reuse)

**Date:** 2026-12-26 (UTC+8).

| Question | Verdict |
|---|---|
| Does #1928 work? | **PASS.** Reuse and the new upload after one hour were correct in every case |
| Did `daa002aa4` pass L3? | **NOT PASSED.** 83 of 100 Batches were run; 2 of them ended with a product error |

**Version under test:** `daa002aa4dc21e413931ec0e50ba6f27ad9820db` on the Controller and the Z2. **Compared with:** `e4c36f0ac4c8ce2ac6521edb41eb2fa2b4f4680c`, the [520-Batch baseline](../hw-validation-520-batch-2026-12-26/README.md), same Bundle order and Sites.
**Authorization:** the Owner approved the deployment, the L3 run, the acknowledgement of Batch 30, and the end of the run after 83 Batches.
**Scope:** one PYNQ-Z2, Sites 1 and 2, STM32F103C8T6.

Tables: [STATISTICS.md](STATISTICS.md). Full report with every Batch, in Traditional Chinese: [Validation-Report.md](reports/Validation-Report.md).

## L3 acceptance

| Stage | Planned | PASS | Unknown | Blocked | Not run | Gates | Verdict |
|---|---|---|---|---|---|---|---|
| 1: one Site | 20 | 20 | 0 | 0 | 0 | 19/19 | PASS |
| 2: two Sites | 80 | 61 | 1 | 1 | 17 | 12/19 | NOT PASSED |
| **Total** | **100** | **81** | **1** | **1** | **17** | | **NOT PASSED** |

- First-attempt pass rate: 142 of 144 submitted Jobs (98.61%).
- Product error rate: 1.39% per Job (95% upper limit 4.31%), 2.41% per Batch (7.39%).
- All 142 PASS Jobs: SAFE_OFF verified and readback equal to the firmware.
- Automatic retries: 0. Retry success rate: NOT EXERCISED.
- One warm-up and three preparation Batches also passed and are not counted.

### Product errors

1. **Batch 30, `OUTCOME_UNKNOWN` (#1918).** While `apt-daily` ran on the Z2, the SD card was saturated. The state writes of both Jobs took 16.7 s and 18.4 s; the Controller waited 18 s for the answer to its Job submission ([corrected](CORRECTIONS.md), first written as 10 s). On the PPU both Jobs ended `success`, with readback equal and SAFE_OFF verified. **The outcome is not changed to PASS**, and no Job was sent again. The times match closely, but the cause was not reproduced on purpose.
2. **Batch 63, `BLOCKED` (#1942).** After 64 newer Runs the Manager had lost the acknowledgement of Batch 30 and refused the PPU. No Job was submitted. The same root cause blocks Controller deployments (#1943). `e4c36f0ac` has the same code; #1928 did not cause it.

## #1928 function

| Check, warm-up to Batch 63 (87 Batches) | Result |
|---|---|
| Uploaded | 8 times, 34.1 MB |
| Reused | 58 times |
| No Bundle change | 21 |
| New upload after more than one hour | 4 of 4 Bundles |
| Wrong decision | 0 |

Not tested: reuse after a Z2 restart, a damaged upload, full storage, several Controllers.

## Performance

Stage 2 leaves out Batches 30 and 63 on both sides (61 Batches, 122 Jobs).

| Average | Stage 1 old | new | Change | Stage 2 old | new | Change |
|---|---|---|---|---|---|---|
| Total Batch Time (s) | 38.47 | 35.33 | **−8.1%** | 38.24 | 36.07 | **−5.7%** |
| Bundle change + FPGA load (s) | 54.36 | 49.86 | −8.3% | 52.59 | 49.95 | −5.0% |
| Bundle change only (s) | 34.30 | 29.39 | −14.3% | 33.83 | 30.29 | −10.5% |
| Same Bundle (s) | 14.76 | 15.09 | +2.2% | 15.51 | 15.79 | +1.8% |
| Upload step (s) | 10.98 | 6.26 | **−43.0%** | 8.96 | 5.71 | **−36.3%** |
| FPGA load (s) | 16.09 | 15.81 | −1.8% | 16.00 | 16.13 | +0.8% |
| SD writes per Batch (MiB) | 7.86 | 4.35 | **−44.7%** | 8.88 | 4.39 | **−50.6%** |
| STATUS (ms) | 24.3 | 24.5 | +0.7% | 28.4 | 27.2 | −4.1% |

Job Programming Time did not change noticeably. Batches with the same Bundle cannot use #1928 and did not become faster, as expected.

## Known regressions and anomalies

- **SD writes take longer:** 40.2 to 68.6 ms per write in Stage 2. Two more state writes took over 1 s (Batches 13 and 41). Cause not confirmed; #1918 stays open.
- **Controller Manager memory is higher:** about 199 MiB, 146 MiB in the baseline. It did not grow during the run. Cause not confirmed.
- **Z2 Runtime memory rose slowly** in Stage 2, from 20.2 to 23.2 MiB. It is below the baseline average of 27.4 MiB, but 63 Batches are too few to exclude growth.
- **Controller CPU and whole-host RAM cannot be compared:** the Mock PPUs are now off (#1923), and other work ran on that computer in Stage 1 Batch 14 and Stage 2 Batches 6, 7, 21, 31 to 37 and 45 to 49.
- **Different start conditions:** the baseline had run 19 Batches before Stage 1, this run one. A 10-minute pause at Batch 30 made some uploads expire earlier.
- **Real uploads took 11.11 s on average** in Stage 2, longer than before, but there were only four.

## Test tool corrections

`gate.py` stopped on Jobs without a Receipt. It was fixed and the gates were computed again offline. **No gate was relaxed.** `compare.py` can now leave out Batches. The first versions and output are kept in the archive: `h/gate-as-run.py`, `h/compare-as-run.py`, `R2/gate-as-run.txt`.

## Not verified

- Retry, Site isolation and RECOVERY: NOT EXERCISED.
- STATUS timeouts are not proven fixed, although no query failed.
- NOT MEASURED: SD reads per Batch, fsync count, growth of the system journal per Batch.
- Power loss, more than one PPU, more than two Sites, other ICs.

## Open issues

This archive closes nothing. #1942 and #1943 (P1) and #1939 have Gate 1 plans that wait for the Owner; #1918 stays open. The complete L3 run of 100 Batches must be repeated after the fixes are deployed.

## Evidence

| File | Content |
|---|---|
| `data/batches-R1.csv`, `data/batches-R2.csv` | One row per Batch, new and old: times, upload, FPGA load, STATUS, SD writes, CPU, RAM, log growth |
| `data/jobs.csv` | One row per Job and Site |
| `STATISTICS.md`, `make_statistics.py` | Every statistic and its calculation |
| `raw-evidence.tar.xz` | 835 files: submissions, results, samples, logs, idle windows, test tools and the offline reproduction of #1942 and #1943 |
| `CORRECTIONS.md`, `original/` | What was corrected after the merge, and the first version of each file |
| `SHA256SUMS` | Hashes of this folder |

Z2 package: SHA-256 `2e5a80eff7277c41ea757338c936c678c0d30c46031802116961da993161a834`.

```bash
sha256sum -c SHA256SUMS
mkdir raw old && tar -xJf raw-evidence.tar.xz -C raw
tar -xJf ../hw-validation-520-batch-2026-12-26/raw-evidence.tar.xz -C old
(cd raw && sha256sum -c --quiet RAW-SHA256SUMS)
python3 make_statistics.py raw old --check
```

**The archive is a redacted copy.** The repository is public, so the PPU address, account name, local paths and one-time authorization hashes were replaced. No measurement was changed. 541 files are byte-identical to the originals. Another 71 files (environment snapshots, deployment logs, packages) stay in the local evidence store; `HELD-BACK.txt` lists them and `ORIGINAL-SHA256SUMS` has the hashes of all originals. SHA-256 of the original manifest: `01e7bdede3ddfd1882ca5b6b9a26acf7442d6b067f009f8c48ab15a860e302cb`.
