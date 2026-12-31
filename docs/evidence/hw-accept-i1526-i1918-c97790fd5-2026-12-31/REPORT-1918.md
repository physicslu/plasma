# #1918: slow storage acceptance on the real Z2 (2026-12-31)

**Result: PARTIAL PASS.** Every case that ran on the Z2 behaved as the product rules say: no Job twice, no transaction sent twice, no false PASS. #1918 stays OPEN for the Mock limit and for the points under "Not tested".

## Tested versions and hardware
- Controller: SWPC, main `c97790fd52cb` (CI green). Z2: `0.2.1-2531b3208636`; differs from that main only in Manager files.
- PYNQ-Z2, 2 x STM32F103C8T6 (Sites 1 and 2), SWD 2 MHz, OpenOCD. Same boot during the whole test.
- Reservation file: `/run/plasma-server`, tmpfs. Job output and Bootstrap state: SD card, ext4.
- Slow storage: cgroup v2 `io.max` on the plasma services. Measured: 4 KiB/s = 1 s, 1 KiB/s = 4 s per fsync of 4 KiB; without limit 0.01 to 0.08 s. No product timeout or safety rule was changed.

## Load and latency (STATUS in ms, 4 reads per second)
| Group | Batches | Site results | Batch s (min-max) | longest Job ms | longest write ms | STATUS n / failed | P50 | P95 | P99 | max |
|---|---|---|---|---|---|---|---|---|---|---|
| baseline | 10 | 20/20 PASS | 17.2-18.2 | 9044 | 44 | 714 / 0 | 25.7 | 46.9 | 60.8 | 108 |
| Runtime 4 KiB/s | 5 | 10/10 PASS | 28.2-32.2 | 8753 | 1772 | 609 / 0 | 21.8 | 41.5 | 55.4 | 127 |
| Runtime 1 KiB/s | 5 | 10/10 PASS | 73.3-89.3 | 8334 | 15835 | 1681 / 0 | 19.0 | 25.6 | 37.0 | 109 |
| all services 4 KiB/s | 5 | 10/10 PASS | 33.2-36.2 | 12437 | 1775 | 685 / 0 | 20.6 | 36.0 | 53.0 | 93 |
| final baseline | 5 | 10/10 PASS | 17.2-18.2 | 8966 | 34 | 357 / 0 | 24.5 | 46.1 | 53.8 | 60 |
| B3 answer lost | 2 | 4/4 PASS | 74.2-77.3 | 9680 | 26 | 606 / 0 | 25.5 | 44.9 | 62.1 | 83 |
| switch answer lost | 4 | 8/8 PASS | 70.3-74.9 | 9808 | 173 | 1156 / 0 | 24.9 | 43.3 | 60.7 | 158 |
| read stall in a Job | 3 | 6/6 PASS | 62.3-65.3 | 9363 | 44 | 767 / 0 | 26.2 | 50.8 | 59.8 | 106 |
| renewal lost, inside the limit | 2 | 4/4 PASS | 113.4-116.4 | 8788 | 3982 | 724 / 4 | 23.8 | 47.9 | 74.7 | 5147 |

- 166 Jobs on the PPU, 166 different. All Evidence was ACKed, except the two unknown results below.
- 4 of 724 STATUS reads of the renewal group failed: the network was cut on purpose.
- Two Job submissions lost their answer because of the slow card (s1k-04, all4k-02): found by Job ID, not sent again.
- **Slowest case:** all4k-01, the first Batch with all services slow, took 190.5 s; its Jobs 126 s and 145 s, with a Job limit of 180 s. Not seen again in 5 repeats (12.4 s). Cause not proved.

## Faults
| Case | Runs | Result |
|---|---|---|
| B3 answer lost | 2 | UNANSWERED, then FOUND; sent once; PASS |
| FPGA switch answer lost | 4 | UNANSWERED, then FOUND; sent once; PASS |
| Network cut 60 s at B3 | 1 | BLOCKED, OUTCOME_UNKNOWN_DO_NOT_RESUBMIT, no Job. The PPU had done the B3; the next Batch did not repeat it |
| Network cut 60 s near the switch | 1 | BLOCKED (platform state unreadable), no Job, no switch; next Batch PASS |
| Reads stalled before admission | 3 | BLOCKED, not FAIL; no Job; next Batch PASS |
| Reads stalled 25 s in a running Job, 3 Cycles | 3 | 18 of 18 Cycles PASS |
| Renewal lost, cut 25 s | 2 | Reservation fell to 46 s, was renewed after the cut, Batch PASS (a proof exists for these two; renew-01/02 passed too, without proof) |
| Reservation over its 90 s, no Job running | 1 | Manager stopped after 81 s (RESOURCE_RESERVATION_LOST); PPU EXPIRED; Continue refused; no Job sent; Batch PARTIAL; free again by itself |
| Job observation over its 42 s | 1 | OUTCOME_UNKNOWN on both Sites, not sent again. The PPU had finished both with success. Next Batch refused until a person acknowledged. The Owner approved both; they stay OUTCOME_UNKNOWN |
| Cancel, slow storage | 2 | Job cancelled, SAFE_OFF proven, free after 21 s |
| OpenOCD killed, slow storage | 2 | That Site FAIL and sealed, other Site PASS; opened by the product after 138 s and 76 s |
| Runtime killed, slow storage | 2 | Both Jobs FAIL, never PASS; Runtime back by itself, IDLE after 34 s and 36 s; next Batch PASS |

## Observations for the Owner (no fix made)
1. After the first Runtime kill the PPU called itself IDLE about 49 s before the Site Worker had finished writing its evidence to the slow card. By reading the code, the Worker refuses a new Job then (`SITE_BUSY`), so it is safe; a Batch started in that gap may be refused. **Not tested:** in the second run the gap was over before the next Batch.
2. An unknown result of a Batch started by `plasmactl` can be acknowledged only through the Manager API. Recorded on #1857.

## Not tested
- A worn or failing SD card; the limit slows the card, it gives no I/O errors.
- Several real PPUs, 4 or 8 Sites, more than 2 different ICs.
- The refusal codes `PPU_STORAGE_NOT_ANSWERING` and `PPU_BUSY_NOT_STARTED` of #2058 on hardware: the reads stopped the Batch before a Job was sent.
- A Batch inside the gap of observation 1.
- An FPGA switch request that never reached the PPU: the cut ended the Batch before the request.

## Faults of our test tool (all kept, see PLAN-v2.txt)
- An old safety timer removed the limit: all4k-03 to -05 ran at normal speed, all4k-02 in part. Repeated as all4kb. These are not counted as slow results.
- b3slow-01/-02: first not injected, then the delay was 8 s, below the 10 s limit. Repeated as lost-b3.
- A late injector of ours killed OpenOCD in the first rjob-01. That run is in `runs-not-injected/tool-stop`.
- `runs/rjob-01/operator.json` was overwritten with an empty list; the content is in rest-2.log.
- "NOT AS PLANNED" in the logs of renewcut-01 and renewover-01 is the fixed word PASS in the tool; for slow-killserver-01 it is our rule about seal files, corrected in v10.
- PLAN.sha256 fits the first version of the tool; each change is in PLAN-v2.txt. The pass criteria were not lowered.

## Final state
- Controller `c97790fd52cb`, idle, preflight PASS. Z2 `0.2.1-2531b3208636`, IDLE, POST PASS, no seal, no I/O limit, no blocked route, ext4 errors 0, 47 GB free.
- FPGA Image A `z2-swd-opp-v1-dc7f53b9d82c`, Active Set `4fbcf4ca9f29...` and 36 staged Bundles, as before the test.
- Open Receipts: +2, exactly the two unknown results. The formal Release was not changed.
