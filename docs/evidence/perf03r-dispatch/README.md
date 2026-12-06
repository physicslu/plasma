# PERF-03R PPU communication: evidence record

This is the final evidence record for [PR #1658](https://github.com/physicslu/plasma/pull/1658) (Gate 1 scope CR-01–CR-05, R01–R06, M01–M10). It replaces the temporary root `PERF-03R-HANDOVER.md`.

**Scope.** Everything here is host-only software evidence: unit tests, the in-process Manager, a fake EventGateway PPU timing model, and Hosted CI. No PPU, Z2, FPGA or DUT was operated, nothing was deployed, and nothing was merged. SAFE_OFF here means the verified SAFE_OFF field of a mock receipt; it is not physical electrical evidence.

## Completion matrix

| Item | Status | Evidence |
| --- | --- | --- |
| CR-01–CR-03 | PASS | Trusted pre-dispatch rejection stays definite. Any post-dispatch fault, timeout, malformed HTTP 202 or a missing `ok:true` latches UNKNOWN, with no resubmit. Covered by focused fault injection and the full regression. |
| CR-04 / R01 | PASS (conditional) | Simultaneously ready Sites on one PPU share one command and one Image transfer. Unsynchronized readiness fragments (see R06 `jobs_per_command_mean`), which is recorded as an adverse observation and was not hidden with a barrier. |
| CR-05 | PASS | A grouped intent is persisted once before any POST; a journal failure sends nothing. |
| R02 | PASS | One background Status producer per PPU (`status_producer_count` 8 in B04/B05 C, against 65–70 in A). Job lanes consume the shared observation. |
| R03 | PASS | `POST /api/jobs/<id>/evidence-ack` runs after trusted verification and Controller-durable debug backup, and retires only the Status broadcast. At the PPU it is classified `site.job.submit` (see `c1031ceb6` below). |
| R04 | PASS | Daily Controller `programming-history/{records,logs}/YYYY-MM-DD.*`, independent of PPU and Batch retention. |
| R05 | PASS | PASS receipts have a 7-day TTL and acknowledged abnormal receipts 30 days. Caps are 10000 receipts / 1 GiB, with permanent replay tombstones and backpressure when nothing can be cleaned safely. Active, unacknowledged, UNKNOWN and unsafe receipts are never cleaned. Admission cost is O(live receipts) through the receipt index. |
| B05 race (R05/R06) | FIXED | Lifecycle protection by Run lane hold, described below. |
| R06 | PASS (C), with adverse observations | 69 SHA-pinned samples; tables below. |
| M01–M10 | PASS | The full regression, docs/API contract, exact-HEAD CI and Gate 2 preflight are in the PR description. |

## B05 root cause and fix (Run lifecycle protection)

**Cause.** Manager run-journal pruning (`MAX_RUNS_RETAINED`) protected a Run only while its outcome was None, UNKNOWN or ACK-pending. When the PPU evidence ACK was confirmed before the owning Batch lane had read the terminal Run, a prune at the retention boundary could drop that Run. The lane then hit `ProgrammingError` 404, which surfaced as `SHARED_CONTROL_FAILURE_BATCH_UNEXPECTED_ProgrammingError` and made the Batch OUTCOME_UNKNOWN. Baselines A and B fail the same way (below). In short, **an evidence ACK does not mean the Manager Run may be dropped.**

**Fix.** The fix reuses the Run, Batch attempt, ownership and journal mechanisms.

- A Batch-owned Run (`plan.execution_owner_id`) is `lane_held` until a durable `lane_released` flag is set, and pruning skips held Runs.
- The lane releases its attempt Runs only after `_settle_cycle` has persisted the Cycle ledger and Controller archive, or after a blocked dispatch was recorded, or after the final Batch journal write succeeded.
- On restart, interrupted Batches are closed from their held Runs first, and only Runs of finished owners are released.
- The first in-flight ACK of a finished Site is claimed atomically with its terminal write. It is never sent twice and is not counted as admission backlog. A lost ACK still counts.
- Retention limits and transaction safety are unchanged.

**Focused tests** (`test_programming_batch_lanes.py`) cover:

- ACK before lane consumption, for both Stop and no-Stop;
- restart between the ACK and lane consumption;
- UNKNOWN and unacknowledged Runs never being retired;
- the multi-cycle retention boundary (16 Runs / 2 Batches);
- an in-flight ACK not counting as backlog and never being sent twice;
- a lost ACK remaining backlog.

`test_client_server.py::test_admission_cost_is_bounded_by_live_receipts_not_history` covers the receipt index.

**Follow-up defects found by B05 and Hosted CI, each fixed with a focused test:**

- **GET starvation.** Batch Status read the workflow lock once per Site; it now reads once. `_settle_cycle` held the coordinator lock while fsyncing the archive; the append now runs outside the lock, and the directory is fsynced only when a file is created.
- **PPU admission and Status cost grew with receipt history.** A receipt index fixes it (`0cfcac26e`).
- **`c1031ceb6`.** The PPU controller admission did not classify the R03 ACK route, so every signed ACK got 403 `CONTROLLER_OPERATION_UNCLASSIFIED`. The 64-run backlog then BLOCKED the next Batch, as seen in Mock CD render runtime run `47657233320`. The route is now classified `site.job.submit`, which is refused in RECOVERY_ONLY and so keeps the evidence retained. The G13 inventory test and the P2A-2 route table were updated.

## R06 benchmark

- **Versions.**
  - A = PERF-02 `380c5764b77dd7b41a1b7326b22e6a7070c58d53`.
  - B = PERF-03 `0570c21afaf87387cd5430709493c15f765df41a`.
  - C = `192dc8d94266b86c3a27460ab09629299f3e0d5b`. Its `software/` and `controller/` trees are identical to the final merge HEAD; the later merge of main changed only CI and OpenOCD-qualification files.
  - Every sample ran from a clean tree (`source_dirty` false) with harness SHA256 `964479c0…a23`.
- **Driver.** [`benchmark.py`](benchmark.py) runs the real Manager engine, journals, Controller archive and loopback HTTP GET (2 s client timeout). The PPU is the native host EventGateway with a 50 ms mock Job. There is no forced synchronization barrier.
- **Host.** Linux 6.8 x86_64, 12 CPUs, Python 3.12. The campaign ran 2026-12-06 16:43–16:59 UTC on an otherwise idle host, interleaved A/B/C with a fresh process per sample.
- **Workloads.** B01 = 1×1, B02 = 1×8, B03 = 8×1 and B04 = 8×8 PPU×Site, 5 samples each. B05 = 8×8 × 40 cycles, 3 samples, with test limits `MAX_RUNS_RETAINED=16`, `MAX_BATCHES_RETAINED=2` and a PPU receipt cap of 16. Product defaults are unchanged.
- **Raw data.** `/storage/projects/plasma/evidence/perf03r-r06-benchmark/raw/` (69 JSON files plus logs). Manifest `MANIFEST.sha256` has SHA256 `9b8eab54…74d5`. The summary is [`r06-summary.json`](r06-summary.json), copied from `summary.json`, SHA256 `d920940a…70be`; it lists every file's SHA256 and failure. Two earlier campaigns ran on older code and are kept as `superseded-run{1,2}-raw`; they are not used here.

### Pass / fail per sample

| Workload | A | B | C |
| --- | --- | --- | --- |
| B01–B03 | 15/15 | 15/15 | 15/15 |
| B04 | 3/5: 2 failed on Manager GET timeout | 1/5: 4 failed on Manager GET timeout | **5/5**, 0 GET errors |
| B05 | 0/3: Batch OUTCOME_UNKNOWN, `SHARED_CONTROL_FAILURE_BATCH_UNEXPECTED_ProgrammingError` | 0/3: same failure | **3/3**: 2560/2560 Jobs PASS, SAFE_OFF verified, no duplicate execution or blind resubmit, 0 GET errors |

In the A/B B04 failures every transaction still completed correctly (64/64 PASS, SAFE_OFF). The failure is the GET latency bound only.

### Findings, including adverse ones

- **B04 end-to-end.** C has a median of 5.39 s (5.22–5.54), A 4.87 s and B 6.75 s (one passing sample). C is about 20% faster than B but **about 10% slower than A** on this mock. C adds a 75 ms gather window and per-Site evidence/ACK durability work; A has no terminal evidence lifecycle, no daily archive and no lane hold. The exploratory target of ≤15 s is met by all three.
- **Communication load in B04, C against A.**
  - Status requests: 413 vs 1341.
  - Status producers: 8 vs 68.
  - Image transfers: 45 vs 64.
  - Journal writes: 869 vs 1234.
  - Journal bytes: 226 MB vs 268 MB.
  - Resource Identity resolutions: 413 vs 1270.
- **Fragmentation persists without readiness synchronization.** B04 C sends 45 commands (1.42 Jobs per command) instead of 8. This is the adverse R01 observation; one command per PPU holds only for simultaneously ready Sites.
- **`duplicate_terminal_evidence_count`.**
  - C: 429 in B04 and about 2681 in B05.
  - B: 2472.
  - A: 0, because it has no terminal evidence in Status.
  - Pending evidence is repeated in Status until its ACK lands, within the bounded 16/Site, 32/PPU, 512 KiB projection.
- **B05 C resource growth.**
  - The Manager journal is rewritten whole, so `journal_serialized_bytes` reaches about 10.2 GB across 34k writes over 40 cycles.
  - The Controller daily history grows by about 32.8 MB, which is legal and is not subject to PPU retention.
  - PPU retained receipts stay at the cap of 16 per PPU (128 in total), with 2432 tombstones.
  - Peak RSS is about 325 MB.
  - Journal compaction is out of PERF-03R scope (no unrelated optimization) and is recorded here as an observation.
- **Peak mock Job concurrency** is reported as measured: 8 in B04 C and up to 16 in B05 C as cycles overlap, against 5 in A.

### Metrics: median (min–max) over passing samples

The 22 mandated metrics and supporting fields, as recorded by the driver. `journal_lock_wait_s` is summed across threads. `manager_get_timeout_rate` is computed over passing samples; failing samples are listed above.
#### B01

| | A (5/5 pass) | B (5/5 pass) | C (5/5 pass) |
| --- | --- | --- | --- |
| `batch_e2e_s` | 0.111 (0.111–0.115) | 0.137 (0.113–0.139) | 0.133 (0.114–0.135) |
| `controller_cycle_history_bytes` | 1728 | 1774 | 1774 |
| `controller_history_growth_bytes` | 0 | 0 | 12719 |
| `cpu_usage_percent` | 29.2 (28.4–30.1) | 36 (35.1–37.3) | 32.6 (31.5–34) |
| `dispatch_delay_median_s` | 0.00184 (0.00165–0.00221) | 0.0019 (0.00166–0.00221) | 0.00193 (0.0018–0.00282) |
| `duplicate_terminal_evidence_count` | 0 | 3 (2–3) | 0 |
| `first_job_start_s` | 0.0251 (0.0231–0.0298) | 0.0265 (0.0258–0.0309) | 0.022 (0.0178–0.023) |
| `gather_window_s` | 0 | 0 | 0.075 |
| `image_encoding_count` | 1 | 1 | 1 |
| `image_transfer_bytes` | 25024 | 25024 | 25024 |
| `image_transfer_count` | 1 | 1 | 1 |
| `job_throughput_per_s` | 9 (8.71–9.01) | 7.29 (7.22–8.85) | 7.5 (7.41–8.79) |
| `jobs_per_command_mean` | 1 | 1 | 1 |
| `journal_lock_wait_s` | 0.0195 (0.0177–0.0213) | 0.0194 (0.015–0.0209) | 0.00731 (0.0055–0.0133) |
| `journal_persistence_s` | 0.041 (0.0357–0.0424) | 0.0382 (0.0354–0.043) | 0.0334 (0.0325–0.0355) |
| `journal_serialized_bytes` | 102751 | 91942 | 81400 (81393–81400) |
| `journal_write_count` | 25 | 23 | 18 |
| `manager_get_latency_median_s` | 0.000962 (0.000862–0.00108) | 0.00105 (0.000792–0.00131) | 0.000893 (0.000847–0.00105) |
| `manager_get_timeout_rate` | 0 | 0 | 0 |
| `peak_actual_mock_job_concurrency` | 1 | 1 | 1 |
| `post_batch_verification_settle_s` | 5.24e-07 (4.05e-07–8.12e-07) | 4.67e-07 (4.14e-07–5.13e-07) | 4.43e-07 (3.68e-07–4.89e-07) |
| `ppu_command_count` | 1 | 1 | 1 |
| `ppu_receipt_storage_growth_bytes` | 3214 | 3260 | 3499 |
| `ppu_receipts_retained` | 1 | 1 | 1 |
| `ppu_replay_tombstones` | 0 | 0 | 0 |
| `resource_identity_resolution_count` | 8 | 13 (11–13) | 8 |
| `rss_end_kib` | 42644 (42600–42688) | 42924 (42892–42948) | 43164 (43124–43244) |
| `rss_peak_kib` | 42032 (42028–42156) | 42324 (42072–42448) | 42484 (42368–42764) |
| `status_producer_count` | 2 | 2 | 1 |
| `status_request_count` | 11 | 13 (11–13) | 8 |
| `terminal_evidence_bytes` | 2561 | 10336 (7752–10336) | 2584 |

#### B02

| | A (5/5 pass) | B (5/5 pass) | C (5/5 pass) |
| --- | --- | --- | --- |
| `batch_e2e_s` | 0.31 (0.294–0.324) | 0.374 (0.371–0.388) | 0.322 (0.311–0.335) |
| `controller_cycle_history_bytes` | 13824 | 14192 | 14192 |
| `controller_history_growth_bytes` | 0 | 0 | 102135 (101847–102326) |
| `cpu_usage_percent` | 56.4 (53.8–57.4) | 90.2 (88.3–95.6) | 72.5 (71.6–74.1) |
| `dispatch_delay_median_s` | 0.012 (0.0105–0.0141) | 0.0179 (0.0142–0.0247) | 0.0197 (0.0157–0.0231) |
| `duplicate_terminal_evidence_count` | 0 | 91 (82–93) | 10 (6–12) |
| `first_job_start_s` | 0.0505 (0.0431–0.0706) | 0.0518 (0.0492–0.0638) | 0.0573 (0.0538–0.0613) |
| `gather_window_s` | 0 | 0 | 0.075 |
| `image_encoding_count` | 8 | 8 | 1 |
| `image_transfer_bytes` | 200192 | 200192 | 25024 |
| `image_transfer_count` | 8 | 8 | 1 |
| `job_throughput_per_s` | 25.8 (24.7–27.2) | 21.4 (20.6–21.6) | 24.9 (23.8–25.8) |
| `jobs_per_command_mean` | 1 | 1 | 8 |
| `journal_lock_wait_s` | 2.67 (2.47–2.76) | 2.69 (2.38–2.73) | 1.31 (0.95–1.4) |
| `journal_persistence_s` | 0.319 (0.314–0.323) | 0.361 (0.347–0.366) | 0.224 (0.219–0.237) |
| `journal_serialized_bytes` | 4780246 (4624286–4820761) | 4310304 (4251267–4329860) | 3339228 (3233795–3354925) |
| `journal_write_count` | 167 (163–168) | 156 | 102 |
| `manager_get_latency_median_s` | 0.00913 (0.00405–0.0132) | 0.00434 (0.0037–0.0107) | 0.00196 (0.0019–0.00217) |
| `manager_get_timeout_rate` | 0 | 0 | 0 |
| `peak_actual_mock_job_concurrency` | 4 (3–5) | 4 (3–5) | 8 |
| `post_batch_verification_settle_s` | 5.62e-07 (4.27e-07–8.17e-07) | 5.36e-07 (4.74e-07–5.57e-07) | 5e-07 (3.48e-07–6.23e-07) |
| `ppu_command_count` | 8 | 8 | 1 |
| `ppu_receipt_storage_growth_bytes` | 25712 | 26080 | 27992 |
| `ppu_receipts_retained` | 8 | 8 | 8 |
| `ppu_replay_tombstones` | 0 | 0 | 0 |
| `resource_identity_resolution_count` | 31 (30–32) | 42 (41–43) | 18 (15–19) |
| `rss_end_kib` | 45948 (45816–46196) | 47396 (47300–47776) | 48036 (47480–48116) |
| `rss_peak_kib` | 45484 (45364–45612) | 46928 (46804–47188) | 47244 (46852–47496) |
| `status_producer_count` | 9 (8–9) | 9 | 1 |
| `status_request_count` | 50 (45–51) | 42 (41–43) | 18 (15–19) |
| `terminal_evidence_bytes` | 20488 | 255816 (232560–260984) | 46512 (36176–51680) |

#### B03

| | A (5/5 pass) | B (5/5 pass) | C (5/5 pass) |
| --- | --- | --- | --- |
| `batch_e2e_s` | 0.375 (0.357–0.385) | 0.45 (0.428–0.452) | 0.385 (0.382–0.407) |
| `controller_cycle_history_bytes` | 13824 | 14192 | 14192 |
| `controller_history_growth_bytes` | 0 | 0 | 102326 (102038–102421) |
| `cpu_usage_percent` | 71.5 (70.3–72.3) | 81.4 (80.6–82.4) | 88.9 (87.8–89.9) |
| `dispatch_delay_median_s` | 0.0138 (0.011–0.0166) | 0.0177 (0.0152–0.0203) | 0.00819 (0.00591–0.0153) |
| `duplicate_terminal_evidence_count` | 0 | 39 (35–42) | 6 (5–7) |
| `first_job_start_s` | 0.0975 (0.0727–0.118) | 0.123 (0.105–0.126) | 0.0799 (0.0704–0.0937) |
| `gather_window_s` | 0 | 0 | 0.075 |
| `image_encoding_count` | 8 | 8 | 8 |
| `image_transfer_bytes` | 200192 | 200192 | 200192 |
| `image_transfer_count` | 8 | 8 | 8 |
| `job_throughput_per_s` | 21.3 (20.8–22.4) | 17.8 (17.7–18.7) | 20.8 (19.7–21) |
| `jobs_per_command_mean` | 1 | 1 | 1 |
| `journal_lock_wait_s` | 3.34 (2.95–3.51) | 4.01 (3.76–4.09) | 2.42 (2.1–2.45) |
| `journal_persistence_s` | 0.376 (0.368–0.384) | 0.421 (0.383–0.429) | 0.344 (0.334–0.358) |
| `journal_serialized_bytes` | 4877899 (4665081–5060207) | 4459379 (4402660–4552859) | 3875788 (3795312–3938576) |
| `journal_write_count` | 171 (167–175) | 163 | 123 |
| `manager_get_latency_median_s` | 0.00614 (0.00405–0.0177) | 0.0118 (0.0085–0.0132) | 0.00991 (0.00706–0.0141) |
| `manager_get_timeout_rate` | 0 | 0 | 0 |
| `peak_actual_mock_job_concurrency` | 5 (4–6) | 5 (5–6) | 7 |
| `post_batch_verification_settle_s` | 4.83e-07 (2.95e-07–5.08e-07) | 5.06e-07 (4.32e-07–6.77e-07) | 5.09e-07 (4.71e-07–5.96e-07) |
| `ppu_command_count` | 8 | 8 | 8 |
| `ppu_receipt_storage_growth_bytes` | 25712 | 26080 | 27992 |
| `ppu_receipts_retained` | 8 | 8 | 8 |
| `ppu_replay_tombstones` | 0 | 0 | 0 |
| `resource_identity_resolution_count` | 128 (120–128) | 135 (125–137) | 96 (95–104) |
| `rss_end_kib` | 47160 (46836–47448) | 48228 (47968–48680) | 49712 (49516–49884) |
| `rss_peak_kib` | 46640 (46228–46896) | 47572 (47440–48088) | 49160 (49028–49420) |
| `status_producer_count` | 16 | 16 | 8 |
| `status_request_count` | 144 (132–148) | 135 (125–137) | 96 (95–104) |
| `terminal_evidence_bytes` | 20488 | 121448 (111112–129200) | 36176 (33592–38760) |

#### B04

| | A (3/5 pass) | B (1/5 pass) | C (5/5 pass) |
| --- | --- | --- | --- |
| `batch_e2e_s` | 4.87 (4.85–4.98) | 6.75 | 5.39 (5.22–5.54) |
| `controller_cycle_history_bytes` | 110592 | 113536 | 113536 |
| `controller_history_growth_bytes` | 0 | 0 | 820160 (820158–820160) |
| `cpu_usage_percent` | 88.7 (87.3–89.1) | 107 | 109 (108–109) |
| `dispatch_delay_median_s` | 0.106 (0.0782–0.162) | 0.114 | 0.316 (0.236–0.336) |
| `duplicate_terminal_evidence_count` | 0 | 2472 | 429 (373–497) |
| `first_job_start_s` | 0.202 (0.167–0.344) | 0.203 | 0.388 (0.296–0.462) |
| `gather_window_s` | 0 | 0 | 0.075 |
| `image_encoding_count` | 64 | 64 | 45 (41–48) |
| `image_transfer_bytes` | 1601536 | 1601536 | 1126080 (1025984–1201152) |
| `image_transfer_count` | 64 | 64 | 45 (41–48) |
| `job_throughput_per_s` | 13.1 (12.9–13.2) | 9.48 | 11.9 (11.6–12.3) |
| `jobs_per_command_mean` | 1 | 1 | 1.42 (1.33–1.56) |
| `journal_lock_wait_s` | 349 (323–351) | 426 | 434 (407–468) |
| `journal_persistence_s` | 5.77 (5.63–5.77) | 7.79 | 6.39 (6.33–6.5) |
| `journal_serialized_bytes` | 268501262 (268214894–272215095) | 266892086 | 226043160 (222462021–226926041) |
| `journal_write_count` | 1234 (1234–1237) | 1227 | 869 (861–875) |
| `manager_get_latency_median_s` | 0.153 (0.0964–0.175) | 0.142 | 0.224 (0.163–0.267) |
| `manager_get_timeout_rate` | 0 | 0 | 0 |
| `peak_actual_mock_job_concurrency` | 5 (5–6) | 8 | 8 (7–12) |
| `post_batch_verification_settle_s` | 5.63e-07 (4.88e-07–8.98e-07) | 4.98e-07 | 5.13e-07 (4.46e-07–5.21e-07) |
| `ppu_command_count` | 64 | 64 | 45 (41–48) |
| `ppu_receipt_storage_growth_bytes` | 205696 | 208640 | 223936 |
| `ppu_receipts_retained` | 64 | 64 | 64 |
| `ppu_replay_tombstones` | 0 | 0 | 0 |
| `resource_identity_resolution_count` | 1270 (1266–1308) | 744 | 413 (394–426) |
| `rss_end_kib` | 105448 (104224–107444) | 110024 | 115740 (110948–118896) |
| `rss_peak_kib` | 106972 (104772–107944) | 111124 | 124116 (123372–133372) |
| `status_producer_count` | 68 (65–70) | 66 | 8 |
| `status_request_count` | 1341 (1340–1379) | 744 | 413 (394–426) |
| `terminal_evidence_bytes` | 163904 | 6553024 | 1271328 (1129208–1449624) |

#### B05

| | A (0/3 pass) | B (0/3 pass) | C (3/3 pass) |
| --- | --- | --- | --- |
| `batch_e2e_s` | — | — | 266 (266–266) |
| `controller_cycle_history_bytes` | — | — | 4547392 |
| `controller_history_growth_bytes` | — | — | 32813022 (32811286–32813320) |
| `cpu_usage_percent` | — | — | 114 (114–114) |
| `dispatch_delay_median_s` | — | — | 0.321 (0.32–0.335) |
| `duplicate_terminal_evidence_count` | — | — | 2681 (2531–2716) |
| `first_job_start_s` | — | — | 0.433 (0.402–0.473) |
| `gather_window_s` | — | — | 0.075 |
| `image_encoding_count` | — | — | 1808 (1784–1824) |
| `image_transfer_bytes` | — | — | 45243392 (44642816–45643776) |
| `image_transfer_count` | — | — | 1808 (1784–1824) |
| `job_throughput_per_s` | — | — | 9.62 (9.61–9.63) |
| `jobs_per_command_mean` | — | — | 1.42 (1.4–1.43) |
| `journal_lock_wait_s` | — | — | 21002 (20864–21014) |
| `journal_persistence_s` | — | — | 306 (304–307) |
| `journal_serialized_bytes` | — | — | 10202401491 (10151925368–10203475979) |
| `journal_write_count` | — | — | 34347 (34299–34379) |
| `manager_get_latency_median_s` | — | — | 0.344 (0.321–0.345) |
| `manager_get_timeout_rate` | — | — | 0 |
| `peak_actual_mock_job_concurrency` | — | — | 16 (13–16) |
| `post_batch_verification_settle_s` | — | — | 0.0101 (5.05e-07–0.0103) |
| `ppu_command_count` | — | — | 1808 (1784–1824) |
| `ppu_receipt_storage_growth_bytes` | — | — | 1201792 |
| `ppu_receipts_retained` | — | — | 128 |
| `ppu_replay_tombstones` | — | — | 2432 |
| `resource_identity_resolution_count` | — | — | 3714 (3654–3727) |
| `rss_end_kib` | — | — | 323192 (320916–324140) |
| `rss_peak_kib` | — | — | 324688 (322852–325836) |
| `status_producer_count` | — | — | 8 |
| `status_request_count` | — | — | 3714 (3654–3727) |
| `terminal_evidence_bytes` | — | — | 13379952 (12989768–13436800) |

## Verification and evidence paths

- **Full Python regression** on `c1031ceb6`: 5267 passed, 14 skipped, 4767 subtests (24 m 29 s). There were two failures.
  - `test_control_station_runtime` is a local uv-venv packaging artifact (no pip; isolated imports). It passes in Hosted *Python PS source tests* on the same source.
  - The 8×8 all-ready fixture missed the 75 ms window once under full-suite load. The fixture now uses a long window, which ends as soon as all eight peers join (`192dc8d94`); the lane file reran with 56 passed.
  - Log: `/storage/projects/plasma/evidence/perf03r-20261206-b05fix/full-regression-c1031ceb6.log`.
- **Mock CD render runtime** (Python 3.12, local reproduction of CI): FAIL before `c1031ceb6` (`render-runtime-312.log`, diagnosis in `render-runtime-dbg*.log`), PASS after (`render-runtime-fixed.log`). Directory manifest: `/storage/projects/plasma/evidence/perf03r-20261206-b05fix/MANIFEST.sha256` (SHA256 `abca61cd…7774`). It also holds the B05 diagnosis smokes and the Web lint/test/build logs.
- **Earlier R01–R05 evidence**: 58 files under `/storage/projects/plasma/evidence/perf03r-20261206-handover/`, listed with SHA256 in its `manifest.json`. Reuse it only for its recorded source.
- **Exact-HEAD Hosted CI** run IDs, rulesets, review threads and mergeability are recorded in the PR description's Gate 2 preflight.
