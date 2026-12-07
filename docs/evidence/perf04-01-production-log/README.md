# PERF-04-01 evidence: Unified Production Log (host-only)

Design: `docs/architecture/unified-production-log-v1.md`. Tracking: Issue #1665.

**Scope.** Host-only. The Manager engine is real; PPU execution uses the PR
#1658 source-native EventGateway timing model. Physical PPU, Z2, FPGA, DUT,
real Ethernet and electrical SAFE_OFF are **NOT_RUN**. Nothing was deployed.

**Sources.**

| | SHA |
|---|---|
| Baseline A | `c54b65483e2100b769e380b9e528aad7d2654a99` (main after PR #1669) |
| Candidate (B01–B05, outcome sizes) | `2069044754caca5c87c2842621807459b6c06090` |
| Candidate (rotation run) | `4a186efc72b1e9dd5aebaa785a9e12d8923829d1` (differs only in the rotation script's expected-count line) |

Every sample recorded `source_dirty: ""`. Host: Linux x86-64, ext4,
Python 3.11.15.

## 1. Harness

`benchmark.py` is the PR #1658 harness
(`docs/evidence/perf03r-dispatch/benchmark.py`, unchanged in that directory)
with persistence counters that work the same on both versions:

- `journal_serialized_bytes`: the same definition as PR #1658. For the
  baseline, the whole journal file per write; for the candidate, the framed
  records appended.
- `persistence_file_bytes_written`: bytes handed to `write()` for every
  Manager persistence file: journals, Cycle segments, Production History and
  the production log. PPU receipt store excluded. Counted through `os.write`,
  `os.fdopen`, `open` and `Path.open`, including descriptors opened before
  the run.
- `fsync_calls`: `os.fsync` on those files.
- `process_storage_write_bytes`: `/proc/self/io` `write_bytes` for the whole
  process, which includes the in-process PPU receipt model.
- `production_log_lock_wait_s`: time spent waiting on the log's own lock.

For the candidate, the independent counters equal the log's internal
`stats` (B01: 40,540 B and 19 fsyncs on both sides). Workloads, the 50 ms
mock Job, `retry_limit=0` and the safety assertions are unchanged. One
sample per version and workload, each in a fresh process and private
directory, run sequentially on an otherwise idle host.
`b01-b05-summary.json` lists every raw sample with its SHA-256.

## 2. B01–B05 results

Every sample PASSED. B05 = 8 PPU × 8 Site × 40 Cycles = 2,560 Jobs. Both
versions executed 2,560/2,560 Jobs, verified SAFE_OFF on 2,560/2,560, and
had no duplicate execution and no blind resubmit.

| B05 | baseline | candidate | change |
|---|---:|---:|---:|
| journal serialized bytes | 10,256,318,060 | 100,690,595 | **−99.02 %** |
| Manager persistence bytes written | 10,320,754,719 | 100,685,255 | **−99.02 %** |
| process storage write bytes (incl. PPU model) | 10,495,950,848 | 299,454,464 | −97.1 % |
| journal persist calls | 34,487 | 33,275 | −3.5 % |
| fsync calls (Manager persistence) | 47,289 | 35,839 | −24.2 % |
| persistence time, summed over threads | 338.5 s | 153.1 s | −54.8 % |
| journal lock wait, summed over threads | 22,992 s | 13,060 s | −43.2 % |
| production-log internal lock wait | n/a | 25.7 s | |
| Batch E2E | 291.4 s | 189.7 s | −34.9 % |
| Job throughput | 8.79 /s | 13.49 /s | +53.6 % |
| peak actual mock-Job concurrency | 12 | 19 | |
| CPU | 112.7 % | 111.2 % | |
| RSS peak | 337 MiB | 225 MiB | −33 % |
| Manager GET median / timeout rate | 0.381 s / 0 | 0.223 s / 0 | |
| log files at 64 MiB | n/a | 2 (one size rotation) | |
| **Manager persistent bytes at end** | **37,724,641** | **100,687,440** | **+167 %** (see §5) |

| serialized bytes | baseline | candidate | change | E2E baseline → candidate |
|---|---:|---:|---:|---|
| B01 1×1 | 81,464 | 40,540 | −50.2 % | 0.133 → 0.136 s |
| B02 1×8 | 3,246,251 | 321,566 | −90.1 % | 0.322 → 0.339 s |
| B03 8×1 | 3,862,112 | 339,791 | −91.2 % | 0.402 → 0.349 s |
| B04 8×8 | 226,758,851 | 2,608,770 | −98.8 % | 5.80 → 3.54 s |
| B05 8×8×40 | 10,256,318,060 | 100,690,595 | −99.0 % | 291.4 → 189.7 s |

The ≥90 % cumulative-serialization target is met on B02–B05 and on B05.
B01 is a single Job, where the log saves 50 %.

The B05 baseline reproduces the PR #1658 figures (34,347 writes, ~10.2 GB,
~32.8 MB of history); this run gave 34,487 writes, 10.26 GB and 32.9 MB.

Lock wait and E2E are host-model timings and have single-sample variance;
they show direction, not a guarantee. The candidate's peak concurrency
(19 against 12) is a side effect of shorter lock hold times. PERF-04-04
(64-Site concurrency) was not worked on.

## 3. PASS / FAIL / Retry / UNKNOWN (`outcome_sizes.py`)

One Site each on the coordinator rig, in a fresh process per scenario.

| scenario | outcome (A = C) | serialized A → C | on disk A → C | commits C |
|---|---|---:|---:|---:|
| PASS | PASS | 80,948 → 40,783 | 27,175 → 41,243 | 20 |
| FAIL (no retry) | FAIL | 84,002 → 42,032 | 27,639 → 42,492 | 21 |
| FAIL → Retry → PASS | PASS, 2 attempts | 226,166 → 76,234 | 48,855 → 76,694 | 32 |
| Retry exhausted (3) | FAIL `RETRY_LIMIT_EXHAUSTED` | 450,626 → 117,110 | 71,035 → 117,570 | 45 |
| OUTCOME_UNKNOWN | UNKNOWN, `..._DO_NOT_RESUBMIT` | 38,150 → 15,082 | 9,404 → 15,542 | 15 |

Every attempt keeps its outcome, reason, Job ID, Run ID, SAFE_OFF and retry
decision (`outcome-candidate.json`, `trace`):

- **FAIL → Retry → PASS** keeps the failed attempt (`RETRY`,
  `DEFINITE_FAIL_SAFE_OFF_VERIFIED`) next to the PASS, with one
  `transaction` evidence record per attempt.
- **UNKNOWN** is a `history` record of severity `ERROR`.
- **FAIL / Retry** records are `WARN`.

## 4. 64 MiB rotation and restart recovery (`rotation_recovery.py`, `rotation.json`)

The run wrote 200 MiB through a B05-shaped working set: 64 Runs and 2
Batches × 64 units, 77,472 commits and 38,735 Cycle records per Batch.

- 4 files: 67,108,565 B, 67,106,969 B, 67,106,207 B and 8,395,233 B.
  Each is within its limit, each begins with a complete checkpoint, and
  every line parses, so no record was split.
- 3 size rotations. `HEAD.json` names the newest file.
- Restart recovery reads only the newest file and takes **0.110 s**. The
  recovered Run, Batch and unit state is identical to the state before
  restart.
- Cycle History of the retained Batch reads across all 4 files:
  38,735/38,735.

## 5. Limitations and residual risks

1. **Final on-disk size is larger, though written bytes are 99 % lower.**
   - The baseline rewrote two small journals and kept only the final
     state, plus ~12.9 KB/Job of history (B05: 37.7 MB). The append-only log
     keeps every committed change: ~39 KB/Job (B05: 100.7 MB, about 2.7×).
   - The main contributors:
     - Run `receipt` is patched as a whole top-level field whenever any part
       of it changes;
     - the receipt also appears in the `transaction` evidence and the Cycle
       record's `transaction_receipts`, which are kept because the History
       API returns them.
   - There is no automatic deletion, so the user deletes CLOSED files.
   - At 1,440 Jobs per day (the PR #1669 capacity profile) this is roughly
     56 MB per day.
   - A finer-grained receipt diff could reduce this but was not done here.
2. **Rollback is fenced, not supported.**
   - A pre-PERF-04-01 Manager refuses to start on the migration marker
     (tested); there is no export back to the old journal format.
   - Restoring `*.pre-production-log` by hand loses everything recorded
     after migration.
3. **Deleting the whole `production-log/` directory without a marker**
   starts fresh, the same as deleting the old journals before.
4. **Migration** renumbers the `seq` of torn Cycle segment lines; content
   and `cycle_id` are preserved.
5. **Clock moved back by more than one day:** a record can be missing from
   its `/history?date=` day query. It stays in its file and in downloads.
6. **Single sample per workload.** Timing figures carry host variance. The
   byte and call counts are deterministic to within scheduling
   (B05 persist calls 33,275, against 34,487 for the baseline).
7. **Physical hardware and real network:** NOT_RUN.

## 6. Reproduce

```
B=<baseline checkout at c54b65483>; C=<candidate checkout>
python docs/evidence/perf04-01-production-log/benchmark.py --root $C --version candidate --workload B05 --sample 1 --output out/candidate-B05-1.json
python docs/evidence/perf04-01-production-log/benchmark.py --root $B --version baseline  --workload B05 --sample 1 --output out/baseline-B05-1.json
python docs/evidence/perf04-01-production-log/benchmark.py --summarize out b01-b05-summary.json
python docs/evidence/perf04-01-production-log/outcome_sizes.py --root $C --output outcome-candidate.json
python docs/evidence/perf04-01-production-log/rotation_recovery.py --root $C --output rotation.json
```
