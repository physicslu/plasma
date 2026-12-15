# PERF-04-01 evidence: Unified Production Log (host-only)

Design: Unified Production Log v1 (Issue #1665), superseded by UEL-01
`docs/architecture/unified-event-log-v2.md`. This evidence is historical.

**Scope.** Host-only. The Manager engine is real; PPU execution uses the PR
#1658 source-native EventGateway timing model. Physical PPU, Z2, FPGA, DUT,
real Ethernet and electrical SAFE_OFF are **NOT_RUN**. Nothing was deployed.

**Sources.**

| | SHA |
|---|---|
| Baseline A | `c54b65483e2100b769e380b9e528aad7d2654a99` (main after PR #1669) |
| Candidate, final (B01–B05, outcome sizes, rotation) | `4a90ceee869b0146e31a083f93007620fd9eaecf` |
| Candidate before JR06 deduplication (§5) | `2069044754caca5c87c2842621807459b6c06090` |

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
`stats` (final B05: 59,441,195 B and 35,631 fsyncs on both sides). Workloads, the 50 ms
mock Job, `retry_limit=0` and the safety assertions are unchanged. One
sample per version and workload, each in a fresh process and private
directory, run sequentially on an otherwise idle host.
`b01-b05-summary.json` lists every raw sample with its SHA-256.

## 2. B01–B05 results (final candidate)

Every sample PASSED. B05 = 8 PPU × 8 Site × 40 Cycles = 2,560 Jobs. Both
versions executed 2,560/2,560 Jobs, verified SAFE_OFF on 2,560/2,560, and
had no duplicate execution and no blind resubmit.

| B05 | baseline | candidate | change |
|---|---:|---:|---:|
| journal serialized bytes | 10,256,318,060 | 59,441,195 | **−99.42 %** |
| Manager persistence bytes written | 10,320,754,719 | 59,441,195 | **−99.42 %** |
| process storage write bytes (incl. PPU model) | 10,495,950,848 | 257,368,064 | −97.5 % |
| journal persist calls | 34,487 | 33,071 | −4.1 % |
| fsync calls (Manager persistence) | 47,289 | 35,631 | −24.7 % |
| persistence time, summed over threads | 338.5 s | 155.6 s | −54.0 % |
| journal lock wait, summed over threads | 22,992 s | 13,505 s | −41.3 % |
| production-log internal lock wait | n/a | 25.5 s | |
| Batch E2E | 291.4 s | 194.9 s | −33.1 % |
| Job throughput | 8.79 /s | 13.13 /s | +49.5 % |
| peak actual mock-Job concurrency | 12 | 21 | |
| CPU | 112.7 % | 111.0 % | |
| RSS peak | 337 MiB | 227 MiB | −32.6 % |
| Manager GET median / timeout rate | 0.381 s / 0 | 0.160 s / 0 | |
| log files at 64 MiB | n/a | 1 | |
| **Manager persistent bytes at end** | **37,724,641** | **59,443,516** | **+57.6 %**, open item (§5) |

| | serialized A → C | change | on disk A → C | E2E A → C |
|---|---:|---:|---:|---|
| B01 1×1 | 81,464 → 24,763 | −69.6 % | 28,722 → 27,084 | 0.133 → 0.136 s |
| B02 1×8 | 3,246,251 → 187,003 | −94.2 % | 208,682 → 189,324 | 0.322 → 0.322 s |
| B03 8×1 | 3,862,112 → 197,358 | −94.9 % | 211,586 → 199,679 | 0.402 → 0.378 s |
| B04 8×8 | 226,758,851 → 1,509,480 | −99.3 % | 1,655,856 → 1,511,801 | 5.80 → 3.48 s |
| B05 8×8×40 | 10,256,318,060 → 59,441,195 | −99.42 % | 37,724,641 → 59,443,516 | 291.4 → 194.9 s |

- The ≥90 % cumulative-serialization target is met on B02–B05. B01 is a
  single Job, where the reduction is 70 %.
- The B05 baseline reproduces the PR #1658 figures (34,347 writes, ~10.2
  GB, ~32.8 MB of history); this run gave 34,487 writes, 10.26 GB and
  32.9 MB.
- Lock wait and E2E are single-sample host-model timings. They show
  direction, not a guarantee.
- Peak concurrency rose (21 against 12) as a side effect of shorter lock
  hold times. PERF-04-04 was not worked on.

## 3. PASS / FAIL / Retry / UNKNOWN (`outcome_sizes.py`)

One Site each on the coordinator rig, in a fresh process per scenario. A =
baseline, C = final candidate.

| scenario | outcome (A = C) | serialized A → C | on disk A → C | commits C |
|---|---|---:|---:|---:|
| PASS | PASS | 80,948 → 24,974 | 27,175 → 25,434 | 20 |
| FAIL (no retry) | FAIL | 84,002 → 26,203 | 27,639 → 26,663 | 21 |
| FAIL → Retry → PASS | PASS, 2 attempts | 226,166 → 44,397 | 48,855 → 44,857 | 32 |
| Retry exhausted (3) | FAIL `RETRY_LIMIT_EXHAUSTED` | 450,626 → 64,998 | 71,035 → 65,458 | 45 |
| OUTCOME_UNKNOWN | UNKNOWN, `..._DO_NOT_RESUBMIT` | 38,150 → 14,867 | 9,404 → 15,327 | 15 |

Every attempt keeps its outcome, reason, Job ID, Run ID, SAFE_OFF and retry
decision (`outcome-candidate.json`, `trace`):

- **FAIL → Retry → PASS** keeps the failed attempt (`RETRY`,
  `DEFINITE_FAIL_SAFE_OFF_VERIFIED`, SAFE_OFF true) next to the PASS, with
  one `transaction` evidence record per attempt.
- **UNKNOWN** is a `history` record of severity `ERROR`.
- **FAIL / Retry** records are `WARN`.

Only UNKNOWN is larger on disk than the baseline. Its Run, Start and Batch
transitions are kept as records rather than only as a final state.

## 4. 64 MiB rotation and restart recovery (`rotation_recovery.py`, `rotation.json`)

The run wrote 200 MiB through a B05-shaped working set: 64 Runs and 2
Batches × 64 units, 222,663 commits and 111,331 Cycle records per Batch.

- 4 files: 67,108,572 B, 67,108,305 B, 67,108,819 B and 8,389,662 B.
  Each is within its limit, each begins with a complete checkpoint, and
  every line parses, so no record was split.
- 3 size rotations. `HEAD.json` names the newest file.
- Restart recovery reads only the newest file and takes **0.300 s**. The
  recovered Run, Batch and unit state is identical to the state before
  restart.
- Cycle History of the retained Batch reads across all 4 files:
  111,331/111,331.

## 5. JR06 deduplication and the remaining storage difference

**Before JR06** (`206904475`, `b01-b05-pre-jr06-candidate-summary.json`), B05
persisted 100,690,595 B. The cause was duplication:

- every change of a Run's `receipt` rewrote the whole receipt;
- the receipt was repeated in each `transaction` record and in each Cycle
  record's `transaction_receipts`;
- `steps` / `attempts` lists were rewritten whole;
- `original_job_binding` appeared twice in each transaction record.

**JR06 changes:**

- object fields patch only their changed sub-fields (`set_in` / `unset_in`);
- lists patch only their changed or appended items (`list_in`);
- history and transaction records store a SHA-256-verified reference to
  the Run's receipt in the same commit, plus only the fields that differ;
- the transaction record keeps one Job Binding.

Every complete receipt is now stored once. History readers return full
records that pass the `record_id` check. Tests:
`test_a_receipt_change_appends_only_its_changed_fields`,
`test_history_records_reference_the_durable_receipt_and_read_back_whole`,
`test_a_list_change_appends_only_its_changed_and_new_items`,
`test_transaction_evidence_keeps_one_job_binding_and_reads_back_whole`.
B05 on disk: 100.7 MB → 59.4 MB (−41 %).

**Open item: B05 on disk is still 59.4 MB against 37.7 MB (+57.6 %).** This
is not accepted as a limitation and is left for the owner's decision at
Gate 2. In an 8-Cycle B05 composition run, 23.3 KB per Job breaks down as:

| part | per Job | nature |
|---|---:|---|
| record envelopes (~28 records per Job: seq, UTC time, kind, key, op, category, severity, group) and Console messages | ~7.1 KB | one per durable change; the baseline rewrote state in place instead |
| Run `plan` (per-Run plan incl. Job Binding) | 3.35 KB | per Run, not repeated |
| the receipt, once | 3.33 KB | single full copy |
| transaction `job` (PPU Job evidence) | 2.44 KB | distinct evidence |
| unit `attempts` / `cycle` changes | 2.7 KB | changed fields only |
| Cycle record summary and attempts | 1.4 KB | History contract |
| Run steps / Job stage changes and timestamps | ~1.3 KB | changed items only |

The baseline is smaller at the end of B05 for one reason: it rewrote
journals in place and kept only the final state, plus one final record per
Cycle. Its retention (16 Runs, 2 Batches) discarded the intermediate
states. The append-only log keeps each durable transition, which is also
what lets it serialize 99.42 % less.

**Single-Job outcomes are now smaller than the baseline**, except UNKNOWN
(15.3 KB against 9.4 KB): PASS 25.4 KB against 27.2 KB, FAIL→Retry→PASS
44.9 KB against 48.9 KB. B01–B04 end smaller than the baseline. B05 ends
larger because its baseline discards intermediate states at its retention
limit.

**Options for the owner (none implemented):**

- (a) accept the per-transition record as the audit trail;
- (b) compact the record envelopes, for example by dropping Console
  messages from entity records or shortening keys (≤ ~25 %);
- (c) add a user-triggered compaction of CLOSED files that keeps the
  history records and drops superseded entity transitions. This is a new
  mechanism and needs separate approval.

### Other limitations

1. **No migration, no rollback (Gate 1 revision).** Pre-PERF-04-01 state is
   neither read nor migrated; its presence refuses start-up
   (`PRODUCTION_LOG_LEGACY_STATE`) until an operator reconciles and archives
   it. A pre-PERF-04-01 Manager does not read the production log, so rolling
   back across this boundary is unsupported and unfenced.
2. **Deleting the whole `production-log/` directory** starts fresh.
3. **Clock moved back by more than one day:** a record can be missing from
   its `/history?date=` day query. It stays in its file and in downloads.
4. **Single sample per workload.** Timing figures carry host variance.
5. **Physical hardware and real network:** NOT_RUN.

## 6. Reproduce

```
B=<baseline checkout at c54b65483>; C=<candidate checkout>
python docs/evidence/perf04-01-production-log/benchmark.py --root $C --version candidate --workload B05 --sample 1 --output out/candidate-B05-1.json
python docs/evidence/perf04-01-production-log/benchmark.py --root $B --version baseline  --workload B05 --sample 1 --output out/baseline-B05-1.json
python docs/evidence/perf04-01-production-log/benchmark.py --summarize out b01-b05-summary.json
python docs/evidence/perf04-01-production-log/outcome_sizes.py --root $C --output outcome-candidate.json
python docs/evidence/perf04-01-production-log/rotation_recovery.py --root $C --output rotation.json
```

## 7. Gate 2 delta: CR01–CR03, E2E fix and legacy removal

Final candidate `aa4b667f8` (clean checkout, Python 3.11.15, same harness;
`b05-gate2-delta.json`, raw outputs archived on SWPC). Baseline `c54b65483`
and previous candidate `4a90ceee8` are the §2 samples; a same-session control
of `4a90ceee8` reproduced them (156.5 s persistence, 194.3 s E2E).

| B05 | Baseline | Previous `4a90ceee8` | Final `aa4b667f8` (2 samples) |
|---|---:|---:|---:|
| Serialized bytes | 10,256,318,060 | 59,441,195 | 59,329,644 / 59,337,467 |
| fsync calls | 47,289 | 35,631 | 36,083 / 36,353 |
| Persistence time | 338.5 s | 155.6 s | 192.4 / 191.7 s |
| E2E time | 291.4 s | 194.9 s | 217.5 / 216.7 s |
| Peak RSS | 337 MiB | 227 MiB | 227 / 225 MiB |
| Final on-disk size | 37.7 MB | 59.4 MB | 59.3 / 59.3 MB |
| Peak actual concurrency | 12 | 21 | 23 / 23 |

Both samples: 2560/2560 PASS, SAFE_OFF verified 2560/2560, no duplicate
execution, no blind resubmit. Sample 1 recorded 2 of 548 Manager status GETs
over the harness's 2 s timeout (harness `failure: Manager GET or worker
error`); sample 2 had none. Baseline and previous candidate had none.

**Attribution.** The +36 s persistence / +22 s E2E against `4a90ceee8` is the
CR01 active-file/HEAD identity checks (`stat`/`fstat` at each durable
boundary). Diagnostic run with the checks disabled (dirty, not evidence):
156.4 s / 196.8 s. Before `aa4b667f8` each commit verified three times before
writing (207.8 s / 228.2 s); `aa4b667f8` keeps exactly the contracted
boundaries (before the write, after fsync, before evidence ACK). The
remaining cost is the price of CR01 durability under 8×8 contention.
Legacy removal does not touch the write path.

