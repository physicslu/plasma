# CEO-01 OPT-01: Production Log commit reuse

Gate 1: [#1771](https://github.com/physicslu/plasma/issues/1771). Gate 2: **not approved**. Path 3 manual SWPC Codex, non-root, host-only isolated Mock. No merge, deployment, Render mutation, shared-service restart or hardware work.

## Change and cause

Source base: `1855dde088fc98d93cb599f2c9466a375d12fd54`. The normal Cycle settlement, Continue and blocked-dispatch paths wrote a durable History record and immediately wrote the associated Batch state in a second commit. The Production Log already supported one atomic working-set and ledger commit for recovery. Normal paths now reuse that commit, so the History and changed Site state become durable together before the caller returns or dispatch proceeds. Cycle invalidation follows the successful commit. No fsync or recovery check was weakened.

The off-tree host B04 attribution probe (64 Site EventGateway fixture) observed 859 `sync` calls, 921 Production Log writes/fsyncs, 3.822 seconds summed `sync` wall time and 0.789 seconds summed thread CPU time. Its nested `_write` wall time was 2.127 seconds, with 0.134 seconds thread CPU; Run projection and Batch splitting took 0.038 and 0.006 seconds thread CPU respectively. Nested/concurrent durations are not additive. This motivated removal of the duplicate durable boundary rather than a new projection cache or log format.

## Matched full Mock execution

One container per version, sequential, 0.15 core / 512 MiB, isolated network, eight Mock PPUs, 32/48/64 active Sites, STM32F103C8T6, same 65,536-byte image (SHA256 `7daca2095d0438260fa849183dfc67faa459fdf4936e1bc91eec6b281b27e4c2`), Erase/Program/Verify, retry 0, repeat 1, M0 enabled. Both used image `sha256:5c063f89a0b7eab50612b4ee4e3ec42750605a50467ad30844255d2835d48c81`. Installed `programming.py`, `production_log.py` and baseline `programming_batch.py` hashes matched main; only candidate `programming_batch.py` was read-only mounted, with SHA256 `c0879e55132c95b380f85edfb09f75bda41a6b805669f55755b99def1a1ad350`. Both reported cgroup `cpu.max=15000 100000`, `memory.max=536870912`. Startup memory peak differed before submission (baseline 319.8 MiB, candidate 354.8 MiB); do not assign that offset to a Batch.

| Order / Sites | Baseline Batch s | Candidate Batch s | CLI exit baseline/candidate |
| --- | ---: | ---: | --- |
| first 48 | 45.298 | 44.213 | 0 / 0 |
| 32 | 24.400 | 26.600 | 0 / 0 |
| 64 | 82.699 | 69.689 | 5 / 5; read-only reconciliation PASS |
| second 48 | 58.205 | 48.202 | 0 / 0 |
| third 48 | 54.306 | 63.006 | 0 / 5; read-only reconciliation PASS |

Three matched 48-Site samples: median **54.306 → 48.202 s (−11.2%)**. Candidate third sample regressed; timing variance is material. All ten accepted Batches finished PASS: 480/480 Site attempts PASS, 480/480 Mock `safe_off=true`, one Batch POST per submission, no retry, OOM kill or container restart. CLI observation timeout is separate from Manager Batch outcome and was reconciled without resubmission. The third candidate 48 Batch was still running at first read-only status, then finished PASS.

Raw log parsing: baseline 3,623 Production Log groups / 6,894 records / 6,167,012 JSONL bytes; candidate 3,393 groups / 6,827 records / 6,153,738 bytes. The cold 48-Site pair had 728 → 680 groups, exactly one fewer group per settled Cycle. Each of the candidate's 240 Cycle records shared a group with its Site state update. The group count is a proxy for write/fsync calls under the Production Log's one-fsync-per-commit contract; the baseline/candidate overall difference includes normal run variation. Baseline/candidate private raw Production Log tar SHA256: `9f24314b79e1c43529540b8ffa9dd711a8299e5726b48b206c01961a28e82639` / `83c8549b33b3329d7690eebea4af7e73bca38e9b3110da02ea691fa7f486b798`.

Cold 48-Site cgroup CPU usage deltas were 6.532/6.472 seconds, throttled-period fractions 95.6/94.9%. Whole-container peak memory across five batches was 413.4/450.5 MiB; relative to each container's pre-batch peak, growth was 93.6/95.7 MiB. This does not establish a causal memory improvement or regression. Manager access logs recorded 199/182 HTTP requests over the full run, including background Fleet and CLI polling. PPU-side wire counts and actual byte totals were **NOT_VERIFIED**; the code change did not modify transport. Both runs remained below 512 MiB with zero OOM events.

The constrained PERF-04 B04 EventGateway harness failed at 0.15 core under its fixed GET observation timeout for both versions; those samples are **FAIL** and excluded from Batch Time comparison. An earlier attempt used too small a temporary filesystem and failed `PRODUCTION_LOG_STORAGE_LOW` before work. Another attempt imported the image's installed Manager instead of source and was stopped. These attempts are not acceptance evidence; their errors remain recorded in private staging.

## Validation and limits

Focused Production Log, Cycle recovery, Continue journal failure, UNKNOWN/no-resend and atomic group tests: **44 PASS**. Full relevant regression and exact-HEAD CI: pending. Mock release after all Jobs: NOT_VERIFIED separately from per-attempt safe-off. Physical PPU/FPGA/DUT: NOT_RUN. 1-core comparator: prior #1774 diagnostic only, not repeated for this change. No integrated OPT-01–04 performance claim.

Private execution staging retains the raw CLI, cgroup, container and Production Log files under task-specific names; only sanitized results and digests are recorded here. No secrets or raw agent transcripts are included.
