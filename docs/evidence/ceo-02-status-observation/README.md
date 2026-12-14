# CEO-02 Status API observation efficiency

Tracking and approved scope: [#1787](https://github.com/physicslu/plasma/issues/1787).
Gate 1 approved (S01–S07); Gate 2 requires explicit owner approval. Isolated
Mock only: no merge, deployment, shared-service restart, cloud mutation or
physical hardware. Physical qualification NOT_RUN.

## Change

- **Manager Batch lock** (`programming_batch.py`): the coordinator `RLock`
  is replaced by a reentrant handoff lock. Queued Status observations and
  transaction writers alternate; each role is FIFO; one waiter is woken per
  release; an interrupted waiter that was already granted hands off to the
  next one. Lock order stays coordinator → workflow, and Status still builds
  one joint snapshot under both locks. Persistence and Cycle settlement keep
  their critical sections and durable barriers.
- **Projection**: Run lookup selects under the workflow lock before copying;
  Job progress is projected directly instead of copying every Run.
- **Observation view**: `GET …/batches/{id}?view=observation` returns
  identity, state, counts, cycles, policy and per-Site progress. It omits
  attempts, `current_run`, receipts and `stage_events`. Full detail remains
  the default route; Console, BFF, receipts and Cycle History are unchanged.
  Manager JSON is compact.
- **CLI** (`plasmactl`): progress polling uses the observation view. When
  nothing changed it waits twice the interval, bounded by the overall
  deadline. Terminal, operator-wait and deadline results are always confirmed
  with an authoritative detail read; a view mismatch fails closed without
  fallback or resend. HTTP timeout and retry policy are unchanged.

No cache, queue, thread, service, dependency, stream or legacy fallback
route was added. Rejected experiments (released-lock retry loop, FIFO-only
lock, `Condition.notify_all` FIFO) were removed; see History.

## Method

Every run: eight Mock PPUs on the existing shared-role launcher,
STM32F103C8T6, deterministic 65,536-byte image, Erase/Program/Verify,
Retry 0, Repeat 1, effective `memory.max=536870912`, `cpu.max` 15000/100000
or 100000/100000, network none, fresh process stack, no concurrent benchmark
container. Actual CLI submission and polling; one Start and one Batch POST.
After any CLI observation failure the harness only reconciles read-only.
Pair 2 reverses A/B order. Imported Manager/CLI module SHA256 is recorded
per run: baseline equals main (merge-base) source for all five modules,
candidate equals branch source.

- Baseline image `sha256:15109377708f7e144f769ba5b9fe8f1bcef7a9a0c75818d9979bc8f831581e5f`
  (main including #1779).
- Candidate image `sha256:9e5fab70dfdaf159633b1e05694f1f4a144fd62f8d34a26a599fff7f95061e35`.

p95 is per run over successful CLI phase GETs; the table gives the median of
three runs. Body bytes include read-only reconciliation after a failure.
Wire bytes are HTTP socket bytes including headers, excluding IP/TCP and PPU
transport. Batch Time is Manager `finished_at − started_at`.

## Matched A/B: 36/36 runs

| cores / Sites | GET p95 (s) | Status body bytes | Wire RX bytes | Batch Time (s) | CLI observation failures (base / cand) |
| --- | --- | --- | --- | --- | --- |
| 0.15 / 64 | 5.894 → 1.005 (−82.95%) | 2,978,346 → 1,022,821 (−65.66%) | 2,987,704 → 1,031,985 (−65.46%) | 86.810 → 85.108 (−1.96%) | 0 / 0 |
| 0.15 / 48 | 4.495 → 1.199 (−73.33%) | 1,713,220 → 658,098 (−61.59%) | 1,720,144 → 665,558 (−61.31%) | 64.097 → 63.810 (−0.45%) | **1** / 0 |
| 0.15 / 32 | 2.205 → 0.882 (−60.01%) | 1,186,063 → 328,174 (−72.33%) | 1,191,862 → 333,021 (−72.06%) | 39.807 → 38.511 (−3.26%) | 0 / 0 |
| 1 / 64 | 0.695 → 0.083 (−88.00%) | 1,100,285 → 388,838 (−64.66%) | 1,103,094 → 391,083 (−64.55%) | 14.772 → 15.017 (**+1.66%**) | 0 / 0 |
| 1 / 48 | 0.302 → 0.123 (−59.43%) | 704,168 → 255,531 (−63.71%) | 706,415 → 257,210 (−63.59%) | 11.035 → 11.065 (**+0.28%**) | 0 / 0 |
| 1 / 32 | 0.230 → 0.065 (−71.67%) | 415,319 → 167,733 (−59.61%) | 417,004 → 169,226 (−59.42%) | 7.449 → 7.774 (**+4.37%**) | 0 / 0 |

All 36 runs: Site outcome PASS for every Site, Mock safe-off for every Site,
every reservation NONE, one Start and one Batch POST, no OOM. The one
failure is `c0.15-s48-p1-baseline`: a `TimeoutError` after 10.010 s,
0 response bytes. Eleven read-only reconciliations then confirmed 48/48 PASS,
safe-off and release, with no resend. CLI-phase-only body reduction for
0.15/48 is 60.74%.

Wire TX (requests to Manager) is small, and the candidate's is larger in some
cases (0.15/64 +6.12%, 0.15/48 +13.94%) because it confirms with a detail
read; RX dominates. Median Manager process CPU fell 0.00% to 4.76%;
cgroup throttling (0.15 core: 852 → 847 periods) and memory peak (−0.1% to
−4.1%) were essentially unchanged. Batch Time did **not** improve
materially: −0.45% to −3.26% at 0.15 core and +0.28% to +4.37% at one core.
No program-level 15% claim is made and nothing is added to CEO-01.

Result manifest SHA256 (36 `result.json`):
`f2b172bd03b8ac2f26097f38eb34d47ca9ea5dfb97e68da9e9190a01e2cee6ba`.

## Lock ablation

Candidate source with only the lock reverted to `RLock`, 3 matched pairs
per condition; imported source hash asserted per run.

| cores / Sites | GET p95 RLock → handoff (s) | CLI observation failures (RLock / handoff) | Batch Time RLock → handoff (s) |
| --- | --- | --- | --- |
| 0.15 / 64 | 6.087 → 1.296 (−78.71%) | **1** / 0 | 85.001 → 84.404 |
| 1 / 32 | 0.289 → 0.017 (−93.98%) | 0 / 0 | 7.365 → 7.476 (+1.51%) |

Without the handoff lock, observation alone leaves p95 at baseline level, and
a timeout recurs (`c0.15-s64-p3-ablation`, 10.194 s; reconciled read-only to
64/64 PASS, no resend). The lock is therefore kept. At one core it costs
+1.51% median Batch Time and +3.4% Manager CPU; the ranges overlap
(7.29–7.54 s vs 7.45–7.52 s), so this is a residual, unproven cost.
A first ablation attempt copied the file to an unused site-packages path;
its six runs imported the candidate source and are retained as invalid,
not used. Ablation manifest SHA256
`3718b2ecb4c943f18744027bc30bdbc2dbcd72bf6bee691857f92cec478912c9`.

## Attributed request CPU

Temporary Manager-only instrumentation of `BootstrapManagerRequest`
(thread CPU of the handling thread), 64 Sites, one core, 3 pairs. Not used
for latency claims.

| Per Batch (median of 3) | Baseline | Candidate | Change |
| --- | ---: | ---: | ---: |
| Status request-thread CPU | 20.693 ms | 11.900 ms | **−42.49%** |
| JSON and response construction CPU | 13.762 ms | 5.680 ms | −58.73% |
| Projection CPU | 6.099 ms | 5.263 ms | −13.70% |
| Per-request CPU (median) | 0.824 ms | 0.770 ms | −6.62% |
| Status requests | 15 | 12 | |

Most of the saving comes from serialization and fewer requests; per-request
projection cost changed little. Phases overlap and are not summed. Socket
emission after response construction is NOT_VERIFIED, and there is no
separate copy-only attribution. All six diagnostic runs: 64/64 PASS,
safe-off, reservations NONE, CLI exit 0, zero non-200 responses.

## Targets

| Target (#1787) | Result |
| --- | --- |
| Status response bytes ≥50% reduction | MET: 59.61–72.33% |
| Status GET p95 ≥50% reduction | MET: 59.43–88.00% |
| Zero observation timeouts in acceptance samples | MET for candidate (0/18 runs); baseline 1/18 |
| Attributed server CPU ≥30% reduction | MET: 42.49% per Batch; per request only 6.62% |
| Toward 15% matched 48-Site Batch Time | NOT MET: −0.45% (0.15 core), +0.28% (1 core) |
| 100% PASS and Mock SAFE_OFF; no correctness/recovery regression | MET in all runs and suites below |

## Verification (S01–S07)

- **S01** Request phases attributed (initial diagnostics, History): the
  dominant delay was Batch-lock wait (max 7,897 ms), not projection
  (max 98.5 ms) or serialization (max 99.0 ms). The ablation confirms it
  causally. Socket emission NOT_VERIFIED.
- **S02** Final 64-Site body: units 151,352 B, top-level attempts 41,984 B,
  current_run 8,365 B (sets overlap). Console uses attempts, current_run and
  Cycle receipts, so those fields stay on detail; only the CLI progress loop
  uses the observation view.
- **S03/S04** Implemented as above. The CLI keeps post-acceptance
  reconciliation, Batch/Job identity, UNKNOWN handling and no blind resend.
- **S05** The existing SSE stream is bounded invalidation, not receipt
  delivery or replay; reconnect resynchronizes from authoritative REST. The
  CLI keeps REST polling: SSE would not remove the authoritative read, and a
  new stream is out of scope. Manager SSE transport (2 passed) and Console
  invalidation/reconnect/in-flight/coalescing/abort tests (4 passed) rerun.
- **S06** Affected suites (Batch coordinator, targets, lanes, repeat; Manager
  invalidation and ASGI; CLI program and cli): **409 passed, 1 skipped**,
  252.31 s. They cover restart/recovery, UNKNOWN, no resubmission, lane
  ownership and reservation release, plus the new lock tests: queued reader
  not overtaken, observation flood does not starve writers, interrupted
  waiter does not strand the next owner, plan lookup without unrelated Run
  projection, observation keeps counters without mutating receipts. REST
  stub suite 18 passed. Reentrancy is exercised by the existing nested
  coordinator paths.
- **S07** The 36-run matrix, ablation, CPU attribution, exact-HEAD CI and
  Gate 2 preflight (recorded in PR #1802).

## LOC (vs main)

Source +143 / −44 (net +99), tests +260 / −6 (net +254), docs +197 / −0.
The only new file is this README.

## History

- The initial diagnostic source was `464b24b999605cc4be28f6179f4f51137e4a449b`;
  the baseline was rebound to main after #1779 (`0a976cce`). Earlier pilots
  are single samples and are not acceptance evidence.
- Releasing the Batch lock while waiting for workflow, then retrying the
  joint acquisition: lower successful-read p95 but more timeouts (3 vs 8;
  2 vs 3 CLI failures). Removed.
- FIFO-only lock: three 64-Site pairs still had a CLI timeout
  (baseline `[0,0,5]`, candidate `[5,0,0]` exits). Replaced by role
  alternation.
- `Condition.notify_all` FIFO: higher CPU than single-waiter Event handoff.
  Removed.
- Harness failures retained, not samples: independent launchers exceeded
  512 MiB (OOM), image/import mismatches, a nested-policy HTTP 400 before
  admission.

Raw logs and credentials are not published; result digests above bind the
local evidence.
