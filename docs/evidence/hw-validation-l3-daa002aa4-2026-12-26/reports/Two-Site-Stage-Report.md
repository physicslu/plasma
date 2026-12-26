# L3 two-Site stage (R2) of daa002aa4: NOT PASSED

Stopped at Batch 63 of 80 on 2026-12-26 12:39 (Taiwan). 61 PASS, 1 OUTCOME_UNKNOWN (30), 1 BLOCKED (63), 17 not run.

- Batch 30: Job state writes took 16.7 s and 18.4 s while the SD card was saturated; the Manager stops waiting for the Job submission answer after 18 s ([corrected](../CORRECTIONS.md), first written as 10 s). Both Jobs ended `success` with readback identical and SAFE_OFF verified on the PPU. The recorded outcome stays OUTCOME_UNKNOWN.
- Batch 63: refused before any Job with ADMISSION_OUTCOME_UNKNOWN_UNRESOLVED. The two acknowledged Runs of Batch 30 had left the bounded Run memory (MAX_RUNS_RETAINED = 64), and `_site_block` reads a missing Run as not acknowledged. Same code in e4c36f0ac. Evidence: `063-run-retention-check.txt`, `063-controller-production.log`.
- The deployment preflight also refuses every OUTCOME_UNKNOWN Batch, acknowledged or not (`final.txt`).
- Statistics (`compare.md`) leave out Batches 30 and 63 on both sides. Every Batch is in `per-batch-compare.csv` and `per-batch-resources.csv`.
- Test tool error: `gate.py` stopped on Jobs without a Receipt. Fixed and recomputed offline; first version and output kept as `h/gate-as-run.py` and `gate-as-run.txt`. No gate was relaxed.
- Controller CPU and RAM of Batches 6, 7, 21, 31 to 37 and 45 to 49 may be disturbed by other work on the same computer.
