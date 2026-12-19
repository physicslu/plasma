# PAL-01: Phase 1 evidence protocol

Status: baseline protocol locked before candidate measurements. Owner Gate 1
approves T01–T07 and A01–A05; T08/T09 implementation excluded.
Before: main f7c658b5e5b24176ad1d65185daaf6eeaf7dfa66, Draft #1831 candidate
24712e1ed2d2219fe7b204dea2cba90e3c40636d. Resnapshot if effective input changes.

- Pair Before/After on the same OS, runner type/image, Python, CPU/memory
  bounds, storage, time setup, settings, seed receipt contents and same
  verified Mock E/P/V bytes. Preserve 8 or 64 concurrent Sites per condition.
  Alternate order and make at least three independent starts per cell; target
  at least 1,024 per-Job admissions per version per cell for tail estimates.
- History: 0, 192, 1,536 terminal receipts per PPU with exact generated
  active/pending/retired counts, bytes and receipt ages published. Calibrate
  these against existing configured caps without raising limits; use separate
  90%-of-limit/over-limit tests for count, bytes, and disk-free conditions.
- ACK: after each completed Batch, exactly two-Batch backlog, and withheld
  for workload duration; persist and validate simulated evidence before ACK.
  An intentionally protected full store must refuse further jobs. Label all
  refusals and slow paths separately; no filtering that hides errors.
- Healthy admission: zero receipt-history enumeration/tree walks.
  Require matching semantics at protected caps. Assess per-run paired
  high-vs-low history P95 (relative increase <=10% as the default
  acceptance, using fixed work and sample sizes). Report P50/P95/P99, raw n,
  every repeat, confidence/noise interval, and throughput. A repeatable growth
  trend, or uncertainty that crosses the limit, is not PASS; increase runs,
  not thresholds.
- A01/A03: sample same PPU/Manager PID and role groups across history levels
  and through rebuild. Record index footprint methodology, active reservations,
  marker/live/ACK/pending counts, RSS on Linux, Windows Working Set and
  Private Bytes separately, CPU, physical disk bytes, IO/stat/write/fsync
  counts with attribution. Leave unavailable accounting as NOT_VERIFIED.
  Confirm no growing inactive reservation set; marker memory tracks retained
  live protections only. Measure startup/index rebuild/recovery peak, enforce
  refusal before validated readiness; corrupt, partial or unreadable state is
  separately tested.
- A02: collect windows overlapping existing maintenance and comparable
  no-maintenance windows; record duration, loop lag, per-request admission and
  status latency, IPC, I/O bursts. Do not trade moving an unbounded pause
  to an event-loop timer for passing the admission microbenchmark.
- A04: inventory exact /receipt readers including runtime/legacy Gateway,
  Manager recovery/ACK, Console history, diagnostics, and READ downloads.
  No deletion until durable Controller evidence/correct ACK and atomic replay
  marker. Prove restart/floor/clock/retry behavior and consumer readiness
  for earlier 410 before enabling early compaction.
- Keep fault and host-only controls separate from physical claims or
  exact Windows MSI acceptance. No native MSI until scoped regressions pass.

## Before: isolated capacity-cost control (not full T01)

From the checkout root:
```sh
PYTHONPATH="$PWD/software/python" python docs/development/pal-01-receipt-admission/probe.py
```

Linux, synthetic unacknowledged successful receipts, no Job dispatch, 128 reads
per point. This intentionally measures OutputManager only, not UI/64-Site/runtime.
Observed before the T02 production edit:

| History | Counted bytes | Startup scan ms | P50 ms | P95 ms | P99 ms | Full capacity scans / admission |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 0 | 0 | 0.124 | 0.005 | 0.008 | 0.017 | 2 |
| 192 | 945,640 | 38.540 | 27.082 | 32.480 | 38.968 | 2 |
| 1,536 | 7,564,840 | 293.108 | 210.797 | 284.967 | 308.779 | 2 |

Running process RSS high-water: 23,496 / 25,544 / 25,544 KiB, not per-case
differential index memory. This smoke control does not establish A01–A03 or
the T06/Windows acceptance matrix.

Tracked mutator inventory: OutputManager owns the Job state/result, readback,
ACK and retirement writes. SiteManager and SiteWorker call it; Gateway's
receipt and download paths read them. The existing PPU split between
`output_root` and `log_root` is unchanged. T02 still needs proof of recovery/tool
ownership before enabling a history-independent shortcut.
