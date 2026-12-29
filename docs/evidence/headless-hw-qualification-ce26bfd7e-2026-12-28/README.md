# Headless Operation Hardware Qualification of ce26bfd7e (2026-12-28)

Real PYNQ-Z2 with two Sites, without the Web UI. **CLI, Machine REST API and Work Orders: PASS. 24 Batches, 141 Jobs, all PASS at the first attempt; one Batch of 100 Jobs with one time sync.** The Controller ran `ce26bfd7e`, the Z2 `895b20bcd`.

- `REPORT.md`: matrix, results, resources, reused evidence, findings, untested items. `COMMANDS.md`: the commands as used.
- `results/`: every Batch and Job, logs of each phase, resource figures, comparison of all entries. `tools/`: the test programs as used.
- Host names, addresses and paths are replaced. Raw answers, Receipts, samples and screenshots stay in the private evidence folder. SHA-256 of its `SHA256SUMS`: `90462ac4f1dd087087f9cf6eb891dd92b8158ec68e8fd2e417d9dc0bb70368c9`

**Mock only, not accepted on hardware:** Handler, MES, Modbus TCP, four and eight Sites. The same two ICs were used throughout: 141 programming operations, not 141 ICs. No product code is changed here.
