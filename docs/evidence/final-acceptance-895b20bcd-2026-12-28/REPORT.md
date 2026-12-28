# Two-Site reliability acceptance on real hardware, 2026-12-28

**Result: PASS for everything that was run.** Final version `895b20bcdb98520bdd86841f82e123501b018506` on the
Controller and the PYNQ-Z2. The final 100 two-Site Batches gave 200 of 200 Jobs PASS at the first attempt.
Faults, restarts, power cuts and an interrupted FPGA load all ended as the plan expected. Untested items are in section 9.

| Must be zero | Found |
|---|---|
| False PASS | 0 |
| Job run twice, or resubmitted | 0 |
| Unsafe admission | 0 |
| Production history lost | 0 |
| Recovery Data reclaimed wrongly | 0 |

## 1. Versions

| Part of the acceptance | Version on both ends |
|---|---|
| Phases 1 to 3 (update, #1987 regression, Manager crash) | `eebe0d77e` |
| Phases 4 and 5 (restart, power cut, interrupted FPGA load) | `eebe0d77e` |
| #1904 short test and final 100 Batches | `895b20bcd` |
| 520 Batches, and the first 52 fault runs (reused) | `7f5b10c30` |

**No single version ran everything.** Reuse rests on an impact audit (section 7).

Read back after the run: Controller release `895b20bcdb98`; Z2 Runtime and Bootstrap `0.2.1-895b20bcdb98`, self-test PASS,
IDLE. Kit SHA-256 `9974f2e86db02daa30bb1ff885d17f1c00c890d209d24e2c7362cb451b67dfa9`, equal to the CI file.
Deployment: Z2 first, then Controller, each once; registry, pairing, configuration and log files unchanged.

## 2. Final 100 Batches (newly tested)

Run once, 15:56 to 17:01 (UTC+8), then 5 minutes idle. No fault was injected.

| Item | Result |
|---|---|
| Batches / Jobs | 100 / 100 and 200 / 200 PASS, all at the first attempt |
| Submissions | 200, all answered, none sent twice |
| SAFE_OFF proved, readback hash equal | 200 / 200 |
| Receipts acknowledged and removed | 200 / 200; the 56 open ones from before unchanged |
| FPGA loads | 50, as expected |
| STATUS reads | 908, no failure; mean 26.7 ms, P95 44.5 ms, max 102.9 ms |
| Z2 memory | At least 244 MB available; no process restarted, no OOM, 0 ext4 errors |
| Gate | 19 of 19 lines |

With 200 of 200, the true error rate per Job is below 1.5 % (95 % confidence).

**Compared with the first 100 of the 400 two-Site Batches on `7f5b10c30`** (same order of Bundles). The first Batch is a
switch now and was a reuse then, so this run has one more FPGA load.

| Mean | `7f5b10c30` | `895b20bcd` | Change |
|---|---|---|---|
| Batch | 35.98 s | 35.10 s | -2.4 % |
| Job | 7,591 ms | 7,424 ms | -2.2 % |
| FPGA switch | 15.81 s | 14.66 s | -7.3 % |
| Bundle upload | 5.56 s | 5.78 s | +4.0 % |

**Memory to watch:** the Runtime process grew from 23.2 to 26.4 MB (median of the first and last quarter), most of it in the
first half. That fits #1833, which stays open. 100 Batches cannot show whether it stops.

## 3. Time synchronisation (#1904, newly tested)

Short test: one two-Site Batch per case, all PASS. The offset was also measured over SSH and agreed.

| Case | Offset before | After | Result |
|---|---|---|---|
| Normal | 46 ms | 46 ms | `SYNCED` |
| Z2 clock set 52 min back | -3,119.9 s | -20 ms | `CORRECTED` |
| Z2 clock set 1 h ahead | +3,600.0 s | -8 ms | `CORRECTED` |
| Z2 restarted | -54.5 s | -9 ms | `CORRECTED` |
| Power cut while idle | -314.4 s | -4 ms | `CORRECTED` |

| Final 100 Batches | Min | Median | P95 | Max |
|---|---|---|---|---|
| Offset before = after (ms) | -59.0 | -43.1 | -24.2 | +15.8 |
| Uncertainty (ms) | 55.6 | 56.7 | 70.3 | 107.3 |
| Duration (ms) | 111.3 | 113.5 | 140.6 | 214.6 |

One sync per Batch: 100 `SYNCED`, 0 corrections, **0 failures**. A correction inside this run is NOT EXERCISED, because no
offset passed the 100 ms threshold; the short test covers it.
On the Z2, `plasma-server` runs as an ordinary user and holds only the right to set the clock. No NTP client runs.
The package list is unchanged. The temporary time source added earlier that day was removed.

## 4. Faults (newly tested on `eebe0d77e`)

| ID | Fault | Runs | Result of the hit Jobs | Usable again after |
|---|---|---|---|---|
| F06 | Runtime killed | 2 / 2 | FAIL, acknowledged | 35.6, 35.9 s |
| F07 | Site Worker killed | 2 / 2 | FAIL, acknowledged; released after a new SAFE_OFF check | 67.5, 66.7 s |
| F09 | OpenOCD of one Site killed | 2 / 2 | That Site FAIL, the other PASS | 50.5, 14.2 s |
| F08 | Manager killed | 3 / 3 | UNKNOWN, not resubmitted | 117.1, 116.6, 90.1 s |
| F10 | Restart while idle | 3 / 3 | - | 104.4 to 106.2 s |
| F11 | Restart during erase, program, verify | 3 / 3 | UNKNOWN | 108.2 to 109.2 s |
| F12 | Power cut during erase, program, verify | 3 / 3 | UNKNOWN | 109.7 to 133.9 s |
| F13 | Power cut during an FPGA load | 3 / 3 | BLOCKED, no Job sent | 124.9 to 132.3 s |

- All 21 runs met every locked condition. An ordinary Batch passed after each, except F08-04: it was planned without one,
  because both Sites waited for the Owner's DUT check. The Batches that followed the check passed.
- After every restart and power cut the first FPGA load was the Golden image. No file system error.
- F13-X1 is an extra sample, not counted: the power went after the FPGA load. Result UNKNOWN, recovery normal.
- UNKNOWN results were recorded as acknowledged on the Owner's word. **For F11-03 the Owner decided not to look at the
  DUTs again.** No FAIL or UNKNOWN was changed to PASS.

## 5. Receipts (#1987)

| Check | Result |
|---|---|
| FAIL without SAFE_OFF proof (F06, F07, F09: 10 Jobs) | Each acknowledged after the Controller had stored the evidence; no open Receipt left |
| Before the fix (`7f5b10c30`) | Each such FAIL stayed open: 30 from F06, F07, F09 |
| The 41 old Receipts (119 files) | Byte-identical after every step |
| Open now | 56 = 41 old + 15 UNKNOWN of F08, F11, F12. An UNKNOWN is never acknowledged to the PPU |

UNKNOWN Receipts still add up, one per Job. That is the approved contract.

## 6. Permanent history

Sequence without gap or repeat (24,758 events). All 200 Jobs of the final run are in it exactly once and equal the Manager's answers.
The checker printed two FAIL lines; both were traced to its scope, not to the product:

- One full log file is absent because the product reclaimed it, correctly, that morning. The other 10 files are equal line by line.
- 41 further Cycles are in the record. All belong to other runs: 29 to F08-F13 and the re-cabling check, 10 to the short test, 2 to the day before.

## 7. Evidence classes

**Newly tested:** sections 2 to 5.

**Evidence reused** (locks verified again, no file differs):

| Evidence | Lock (SHA-256 of `SHA256SUMS`) |
|---|---|
| 520 Batches, 920 Jobs on `7f5b10c30` | `4f8f3fc2a995100fa2affcdc0d1542611d60b04815401ed1f35736f5f83c8028` |
| 52 fault runs on `7f5b10c30`: F01-F07, F09, F14, F08 runs 1-2 | `7bd8601feceebe4a779c2e492c5bb97df30a8f0b9c43806b8499e6fa82f4a1c2` |
| #1987 tests on the Host | `65946afba76f9c1d4bea0f9f0718818101ae2fc168f5f66df4b88047b013a0df` |
| #1904 tests on the Host | `8ec7c615c71745cb549e4a3cac3b898a0a9c40f2ae36e382288569fb577bc593` |

**Impact audit only**

| Change | Conclusion |
|---|---|
| PPU, `7f5b10c30` to `895b20bcd` | Receipt log, time sync, installer and one retry timer. SWD, FPGA, OpenOCD, Site Worker, SAFE_OFF: no change |
| PPU, `eebe0d77e` to `895b20bcd` | Time sync, installer, and the 30 s RECOVERY retry, now on the monotonic clock. F10-F13 reused; restart and power cut also repeated once each while idle |
| Controller, `7f5b10c30` to `895b20bcd` | Larger: Work Orders, Handler, machine API, ACK rule, durable state files. The network and cancel tests (F01-F05) and the slow SD test (F14) were not repeated on it |

## 8. Defects and tool errors

| Issue | Finding | State |
|---|---|---|
| #1996 | A PPU with many open Receipts could not be updated; it rolled back by itself | Fixed, deployed, the next updates passed |
| #1998 | A Manager restart during a Batch blocked later Controller deployments | Fixed, deployed, shown in F08 |
| #1904 | The Z2 clock was never corrected; up to 52 min wrong | Fixed, deployed, section 3 |

Tool errors were found and corrected during the work; the records are kept in `PLAN-CHANGES.md`. Not counted: one PASS Batch with a
wrong start value, the first F13-01, and a start of the 100 Batches that was stopped before any Batch.

## 9. Not tested

- Power loss of the Z2 alone while the DUTs stay powered. All cuts removed both supplies together.
- Every electrical level (SWD, nRST, VTref); there was no oscilloscope. SAFE_OFF does not mean that the DUT has no power.
- A Job in the about 40 s between IDLE and the Golden load after a start.
- Work Orders and Handler on the real Z2; more than two Sites; more than one PPU; another IC type.
- NOT EXERCISED in the final 100: retry, RECOVERY, clock correction, log rotation at 08:00, reclaim of old logs.

## 10. For the Owner

1. Merge of the evidence PR.
2. Issues #1904, #1987, #1996 and #1998 are open. The hardware evidence for their fixes is now complete; closing is the Owner's decision.
3. "Z2 loses power, DUT stays powered" needs separate supplies and a measuring instrument.
