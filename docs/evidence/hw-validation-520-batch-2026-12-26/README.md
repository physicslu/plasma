# 520-Batch Hardware Validation Baseline — `e4c36f0ac`

**Date:** 2026-12-25 18:58 to 2026-12-26 02:30 (UTC+8).
**Result:** `PASS`. 520 of 520 Batches and 920 of 920 Jobs passed on the first attempt.
**Version under test:** `e4c36f0ac4c8ce2ac6521edb41eb2fa2b4f4680c` on both the Controller and the Z2, locked for the whole run.
**Authorization:** the Owner approved the deployment, the programming runs and the retry limits 0 / 2 / 2 for the 20 / 100 / 400 Batches.
**Scope:** one PYNQ-Z2, Sites 1 and 2, STM32F103C8T6. #1923 (Mock Start on Demand) was merged later and is not in this version.

All tables: [STATISTICS.md](STATISTICS.md). Original reports in Traditional Chinese: [total](reports/Total-Report.md), [Stage 1](reports/Stage-1-Report.md), [Stage 2](reports/Stage-2-Report.md), [Stage 3](reports/Stage-3-Report.md).

## Acceptance

| Stage | Sites | Retry limit | Batches PASS | Jobs PASS first time | Original gates | Product error rate, 95% upper limit |
|---|---|---|---|---|---|---|
| 1 | 1 | 0 | 20/20 | 20/20 | 19/19 | 0%, 13.91% |
| 2 | 1 | 2 | 100/100 | 100/100 | 19/19 | 0%, 2.95% |
| 3 | 1 and 2 | 2 | 400/400 | 800/800 | 19/19 | 0%, 0.37% |
| **Total** | | | **520/520** | **920/920** | | **0%, 0.33%** (per Batch 0.57%) |

| Check | Result |
|---|---|
| SAFE_OFF verified | 920/920 |
| Readback SHA-256 equals the firmware | 920/920 |
| FPGA loads, observed and expected | 259 and 259 |
| STATUS queries answered during Batches | 3,985/3,985 |
| RECOVERY, BLOCKED, OUTCOME_UNKNOWN | 0, 0, 0 |
| Retries; retry success rate | 0; N/A, NOT EXERCISED |
| Product errors | 0 |
| Test tool errors | 3, see below |
| ext4 errors, out-of-memory events, service restarts, lost log lines | 0, 0, 0, 0 |
| Receipts | every new one acknowledged and removed; 4 old ones from 2026-12-02 remain |

Another 20 Batches (1 check, 16 switching, 3 warm-up; 40 Jobs, all PASS) are not counted in the 520.

## Performance

Stage 3, two Sites, 400 Batches. *Total Batch Time* covers the whole Batch; *Job Programming Time* is what the PPU reports for one Job on one Site.

| Metric | Samples | Average | P50 | P95 | P99 | Min | Max |
|---|---|---|---|---|---|---|---|
| Total Batch Time, all (s) | 400 | 38.27 | 37.28 | 54.51 | 55.29 | 12.74 | 57.12 |
| Total Batch Time, Bundle change + FPGA load (s) | 199 | 52.15 | 52.34 | 54.89 | 56.23 | 49.08 | 57.12 |
| Total Batch Time, Bundle change only (s) | 101 | 33.54 | 33.42 | 36.35 | 37.28 | 30.83 | 38.06 |
| Total Batch Time, same Bundle (s) | 100 | 15.44 | 15.34 | 17.78 | 17.87 | 12.74 | 17.95 |
| Job Programming Time, 18,768 B (s) | 400 | 6.24 | 6.26 | 6.55 | 6.74 | 5.71 | 7.59 |
| Job Programming Time, 62,800 B (s) | 400 | 9.19 | 9.22 | 9.49 | 9.64 | 8.63 | 9.92 |
| Bundle upload (s) | 300 | 8.65 | 8.42 | 9.80 | 10.41 | 7.89 | 11.58 |
| FPGA load (s) | 199 | 15.84 | 15.61 | 16.66 | 17.63 | 15.54 | 17.69 |
| STATUS during Batches (ms) | 3,058 | 28.1 | 25.4 | 45.0 | 54.6 | 18.7 | 83.9 |

### Before and after

Same first 74 two-Site Batches, same Bundle order. The change in percent is relative to the older version.

| Average | 12-23 build | `d47958ac6` | `e4c36f0ac` | vs 12-23 | vs `d47958ac6` |
|---|---|---|---|---|---|
| Total Batch Time (s) | 60.72 | 40.15 | 39.14 | −35.5% | −2.5% |
| Jobs per hour | 111.4 | 166.5 | 170.5 | +53.1% | +2.4% |
| Bundle upload (s) | 13.35 | 8.48 | 8.89 | −33.4% | **+4.8%** |
| FPGA load (s) | 19.76 | 16.04 | 15.91 | −19.5% | −0.8% |
| Z2 CPU (% of all cores) | 63.90 | 56.97 | 54.21 | −15.2% | −4.8% |
| Z2 Runtime CPU (% of one core) | 30.68 | 19.80 | 12.10 | −60.6% | −38.9% |
| Controller Manager RSS (MiB) | 176.1 | 165.4 | 149.2 | −15.3% | −9.8% |

Most of the time gain was already in `d47958ac6`. The versions differ by groups of PRs and the runs were sequential, so no number proves the effect of a single PR.
No baseline has 400 Batches: the 12-23 run stopped at two-Site Batch 306 and the `d47958ac6` run at Batch 75, both in RECOVERY.

## CPU, RAM and storage

| Stage 3 | Average | P95 | Max | Slope per Batch |
|---|---|---|---|---|
| Z2 CPU (%) | 54.5 | 99.5 | 100.0 | |
| Z2 RAM used (MiB) | 189.7 | 212.3 | 222.5 | −0.011 |
| Z2 Runtime RSS (MiB) | 26.2 | 27.6 | 30.0 | −0.003 |
| Controller CPU (%) | 1.4 | 2.5 | 16.8 | |
| Controller Manager RSS (MiB) | 147.5 | 151.6 | 152.2 | −0.008 |
| Controller RAM used, whole host (MiB) | 7,722 | 8,142 | 8,781 | +1.234 |

- **No growth over 400 Batches** in the PLASMA processes, and no slowdown: the average per 50 Batches of the longest Batch type stays between 51.95 and 52.73 s. Runtime RSS rose by 0.050 MiB per Batch in Stage 2 (about 23 to 28 MiB) and then stopped.
- **Whole-host Controller RAM rose** while the Manager did not. Other programs ran on that host; the source is not fully identified.
- **SD writes:** 1.83 MB per Batch with the same Bundle, 10.25 MB with a Bundle change and 12.69 MB with an FPGA load as well. A Bundle change therefore adds about 8.4 MB. The Z2 also writes 1.09 MB per minute when idle; the process is not identified.
- **SD reads per Batch: NOT MEASURED.** Only a stage average exists (5.18 MiB per Batch in Stage 3).
- **Logs:** Z2 1.72 KiB per Batch; Controller production records 38,132 bytes per Batch.

## Known regressions

Compared with `d47958ac6`:

1. **One-Site Batches are slower:** 35.88 to 38.47 s (+7.2%, 20 Batches) and 37.18 to 38.84 s (+4.5%, 77 matching Batches). The time is lost in the Bundle upload: 7.58 to 10.98 s and 7.88 to 10.01 s.
2. **Job state writes are slower:** P50 15.5 to 27.0 ms with two Sites, 15.7 to 37.9 ms with one.
3. **The six PLASMA processes on the Z2 use more RAM:** 89.6 to 122.8 MiB. In the first Stage of `d47958ac6`, with 5 MiB of swap in use, the sum was already 115.0 MiB, so part of the difference is memory that had been swapped out. The rest is not explained.
4. Smaller: Controller production records +6.8% per Batch; Z2 idle CPU 2.33% to 2.62%, and 3.04% after the run.

Items 1 and 2 are consistent with slower SD card writes: the card was already slower while the old version still received the deployment package. The write latency of the card was not measured, so this is an inference.

## Test tool errors and anomalies

Test tool errors, not counted as product errors:

| Event | Effect | Handling |
|---|---|---|
| The check Batch used a relative output path | Stopped before submission; no Job reached the Z2 | Fixed and repeated; the first record is kept |
| Switching Batch 14 read the acknowledgement about 0.4 s too early | The Job passed; the check is recorded as failed and the run stopped | With Owner approval the check waits up to 90 s; the last 2 switching Batches were run again; the first result stays failed |
| Stage 2 was started without the `pre` option | No idle window directly before Stage 2 | The idle window after Stage 1 is used instead |

Other observations; every Batch below passed:

- **Batch 170 of Stage 3:** Jobs took 7.59 and 7.05 s instead of about 6.2 s. Verify took 1.39 and 1.28 s instead of 0.89 s; the rest of the delay is outside erase, program and verify. This updates the original report, which had not located any of it.
- **FPGA loads above 17.5 s** (usually about 15.6 s): Stage 1 Batches 18 and 19, Stage 2 Batch 57, Stage 3 Batches 5 and 88.
- **Other load on the Controller** in Stage 3 around Batches 99–103, 180, 327 and 362. The data is kept.
- **SD writes of 17.65 MiB in Stage 3 Batch 377**, usually about 12.1 MiB. Cause not identified.
- **One time synchronisation warning per Batch** (`UNTRUSTED_SOURCE`, `LEAP_NOT_NORMAL`), see #1904.
- **Root partition:** about 67 MB more in use after Stage 3; PLASMA logs explain 0.7 MB.

## Not verified

- **Retry, Recovery and Site isolation: NOT EXERCISED.** No error occurred and none was injected.
- **STATUS timeouts are not proven fixed.** Both older versions stopped once in RECOVERY. Zero in this run fits an improvement, but the sample is too small to prove it.
- Real power loss, the Site recovery of #1915, runs of several days, more than one PPU, more than two Sites and other ICs.
- NOT MEASURED: SD reads per Batch, fsync count and latency, Receipt scans, Z2 file descriptors.
- BASELINE UNAVAILABLE: STATUS latency during programming for both older versions; SD and log counters for the 12-23 build.
- The extra load of the read-only samplers was not measured separately for Stage 2.

## Open issues

This archive closes nothing. Related and still open: #1833 (no memory growth seen here, but in a different environment), #1870, #1902, #1903, #1904, #1918.
Six findings of the audit before deployment also remain. None was triggered, and none was fixed:

| | Finding |
|---|---|
| F1 | One blocked Site puts the whole PPU into RECOVERY |
| F2 | `OUTCOME_UNKNOWN` needs a person to unlock it |
| F3 | A single 5 s Bootstrap timeout leads to RECOVERY without a second query |
| F4 | `BLOCKED` is not retried, even if no hardware was touched |
| F5 | Batch retry has no backoff |
| F6 | If the PPU refuses a Job before touching hardware, the Batch waits for the operator |

## Versions and environment

| Item | Value |
|---|---|
| Controller and Z2 Runtime | `e4c36f0ac4c8ce2ac6521edb41eb2fa2b4f4680c`, product version 0.2.1 |
| Z2 package | SHA-256 `2114664486957d8e2056af5befa5849f0660e8e51e47b0ce4ac88d717b14ea78`, 18,604,332 B |
| Before-1 (12-23 build) | Z2 `cbfd8cbeb`, Controller `f93afe397` |
| Before-2 | `d47958ac6` on both |
| Z2 | PYNQ-Z2, 2 cores, 492 MiB RAM, SD card with ext4; Python 3.12.13; OpenOCD `0.12.0+dev-5088db4c9154-a6f5c8d07442abea`; driver ABI `plasma_swd` 5 |
| Controller | Intel Core i5-10500, 12 threads, 32 GB RAM, Ubuntu 22.04, kernel 6.8.0-138; also runs 8 Mock PPUs in the same fleet |
| FPGA-A | `z2-swd-opp-v1-cd216fca3509`, BIN SHA-256 `c48624ec4eaa45efb8ea508d9a93d6481bbe7bddbf0e1a5d9d790d3e33ba60e0` |
| FPGA-B | `z2-independent-swd-v5-d0add58c`, BIN SHA-256 `0d99ecafcb570c39217aa39723ccfcf593ae2021158599085a01436665374bc7` |
| Operations | Erase, Program, Verify, Readback; Completion Policy `NO_RESET` |

| Bundle | FPGA | BIN | Bundle SHA-256 |
|---|---|---|---|
| A | FPGA-A | 18,768 B | `72eb21d88c8733fc8c8d13f23224d826775ef6c6b8a56d20ebc026750f30fa74` |
| B | FPGA-B | 62,800 B | `0a92822c33116588753acf0ddd4d4e7c2a2bf25543f57b99684e89486d9f9abd` |
| C | FPGA-A | 62,800 B | `75cdce6da8b38efc108d35830e15c99688c6892f7f2a2230db73ca413dddc33e` |
| D | FPGA-B | 18,768 B | `79f50adb82c78ecc46878248a46e6296e9b09a318e4a895a8157c77103eabaf8` |

BIN SHA-256: 18,768 B `8d3ffb02b80f779758829ff5c3727f5ade466652806d9124fa17c39fc48d841d`, 62,800 B `e691ab23b835bfe0b4ec5e2ae6f8ddb913d84be502c4065e985c5ad2ba72682c`.

## Evidence

| File | Content |
|---|---|
| `data/batches-520.csv` | One row per Batch: times, upload, FPGA load, STATUS, CPU and RAM of both sides, SD writes |
| `data/jobs-920.csv` | One row per Job and Site: outcome, SAFE_OFF, readback, programming, erase, program and verify time |
| `STATISTICS.md` | Every statistic, generated from the archive |
| `make_statistics.py` | The calculation; `--check` compares its result with the committed files |
| `raw-evidence.tar.xz` | 4,157 files: every submission, result, journal, status and check of all 520 Batches, the samples, logs, test tools, idle windows and the CSV files of both older versions |
| `SHA256SUMS` | Hashes of this folder |

```bash
sha256sum -c SHA256SUMS
mkdir raw && tar -xJf raw-evidence.tar.xz -C raw
(cd raw && sha256sum -c --quiet RAW-SHA256SUMS)
python3 make_statistics.py raw --check
```

**The archive is a redacted copy.** The repository is public, so the PPU address, account name, home and project paths and one-time authorization hashes were replaced (`PPU_ADDRESS`, `$HOME`, `$PROJECT`, `$SCRATCH`, `operator`, `REDACTED`). No measurement was changed.
The raw archive also holds `ORIGINAL-SHA256SUMS` and `BASELINE-ORIGINAL-SHA256SUMS`, the hashes of the unredacted originals: 2,417 files of this run are byte-identical and 1,684 were redacted.
Another 62 files, mainly environment snapshots and deployment logs, stay in the local evidence store. `HELD-BACK.txt` lists them, and `ORIGINAL-SHA256SUMS` has their hashes. The reports in `reports/` cite paths inside the archive.

SHA-256 of the original manifest after each report version:

| Report version | SHA-256 of `SHA256SUMS` |
|---|---|
| First total report | `b5c1cbe8146863b20fcacabcbd85fdb870c1387f116c830c9d10e27881089f1d` |
| With the programming time of every Batch | `991ff12ed755ad1e46ab2515638d02878000e3a544f8464ac87c4636abc5e3ac` |
| With the STATUS latency of every Batch | `2def1159d1ca0f69340d848216db0fe400d64f2e44c49bb8ce02f6fb37386b7f` |
| With the CPU and RAM of every Batch, current | `a8ed9c8f879d3a6b5f39ead952c8a64ae62ba3bca5e423d6f5f1872cc4338af4` |
