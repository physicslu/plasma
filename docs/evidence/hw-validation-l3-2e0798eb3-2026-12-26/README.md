# L3 Hardware Validation of `2e0798eb3`

**Date:** 2026-12-26 (UTC+8).

| Question | Verdict |
|---|---|
| Did `2e0798eb3` pass L3? | **PASS.** 100 of 100 Batches and 180 of 180 Jobs passed at the first attempt |
| #1945 (#1942, #1943) | **Confirmed on hardware.** The PPU accepted programming again and the Controller could be deployed |
| #1946 (#1939) | **Confirmed on hardware.** Both APT timers are off. Not checked after a reboot |
| #1948 (#1918) | **NOT EXERCISED.** No Job submission timed out, so the lookup by Job ID has only offline tests |

**Version under test:** `2e0798eb318cbadbca5cec3017b0f6beda6e99ac` on the Controller and the Z2.
**Compared with:** [`daa002aa4`](../hw-validation-l3-daa002aa4-2026-12-26/README.md) (L3, NOT PASSED, 83 Batches) and [`e4c36f0ac`](../hw-validation-520-batch-2026-12-26/README.md) (520-Batch baseline). Same Bundles, firmware, order and Sites.
**Authorization:** the Owner approved the merges, the deployment and the complete L3 run.
**Scope:** one PYNQ-Z2, Sites 1 and 2, STM32F103C8T6.

Tables: [STATISTICS.md](STATISTICS.md). Full report with every Batch, in Traditional Chinese: [Total-Report.md](reports/Total-Report.md).

## Integration and deployment

| PR | Merge commit |
|---|---|
| #1945 | `48a210af318908fb10ac9c7b87f6eef1c67953cf` |
| #1946 | `b83687b508b606b48d76e40c99d926c69579b95e` |
| #1947 | `1ed312450903e0cac49399f269906339f18723bf` |
| #1948 | `2e0798eb318cbadbca5cec3017b0f6beda6e99ac` |

- Controller: 63.5 s. Z2: 109.7 s, unavailable for about 8 s. Official preflight, Installer and Bootstrap; no check was bypassed and the production log was not edited.
- Batch 30 of the earlier run is still recorded as `OUTCOME_UNKNOWN`. Its two Receipts on the Z2 are unchanged.
- Z2 package, built by the release workflow from the same commit: SHA-256 `e585c999d47f81bf807fc5377eb184a8bd4fbaca81cdf8627c8d26f09aa24ff8`.

## L3 acceptance

| Stage | Planned | PASS | Not PASS | Gates | Verdict |
|---|---|---|---|---|---|
| 1: one Site | 20 | 20 | 0 | 19/19 | PASS |
| 2: two Sites | 80 | 80 | 0 | 19/19 | PASS |
| **Total** | **100** | **100** | **0** | | **PASS** |

- Product errors: 0 of 180 Jobs (95% upper limit 1.65%), 0 of 100 Batches (2.95%).
- SAFE_OFF verified and readback equal to the firmware: 180 of 180.
- FPGA loads: 50, all with the correct image. STATUS queries failed: 0 of 733.
- Job submissions without an answer: 0. Jobs sent more than once: 0. Retries: 0.
- One warm-up and three preparation Batches also passed and are not counted.

## Performance

| Average | Stage 1 daa (20) | new | Change | Stage 2 daa (61) | new | Change | Stage 2 e4c (80) | new | Change |
|---|---|---|---|---|---|---|---|---|---|
| Total Batch Time (s) | 35.33 | 35.63 | +0.8% | 36.07 | 35.90 | −0.5% | 38.71 | 36.69 | **−5.2%** |
| FPGA load (s) | 15.81 | 16.10 | +1.9% | 16.20 | 16.14 | −0.4% | 15.92 | 16.19 | +1.7% |
| STATUS (ms) | 24.5 | 24.7 | +1.0% | 27.2 | 27.9 | +2.4% | 27.9 | 28.0 | +0.1% |
| SD writes (MiB) | 4.35 | 4.25 | −2.1% | 4.39 | 4.01 | −8.7% | 8.97 | 4.27 | **−52.4%** |
| SD time per write (ms) | 65.3 | 51.3 | −21.5% | 68.6 | 65.7 | −4.3% | 40.1 | 71.3 | **+77.6%** |
| Z2 RAM (MiB) | 181.1 | 186.2 | +2.8% | 182.9 | 186.3 | +1.9% | 191.6 | 186.1 | −2.9% |

- **Performance is the same as `daa002aa4`.** These changes are about reliability. The gain over `e4c36f0ac` comes from the upload reuse of #1928.
- Batches 30 and 63 of `daa002aa4` had no normal result and 64 to 80 were not run. They are marked `BASELINE UNAVAILABLE`; nothing was estimated. Upload and FPGA load of 30 and 63 had completed and are compared.
- The longest Job state write was 492 ms (18.4 s in the earlier run). One run does not prove that the SD card cannot stall again, or that APT was the cause.

## Known regressions and observations

- **SD writes take longer than in the 520-Batch baseline.** This was already so in `daa002aa4`. Cause not confirmed.
- **Z2 Runtime memory rose slowly** in Stage 2: 22.1, 23.2, 24.5 and 25.0 MiB per 20 Batches. It is below the baseline average of 27.1 MiB, but 80 Batches are too few to exclude growth.
- **Lower Controller Manager memory is not an improvement:** the Manager had just been restarted.
- Controller CPU and whole-host RAM include other work on that computer.
- The Z2 clock is about 7.3 s behind and the product marks its time source as untrusted (#1904). The calculations correct for it.

## Test tool changes

- The Receipt gate now requires exactly the six known old Receipts by name, because the two of Batch 30 are kept. One more or one less fails. The earlier program is in the archive as `h/gate-before-fix.py`. **No gate was relaxed.**
- The final idle window leaves out its last 32 s, because the Z2 log was copied during them.

## Not verified

- NOT EXERCISED: lookup after a lost submission answer, retry, Site isolation, RECOVERY.
- A new unknown outcome, from acknowledgement to recovery. APT timers after a reboot.
- STATUS timeouts are not proven fixed, although no query failed.
- Cancel and timeout (#1930, #1938) need their own hardware plan. This run does not replace it.
- Power loss, more than one PPU, more than two Sites, other ICs.
- NOT MEASURED: SD reads per Batch, fsync count, growth of the system journal per Batch.

## Open issues

This archive closes nothing. #1918, #1902, #1930, #1938, #1939, #1942 and #1943 stay open; closing them is the Owner's decision.

## Evidence

| File | Content |
|---|---|
| `data/per-batch.csv` | One row per Batch, all three versions: times, upload, FPGA load, STATUS, SD writes, CPU, RAM, log growth, submission timeouts |
| `data/jobs.csv`, `data/submits.csv` | One row per Job; one row per submission |
| `STATISTICS.md`, `make_statistics.py` | Every statistic and its calculation |
| `raw-evidence.tar.xz` | 972 files: submissions, results, samples, logs, idle windows and test tools |
| `SHA256SUMS` | Hashes of this folder |

```bash
sha256sum -c SHA256SUMS
mkdir raw daa e4c && tar -xJf raw-evidence.tar.xz -C raw
tar -xJf ../hw-validation-l3-daa002aa4-2026-12-26/raw-evidence.tar.xz -C daa
tar -xJf ../hw-validation-520-batch-2026-12-26/raw-evidence.tar.xz -C e4c
(cd raw && sha256sum -c --quiet RAW-SHA256SUMS)
python3 make_statistics.py raw daa e4c . --check
```

**The archive is a redacted copy.** The repository is public, so the PPU address, account name, local paths and one-time authorization hashes were replaced. No measurement was changed. 0 files are byte-identical to the originals. Another 68 files (environment snapshots, deployment logs, packages) stay in the local evidence store; `HELD-BACK.txt` lists them and `ORIGINAL-SHA256SUMS` has the hashes of all originals. SHA-256 of the original manifest: `b7646b8a20f9c7054cbb391db9eaa22760d175c4f11ed11497e2a6d2e945b739`.
