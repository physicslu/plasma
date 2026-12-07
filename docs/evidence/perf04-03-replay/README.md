# PERF-04-03 — Bounded replay protection evidence (Host-only)

Issue #1665, PERF-04-03 (P0). Gate 1 approved 2026-12-07. Implementation SHA
`a3d87f96f4c1100e55970c7e6cd78991d00fc99c`, base `origin/main`
`f71904b113979b93ec760944111210bb6101e8f5`. Contract:
[Bounded replay protection](../../architecture/web-rest-api-contract.md#bounded-replay-protection-perf-04-03).

Physical PPU/Z2/FPGA/DUT, real Ethernet, real chrony correction and electrical
SAFE_OFF are **NOT_RUN**. Nothing was deployed.

## Problem (baseline measured)

Before this change every retired receipt left a permanent tombstone in the PPU
output root, counted against the 1 GiB cap. On ext4 one tombstone costs
**4403 bytes** (measured on `f71904b11`, 200 tombstones), so the cap is exhausted
after about **240 000 lifetime Jobs**, independent of retention TTLs. At 8 Sites
× 1 Job / 30 s that is about 10 days of production. Then admission is
permanently blocked with `receipt_backpressure`.

## Design (as implemented)

| Item | Decision |
| --- | --- |
| Identity | Existing canonical `job-YYYYMMDD-HHMMSS-xxxxxxxx` (28 bytes, UTC, `new_job_id()`); no Epoch, Sequence or database |
| Window | admit iff `replay_floor ≤ ts`, `now − 900 s ≤ ts ≤ now + 300 s`; then the existing exact-ID duplicate check |
| Basis for 900/300 s | Manager mints the ID immediately before one submit and never resends (UNKNOWN ⇒ no resubmit); 300 s skew allowance + latency; PR #1525 chrony is the UTC basis, unchanged |
| Durable floor | `replay-floor.json`, never decreases; raised by periodic maintenance only, to `min(now, newest admitted ID ts) − 900 s`; fsynced before any prune |
| Prune | only ACK-confirmed receipts/tombstones below the floor; atomic rename to `.pruned-<id>`, crash-resumed at next index |
| Protected | active, unacknowledged, UNKNOWN, unbacked, SAFE_OFF-unverified receipts and corrupt tombstones, regardless of age |
| Rejections | `INVALID_ARGUMENT`, `not_enqueued:true`, `context.job_id_admission` ∈ {NON_CANONICAL, EXPIRED, FUTURE, BELOW_REPLAY_FLOOR}; Manager ⇒ BLOCKED `PPU_JOB_ID_ADMISSION_WINDOW` |
| Legacy IDs | public paths require canonical IDs; only the trusted root Package Action keeps its 32-hex ID with the permanent exact-ID tombstone; existing legacy tombstones are kept |
| Untrusted time | PPU clock behind ⇒ FUTURE; clock ahead alone ⇒ EXPIRED and cannot move the floor; corrupt floor ⇒ fail closed |
| History | Status by ID unchanged; Receipt below floor ⇒ 410 `receipt_expired`; repeated ACK idempotent (record removed only after a verified ACK) |

Entry points: one PPU chokepoint, `SiteManager.enqueue`, reached by the
single submit, the `jobs` envelope (Gateway REST and Manager) and the trusted
Package Action.

## Checks run (all on SWPC, Python 3.12)

| Check | Result |
| --- | --- |
| `pytest software/python/tests --plasma-ci-suite=general` @ `a3d87f96f` | PASS — 4883 passed, 14 skipped, 0 failed |
| `--plasma-ci-suite=batch-stress` | PASS — 3 passed |
| `--plasma-ci-suite=icpn-sqlite` | PASS — 329 passed |
| `utilities/plasmactl/tests` | PASS — 161 passed |
| New focused tests (`test_client_server.py`, `test_web_gateway.py`, `test_programming_batch_targets.py`) | PASS — window/expired/future/same-second/midnight/legacy; floor prune vs protected records; historical replay; PPU clock rollback + restart; lone forward clock jump; corrupt floor; crash during prune; lost-ACK retry; 410 receipt; server `jobs` path not enqueued; Manager BLOCKED, one submission only; 14-day 1344-Job bounded storage |
| Package Action (32-hex, trusted) | PASS — existing `test_opf_s1_programming_package_job.py` |
| B05 rerun (8×8×40, real Manager, `benchmark.py` admission order now includes the window check) | PASS 3/3 — 2560/2560 executions, 2560 SAFE_OFF verified, no duplicate execution, no blind resubmit, 0 errors |
| 30-day capacity, [`capacity.py`](capacity.py), 60 Jobs/h, production caps, simulated clock, tmpfs | see below |

PR #1525 time-sync tests were not rerun (unchanged code; its evidence is reused).

### Capacity (30 simulated days, 43 200 ACKed Jobs, PASS TTL 1 day)

| Source | Admitted | Blocked | Job dirs day 30 | Tombstones day 30 | Storage |
| --- | --- | --- | --- | --- | --- |
| Baseline `f71904b11` | 43 200 | 0 | 43 200 | 41 760 | grows linearly: 17 323 240 B on tmpfs; ≈184 MB on ext4 (41 760 × 4403 B), 1 GiB after ≈5 months at this rate |
| Candidate `a3d87f96f` | 43 200 | 0 | 1 440 (= live receipts) | 0 | flat at 1 162 177 B from day 1 |

The candidate's replay storage is bounded by the live-receipt set plus at most
one 900 s window of pressure-retired tombstones; it no longer depends on
lifetime Job count. In B05 (≈5 min, entirely inside one window) the 2432
tombstones are expected and retained.

## Raw evidence

`<SWPC project root>/evidence/perf04-03-replay/`: `baseline-f71904b11.jsonl`,
`candidate-a3d87f96f.jsonl`, `b05/B05-s{1,2,3}.{json,log}`, `MANIFEST.sha256`.

## Limits

Host-only. The 900/300 s bounds assume Controller and PPU UTC agree within
300 s (PR #1525 is best-effort and does not measure Controller↔PPU offset);
disagreement blocks admission explicitly and never runs a Job. If both clocks
jump forward together and then return, admission stays blocked until real time
passes the floor (safe, by design). Deleting `replay-floor.json` by hand is
equivalent to deleting tombstones.
