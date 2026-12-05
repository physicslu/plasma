# PERF-03R session checkpoint (2026-12-05)

Temporary handover for [PR #1658](https://github.com/physicslu/plasma/pull/1658); remove from the final production deliverable after the next session incorporates its evidence. Statuses below are evidence based, not Gate 2 approval.

## A. Execution context

- Worktree: `/storage/projects/plasma/worktrees/perf03r-ppu-communication`; branch `agent/perf03r-ppu-communication`.
- Reviewed parent HEAD: `2ed6fca723e3082040f738bf7c37f6ef65776646`; tested implementation commit: `3806fdb25a7c64704c969ea4e84030d4af903480`; HTTP 202 envelope fix commit: `b52beff58be8fa9817aaf5a3570fe9c933275e14`; PR base and latest checked `origin/main` at the earlier checkpoint: `9abdae07770e22c9bfb0051f2e59aabaad8091af`. Check current PR/main/CI before later work; this bounded Step 2 did not recheck them.
- Gate 1 scope remains CR-01–CR-05, R01–R06, M01–M10, host-only A/B/C B01–B05 qualification and Gate 2 preflight. The owner divided work into three batches; this is an early Batch 1 checkpoint, not a completed batch.
- Applicable instructions: `AGENTS.md`, `docs/development/plasma-development-common.md`, `plasma-manager.md`, `plasma-embedded.md`, `plasma-web.md` (as applicable), and `docs/architecture/web-rest-api-contract.md`. Existing-first, replace-by-default, anti-resurrection, delta verification; durable-before-send, UNKNOWN/no blind resubmit, two approval gates. Owner forbids merge, deployment, installed Control Station restart, hardware/FPGA/DUT operations, new framework/PR/gate.

## B. Completion matrix

| Item | Status | Evidence / remaining work |
| --- | --- | --- |
| CR-01 | IN_PROGRESS | Explicit pre-runtime rejection marker; post-dispatch HTTP 400/500/timeout becomes UNKNOWN. Focused fault tests pass; full matrix/exact-head CI pending. |
| CR-02 | IN_PROGRESS | Fake runtime rejects before queue; contradictory ACK is separate test. Full execution/worker trace matrix pending. |
| CR-03 | IN_PROGRESS | Strict site/job/accepted/state/rejection checks and fault matrix; `ok:true` HTTP 202 envelope check and three invalid-envelope faults passed in Section E Step 2. Remaining CR-03 acceptance is outside this checkpoint. |
| CR-04 | IN_PROGRESS | Bounded 75 ms gather, follower deadline/UNKNOWN, leader wakeup, reservation check, concurrent cases. Timing selection and wider concurrency matrix pending. |
| CR-05 | PASS (focused acceptance) | Grouped intent is persisted once before any POST with all Job IDs present; injected run journal write failure sends no command and latches journal failure; grouped accepted ACK is the second write. Atomic temp-file write/flush/fsync/replace and batch-start journal failure/recovery remain intact. Nonterminal progress updates do not persist. See Section E Step 3 evidence. |
| R01 | IN_PROGRESS | Simultaneously ready 8×8 barrier test passed; unsynchronized 8×8 fragmented. Full runtime/acceptance and retry/repeat/stop trace pending. |
| R02 | NOT_STARTED | One periodic status producer per PPU and zero site/job REST polling still required. |
| R03 | NOT_STARTED | Terminal evidence acknowledgment/retirement and payload bound still required. |
| R04 | NOT_STARTED | Persistent controller log reconstruction still required. |
| R05 | NOT_STARTED | Existing timeout/restart-aborted receipt work predates this commit; remaining recovery/retention matrix not checked here. |
| R06 | NOT_STARTED | No A/B/C B01–B05 qualification yet. |
| M01 | PASS | Checked worktree, PR/base/main, AGENTS/domain contracts and old-head CI. |
| M02 | IN_PROGRESS | CR-01–03 code and focused tests; incomplete acceptance. |
| M03 | IN_PROGRESS | CR-04–05 code and focused tests; incomplete acceptance. |
| M04 | IN_PROGRESS | R01 conditional 8×8 trace; broader acceptance pending. |
| M05–M10 | NOT_STARTED | R02–R06, full regression, benchmark, docs/CI and Gate 2 preflight. |

## C. Implementation and known issues

- Implementation commit changes 13 files, +583/−76 LOC, 0 new files. `software/python/plasma_manager/programming.py`: `_dispatch_job_command` at ~2019 handles grouped durable intents, send boundary, per-site admission and UNKNOWN; `_persist_locked` at ~513 is the existing journal mechanism. Group creation/follower wait lives in the same file near `_submission_groups`.
- `software/python/plasma_web/gateway.py`, `gateway_base.py`: `submission_state: not_dispatched` is emitted only before runtime dispatch; `software/python/plasma_server/server.py` and `site_manager.py` distinguish rejected-before-enqueue from accepted jobs. `docs/architecture/web-rest-api-contract.md` documents markers.
- Tests modified: `test_bundle_programming_workflow.py`, `test_client_server.py`, `test_programming_batch_coordinator.py`, `test_programming_batch_lanes.py`, `test_programming_batch_targets.py`, `test_programming_site_admission.py`, `test_web_gateway.py`.
- Corrected false assumptions: HTTP 400 alone does not prove no admission; mutated accepted response is not a real runtime rejection; barrier-synchronized readiness is a condition of the one-command-per-PPU target. An unsynchronized 8×8 trial split commands, e.g. ppu0 `[2,1,1,1,1,1,…]`, ppu3 `[1,3,2,1,1]`; retain this adverse observation for R06 rather than claim B04 passed.
- **Section E Step 2 completed by AGY in `b52beff58`:** `programming.py` requires an HTTP 202 JSON object with `ok is True` before reading `admissions`; valid fake responses in `test_programming_batch_targets.py`, `test_programming_batch_lanes.py`, and `test_programming_site_admission.py` now include `ok:true`. The existing fault injection covers missing `ok`, `ok:false`, and a non-object envelope, asserting UNKNOWN, one POST, and no resubmission. This session inspected the commit and reran the seven-file regression.
- **Preserved pre-existing dirty worktree:** `programming.py` and `programming_batch.py` contain separate uncommitted persistence changes (+16/−18 lines combined as observed before this handover edit). They were neither modified nor committed in Section E Step 2. The regression below ran with these changes present, so it is working-tree evidence rather than a clean exact-HEAD result.
- **Section E Step 3 / CR-05 acceptance completed:** reused `test_grouped_intents_persist_once_before_any_network_send` (multi-Site group: exactly one intent persistence before POST; every command Job ID is already in the journal; injected first write failure leaves the prior journal parseable, makes no POST, and sets `RUN_JOURNAL_OSError`; successful group has exactly two writes: intent then ACK). Reused lane tests for both batch/run journal failure, restart from `starting` to `OUTCOME_UNKNOWN` with no resubmit, and live nonterminal progress projection remaining absent from the stored batch journal. Source inspection confirmed run journal temp write → flush → `fsync` → atomic `os.replace`; existing recovery/latch contract was not changed. Focused rerun with the preserved dirty worktree: 8 passed in 2.81 s (process elapsed 3.29 s), exit 0; command and raw console log are recorded below and at `/tmp/perf03r-cr05-focused.log`. No missing CR-05 fault injection or defect was found; no CR-05 code/test change was needed.
- Still open: untested remaining CR fault cases and R01 acceptance; R02–R06 implementation, benchmark, latest-head CI. The 75 ms gather setting is unqualified.

## D. Verification evidence

- Measured on implementation commit `3806fdb25`: `UV_CACHE_DIR=/tmp/plasma-uv-cache PYTHONPATH=software/python uv run --no-project --with pytest --with pytest-asyncio --with PyYAML python -m pytest -q software/python/tests/test_programming_batch_lanes.py software/python/tests/test_programming_batch_targets.py software/python/tests/test_bundle_programming_workflow.py software/python/tests/test_programming_batch_coordinator.py software/python/tests/test_client_server.py software/python/tests/test_web_gateway.py software/python/tests/test_programming_site_admission.py` → **430 passed, 25 subtests passed, 91.75 s**. `git diff --check` passed. Console result is in this session transcript; no separate raw test log file was persisted. Test source and failure assertions are in the listed files.
- Section E Step 2 rerun on `b52beff58` with the preserved dirty worktree: the same seven-file command above → **433 passed, 25 subtests passed in 85.28 s** (process elapsed 85.81 s), exit 0. The final pytest output was `433 passed, 25 subtests passed in 85.28s (0:01:25)`; the temporary raw console log is `/tmp/perf03r-section-e-step2-pytest.log`. The extra three cases are the invalid-envelope faults. Host-only mock evidence; no hardware or exact-HEAD CI claim. `git diff --check` passed before the run.
- Section E Step 3 focused CR-05 command: `UV_CACHE_DIR=/tmp/plasma-uv-cache PYTHONPATH=software/python uv run --no-project --with pytest --with pytest-asyncio --with PyYAML python -m pytest -q software/python/tests/test_programming_batch_targets.py::test_grouped_intents_persist_once_before_any_network_send software/python/tests/test_programming_batch_lanes.py::test_journal_failure_never_submits_peer_or_retry software/python/tests/test_programming_batch_lanes.py::test_crash_boundary_without_run_answer_never_resubmits software/python/tests/test_programming_batch_lanes.py::test_every_running_site_reports_its_own_progress` → **8 passed in 2.81 s** (process elapsed 3.29 s), exit 0. Raw console log: `/tmp/perf03r-cr05-focused.log`. Host-only test evidence; run with the two pre-existing uncommitted Manager files present.
- Earlier focused runs: 421 passed, 1 skipped, 3 deselected for workflow/repeat-related suite; reservation invalidation, stop during gather, slow PPU, grouped persistence and crash boundary focused cases each passed. These predate the exact implementation commit; reuse only where source and test inputs are unchanged.
- Failed observation: unsynchronized 8 PPU×8 Site one-command expectation failed due to gather fragmentation; replaced by explicit simultaneously-ready barrier test, which passed. This does not qualify real B04 timing. Old PR HEAD Python PS source CI `47458195920` failed (six tests tied to prior fake single-job assumption); old-head batch-stress `47458195984`, route-contracts `47458195944`, Z2 PS release `47458195867` succeeded. None qualifies the new HEAD.
- Benchmark B01–B05 A/B/C: **NOT_RUN**; raw samples and all mandatory metrics: **NOT_VERIFIED**. Full exact-head CI and Gate 2 preflight: **NOT_RUN**. No physical hardware/deployment evidence.

## E. Resume instructions

1. Start from the current branch HEAD; read this document and `git status --short`, preserving the local `programming.py` and `programming_batch.py` diffs. Verify latest PR/main/CI and applicable contracts before later work.
2. **Completed in Section E Step 2:** AGY's `b52beff58` has the `ok:true` envelope check, three fake-response fixes, and invalid-envelope fault injection; the seven-file regression passed as recorded in section D. Preserve the two unrelated uncommitted Manager files for their owner.
3. **Completed in Section E Step 3:** focused CR-05 grouped persistence acceptance passed as recorded in section D. No changes were required; continue only with the separately scoped remaining Batch 1 work.
4. Finish Batch 1 CR fault matrix and R01 actual trace. In particular measure unsynchronized readiness, 1/2/4/8 sites, journal failures, repeat/retry/stop, response loss, worker queue/execution counts. Then commit a complete Batch 1 checkpoint and update PR description.
5. Batch 2: use existing `FleetAggregator`, `FleetPoller`, `FleetObservationStore` for R02; then existing registry/journal/recovery for R03. Batch 3: R04 logs, R05 receipts/retention, R06 isolated host-only A/B/C benchmark; run latest-head regression/CI and Gate 2 preflight. Reuse the earlier evidence only under its stated source and worktree conditions; rerun impacted checks.
6. Save raw benchmark traces/results and adverse samples in a concise repository evidence path before any performance claim. Do not use old-head CI as new-head evidence.

## F. Hard boundaries

Same PR #1658 only. No new PR, approval gate, merge, deployment, installed Control Station restart, physical PPU/Z2/FPGA/DUT operation, real erase/program/verify, PPU batch scheduler, new framework, or scope reduction. Gate 2 remains **NOT READY**.
