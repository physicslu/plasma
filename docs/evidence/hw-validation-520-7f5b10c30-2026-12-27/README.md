# 520-Batch Hardware Qualification of `7f5b10c30`

**Date:** 2026-12-27 (UTC+8).

| Question | Verdict |
|---|---|
| Formal gate of L4 ([policy](../../testing/hardware-validation.md)) | **PASS.** 520 of 520 Batches and 920 of 920 Jobs passed at the first attempt |
| Permanent production record (#1957) | **Confirmed on hardware** for normal production. Rotation and reclaim NOT EXERCISED |
| Maintenance check (#1976) | **Confirmed on hardware.** `restart` and `deploy` were refused while Jobs ran |
| Automatic safety recovery (#1956) | **NOT EXERCISED.** No fault occurred and none was injected |

**Version under test:** `7f5b10c3077c681495623720a53a7118bcd5ac99` on the Controller and the Z2.
**Compared with:** [`e4c36f0ac`](../hw-validation-520-batch-2026-12-26/README.md) (520 Batches, #1929) and [`2e0798eb3`](../hw-validation-l3-2e0798eb3-2026-12-26/README.md) (L3, #1953). Same Bundles, firmware, order and Sites.
**Authorization:** the Owner approved the deployment, the short tests and the 520 Batches.
**Scope:** one PYNQ-Z2, Sites 1 and 2, STM32F103C8T6; `erase,program,verify`.

Full report: [REPORT.md](REPORT.md). Every statistic: [COMPARISON.md](COMPARISON.md).

## Images and Bundles

| | Image ID | File SHA-256 | Bundles |
|---|---|---|---|
| FPGA-A | `z2-swd-opp-v1-cd216fca3509` | `c48624ec4eaa45efb8ea508d9a93d6481bbe7bddbf0e1a5d9d790d3e33ba60e0` | A, C |
| FPGA-B | `z2-independent-swd-v5-d0add58c` | `0d99ecafcb570c39217aa39723ccfcf593ae2021158599085a01436665374bc7` | B, D |

Firmware 18,768 bytes in A and D, 62,800 bytes in B and C. The images come with the Bundles and are those of #1929; they were not built from the version under test.
Z2 package: SHA-256 `cc6988125a3220e60b4080cbdbb2213f0dbf3f8eff2ccbc572f812774a901398`.

## Result

| Stage | Sites | Retry limit | Batches PASS | Jobs PASS first time | Gates |
|---|---|---|---|---|---|
| 1 | 1 | 0 | 20 / 20 | 20 / 20 | 19 / 19 |
| 2 | 1 | 2 | 100 / 100 | 100 / 100 | 19 / 19 |
| 3 | 1 and 2 | 2 | 400 / 400 | 800 / 800 | 19 / 19 |
| **Total** | | | **520 / 520** | **920 / 920** | |

| Rate | Result | Samples | Upper 95 % limit of the error rate |
|---|---|---|---|
| First-attempt and final success | 100 % | 920 | 0.40 % |
| Product error | 0 % | 920 | 0.40 % |
| Batch error | 0 % | 520 | 0.71 % |
| STATUS failure | 0 % | 4,493 | 0.08 % |
| Retry / Recovery success | NOT EXERCISED | 0 | - |

The limits are two-sided Clopper-Pearson; #1929 used the one-sided limit, so its 0.33 % is the same result as 0.40 % here.
SAFE_OFF verified and readback equal to the firmware: 920 of 920. FPGA loads: 259, all correct. Five other Batches (10 Jobs) passed and are not counted.

## Regressions and observations

- **The Job state write is slower than in #1929:** Stage 3 mean 44.5 to 64.8 ms, maximum 526 to **1,472 ms**; Stage 2 mean 52.2 to 77.8 ms. Equal to #1953 on the same 80 Batches. Cause not confirmed; related to #1918.
- **Time per SD write is longer than in #1929** in Stages 2 and 3 (39.5 to 57.9 ms in Stage 3), with 57 % less data written.
- Z2 CPU during Batches is 1 to 2 percentage points higher than in #1929.
- **Shorter Batches (-5 to -8 %) come from the upload reuse of #1928,** not from this version: against #1953 the difference is -0.9 %.
- One late acknowledgement of 0.5 s (Stage 3, Batch 87), allowed by the rule in force.
- Idle SD reads were 0 before the deployment and 3.6 to 5.8 MiB in 600 s afterwards. Cause not confirmed.
- No memory growth over the 400 Batches of Stage 3.

## Limits of the comparison

#1929 had eight idle Mock PPUs on the Controller and sent every Bundle in full. #1953 has only 80 Batches on two Sites and none of 100 on one. SD reads per Batch were not recorded in either (`BASELINE UNAVAILABLE`); a stage average exists for #1929.

## Test tool errors and changes

Five errors, all in section 7 of the report; none was a product error and no gate was relaxed. Among them: a first check reported `PROTECTION FAILED` because a refused `restart` starts the Console again, which is the design of #1976. Changes: the Receipt gate requires the nine known old Receipts by name; a blocked Site stops the run (new status field of #1956); SD reads and Job state writes are recorded per Batch.

## Not verified

Retry, automatic safety recovery, cancel, timeout, a lost answer, power loss, a restart during programming, log rotation and reclaim on hardware, more than one PPU, more than two Sites, other ICs. The physical fault tests of #1956 need their own plan and approval. This archive closes nothing.

## Evidence

| File | Content |
|---|---|
| `data/batches-520.csv` | One row per Batch: times, images, SD reads and writes, CPU, RAM, log sizes |
| `data/jobs-920.csv` | One row per Job: identity, readback, SAFE_OFF, attempts, Job state write |
| `COMPARISON.md`, `make_statistics.py` | Statistics and their calculation |
| `raw-evidence.tar.xz` | 4,042 files: submissions, results, samples, Z2 log, permanent record, idle windows, short tests, test tools |
| `SHA256SUMS` | Hashes of this folder |

```bash
sha256sum -c SHA256SUMS
mkdir raw e4c l3 && tar -xJf raw-evidence.tar.xz -C raw
tar -xJf ../hw-validation-520-batch-2026-12-26/raw-evidence.tar.xz -C e4c
tar -xJf ../hw-validation-l3-2e0798eb3-2026-12-26/raw-evidence.tar.xz -C l3
(cd raw && sha256sum -c --quiet RAW-SHA256SUMS)
python3 make_statistics.py raw e4c l3 COMPARISON.md --check
```

**The archive is a redacted copy.** The repository is public, so the PPU address, account names, local paths and one-time authorization hashes were replaced. No measurement was changed; 2,396 files are byte-identical to the originals. Another 80 files (packages, environment snapshots, deployment logs, older production logs) stay in the local evidence store: `HELD-BACK.txt` lists them, `ORIGINAL-SHA256SUMS` has the hashes of all 4,119 originals. SHA-256 of the original manifest: `4f8f3fc2a995100fa2affcdc0d1542611d60b04815401ed1f35736f5f83c8028`.
