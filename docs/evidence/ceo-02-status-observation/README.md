# CEO-02 Status API observation investigation

Tracking and approved scope: [#1787](https://github.com/physicslu/plasma/issues/1787).
Path 3, manual SWPC Codex. Gate 1 approved; Gate 2 NOT_APPROVED.
Status: **IN_PROGRESS; Gate 2 NOT_READY**. No product candidate or performance
improvement is claimed. No merge, deployment, shared-service restart or hardware.

## Source and measurement boundary

Initial diagnostic source: `464b24b999605cc4be28f6179f4f51137e4a449b`.
Independent branch refreshed to main `1c9fc7f2e12390a40090b2caf81a499674572bfb`;
that delta does not change Manager status projection or serialization.
No unmerged CEO-01 changes were included. Existing image source was refreshed
in isolated local images; explicit source imports prevent older installed Mock
packages from overriding the tested source. Production code remains unchanged.

All live observations use eight independently identified Mock PPUs with the
existing shared-role launcher, STM32F103C8T6, 65,536-byte image, ordered
Erase/Program/Verify, Retry 0, Repeat 1. Effective `cpu.max=15000 100000`,
`memory.max=536870912`. Every accepted run uses one Start and one Batch POST.
Instrumentation is temporary and excluded from performance acceptance claims.

## Observed results

| Run | Sites | GET samples | GET p95 / max | Initial / final body bytes | Outcome |
| --- | ---: | ---: | --- | --- | --- |
| Uninstrumented initial baseline | 32 | 30 | NOT_COMPUTED / 2.903246 s | 17,140 / 110,724 | 32/32 PASS |
| Request-phase diagnostic | 64 | 48 | 7.296308 / 8.296826 s | 33,092 / 211,844 | 64/64 PASS |
| Persistence diagnostic | 64 | 52 | 7.097423 / 9.301597 s | See retained local evidence | 64/64 PASS |

These GET probes used a 10-second request timeout and a one-second interval.
They are not CLI acceptance runs. Both 64-Site probes recorded zero failed or
timed-out reads. All three runs recorded every expected Mock safe-off receipt
and reservation NONE on every used PPU. The 64-Site diagnostics recorded no OOM.
Whole-container memory peaks were 264,503,296 bytes for request attribution;
Manager CPU over the submission/observation window was 4.20 s and 4.37 s for
the two diagnostics. These are not attributed Status-request CPU costs.

Request attribution: Batch-lock wait maximum **7,897.207 ms**, workflow-lock
wait maximum **795.235 ms**, worker dispatch maximum **8,199.312 ms**.
Batch projection maximum **98.541 ms**, JSON serialization maximum
**99.017 ms**, worker queue maximum **97.864 ms**. Response construction is
observable; actual ASGI/socket response emission is NOT_VERIFIED. Durations
overlap and must not be added. Process CPU timers include concurrent threads;
in particular CPU measured during lock waits is not the request's CPU cost.

The second diagnostic timed 339 Batch persistence calls under the Batch lock:
median wall 6.147 ms, maximum wall 397.605 ms, total executing-thread CPU
253.426 ms. No single measured persistence call explains the multi-second
reader wait. Exact lock-holder and scheduling attribution remains in progress.
The established delay is lock acquisition; payload growth alone is not an
established causal explanation.

A third diagnostic recording outer critical sections also completed 64/64 PASS,
64 Mock safe-off receipts and all reservations NONE. Cycle settlement had 39
observed holds over 10 ms, summed 15.933 s, maximum 2.094067 s. Initial attempt
reservation had 45 observed holds over 10 ms, summed 5.7176 s, maximum 301.596 ms.
Status itself held the Batch lock up to 1.104512 s while also acquiring the
workflow lock. These diagnostics perturb scheduling and do not prove a fix.

Final 64-Site body attribution (JSON value bytes, excluding enclosing keys and
separators): units 151,352; top-level attempts 41,984; current_run 8,365;
resource_activation 5,144; time_sync 3,210. Within units, Cycle fields total
83,832 bytes, attempts 41,984 and progress 15,040. These sets overlap.

## Consumers and constraints

CLI `manager_batch` and `watch` use authoritative Batch REST. Console
`getProgrammingBatch` is used by managed programming, factory observation and
diagnostics; the BFF relays it. Current Console consumers read flattened
attempts and current_run as well as per-Site attempts and Cycle receipts.
Cycle History already has a cursor route. Removing those response fields
without updating their consumers would break the current contract.

Existing SSE is bounded invalidation, not receipt delivery or persisted event
replay. Reconnect starts with resync; authoritative Batch REST and cursor-based
Cycle History remain required. Existing regression covers reconnect while a
Cycle completes, cursor recovery after restart and no duplicate submission.
CLI adoption and missed/stale-event evaluation are not yet accepted.

## Progress and remaining acceptance

- S01: request phases measured; exact lock holder, thread scheduling, object
  copying and socket emission attribution incomplete.
- S02: principal payload fields and current consumers identified; lifecycle
  attribution and safe projection design incomplete.
- S03–S04: NOT_RUN; no product changes or timeout/retry/resource-limit increases.
- S05: existing mechanism inspected; executable acceptance pending.
- S06: existing Batch coordinator/targets/lanes/repeat, CLI program and Manager
  invalidation suites: **323 passed, 1 skipped**, one pytest configuration
  warning, 252.09 seconds, exit 0. Production source was unchanged; additional
  delta verification is required for any later implementation.
- S07: matched A/B, three samples per principal comparison, 48-Site and 1-core
  comparator, actual wire bytes, exact-HEAD CI and Gate 2 preflight NOT_RUN.

All improvement targets remain NOT_VERIFIED. Physical qualification NOT_RUN.
Initial Draft CI documentation check failed on the missing documentation index
entry (run 49219040422). The entry is now present; local documentation integrity
PASS over 837 Markdown files. Replacement exact-HEAD CI is pending.
Startup failures were retained: separate full launchers exceeded 512 MiB before
submission (two OOM kills); source/image/import mismatches caused guarded
RECOVERY or admission refusal; a nested-policy request received HTTP 400 before
admission. These are failed harness diagnostics, not performance samples.

Local result SHA256: request diagnostic
`9b737c95e0c8dd0c44d051654854c4256bd9f5ef14c61ffc8b7fcca1e5197c61`;
persistence diagnostic
`d2dc7bf32577cad986258eb15717f770c455305b42985e4edc3b22bca2141d6d`.
Private raw logs and credentials are excluded from publication.
