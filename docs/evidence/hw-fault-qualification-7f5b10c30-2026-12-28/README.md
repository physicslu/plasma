# Hardware fault qualification of 7f5b10c30 (2026-12-28)

Fault injection on a real PYNQ-Z2 with two Sites. **52 of 55 planned scenarios run, all as expected; no false PASS, no duplicate Job, no unsafe admission.** Not complete: F08 runs 3-5, F10-F13 and the 100-Batch soak need a person at the bench.

- `REPORT.md`: result, statistics, limits. `PLAN.md`: locked plan (translation). `PHASE2-PLAN.md`: manual part, not run.
- `FAULT-MATRIX.md`, `RECOVERY-TIMING.csv`: one line per run. `data/records/`: Job, Reservation, SAFE_OFF and recovery record of each run.
- `h/`: tools as used. Host names, addresses and user names are replaced, so `SHA256SUMS.plan` matches the private originals only.
- Raw logs, Receipts and samples stay in the private evidence folder. SHA-256 of its `SHA256SUMS`: `7bd8601feceebe4a779c2e492c5bb97df30a8f0b9c43806b8499e6fa82f4a1c2`.

Finding: Issue #1987 (open Receipts slow the Job admission). No product code was changed.
