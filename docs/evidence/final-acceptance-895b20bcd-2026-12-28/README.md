# Two-Site reliability acceptance of 895b20bcd (2026-12-28)

Real PYNQ-Z2 with two Sites. **Final 100 Batches: 200 of 200 Jobs PASS at the first attempt. Every fault, restart, power-cut and time-sync case ended as planned.** Faults, restarts and power cuts during a Job ran on `eebe0d77e`; the 520 Batches ran on `7f5b10c30`. Reuse is by impact audit.

- `REPORT.md`: results, versions, reused evidence, untested items. `MATRIX.csv`: one line per case. `records/`: the record of each case.
- `final-100/`: Batches, Jobs, time sync per Batch, gate, history check.
- `PLAN.md`, `PLAN-CHANGES.md`: plan and every later change, with tool errors (partly in Chinese). `h/`: tools as used.
- Host names, addresses and user names are replaced. Raw logs, Receipts and samples stay in the private evidence folder. SHA-256 of its `SHA256SUMS`: `309b743dcfb5218ea72ba075575d0a37cb522d8199b75f91d04b16107ab013f1`.

Not tested: power loss of the Z2 alone, all electrical levels, Work Orders and Handler on the real Z2. No product code is changed here.
