# Headless Operation Hardware Qualification: CLI, Machine API and Work Orders (2026-12-28)

**Result: PASS for everything that was run.** On a real PYNQ-Z2 with two Sites, `plasmactl` and the Machine REST API programmed
ICs and carried out Work Orders without the Web UI. 24 Batches, 141 Jobs, all PASS at the first attempt.
One product gap was found in the Web UI (#2016). Untested items are in section 9.

| Stop condition | Found |
|---|---|
| False PASS | 0 |
| Job run twice | 0 |
| More units than the order asked for | 0 |
| Unauthorised operation accepted | 0 |
| Unit released without SAFE_OFF proof | 0 |
| Permanent record lost or counted twice | 0 |

The same two ICs stayed in the sockets for the whole test. **141 Jobs are 141 programming operations, not 141 ICs.**

## 1. Versions

| Part | Version |
|---|---|
| Controller (Manager, Console, local CLI) | `ce26bfd7ee382fc36c30daecd57b1e33a30eed50` |
| Remote CLI on the client host | same source, `ce26bfd7e` |
| Z2 Runtime and Bootstrap | `895b20bcdb98` (not updated; no PPU change since) |
| TLS front | Caddy 2.11.9 with the documented rule, own CA, private network address only |

The first attempt on `895b20bcd` was stopped before any IC was programmed: a wrong IC part number blocked the Manager (#2009).
That was fixed (#2011) and deployed first. Its 63 remote security checks were repeated here.

## 2. Test matrix

| Phase | Entry | Batches | Jobs | Result |
|---|---|---|---|---|
| 1 | Local CLI, one Site | 3 | 3 | PASS |
| 1 | Local CLI, two Sites | 3 | 6 | PASS |
| 1 | Remote CLI over HTTPS, two Sites | 3 | 6 | PASS |
| 2 | Machine REST API over HTTPS, two Sites | 3 | 6 | PASS |
| 3 | Work Order, local CLI | 5 | 9 | PASS |
| 3 | Work Order, Machine REST API | 5 | 9 | PASS |
| 4 | One Batch, 50 Cycles, two Sites | 1 | 100 | PASS |
| 5 | Web UI in a real browser | 1 | 2 | PASS |
| | **Total** | **24** | **141** | |

Checked for every Job: outcome, IC part number, image hash = readback hash = the known firmware, bytes, SAFE_OFF `VERIFIED`,
Receipt acknowledged, one Job for each unit. Lists: `results/batches.csv`, `results/jobs.csv`.

## 3. CLI (phase 1)

| Wrong request | Exit code | Result |
|---|---|---|
| Unsupported IC part number | 4 | refused, `programming_route_not_found` |
| Firmware larger than the Flash (70,000 bytes, IC has 65,536) | 4 | refused, `bundle_incompatible` |
| Unknown PPU | 4 | refused, `ppu_not_found` |
| Unknown Profile | 4 | refused, `profile_not_found` |
| Disabled Site | 1 | accepted, ends BLOCKED, no Job (by contract) |
| Same journal used again | 2 | refused by the CLI, nothing sent |
| Remote: Site 2 with a credential for Site 1 | 4 | refused, `machine_scope_denied` |

None made a Job. The Manager was not restarted, and the next ordinary Batch passed: **#2009 is confirmed fixed on hardware.**
A PASS Batch gave exit code 0, `program receipt` also 0.

## 4. Machine REST API (phase 2)

The client was another host. It used HTTPS and a machine credential for z2 Sites 1 and 2 (observe, submit; valid one day).

- **Security: 63 of 63 checks.** No, wrong, cut or exchanged credential: 401. Owner operations, other paths, browser writes: refused. Site or PPU outside the scope: 403.
  Batches and orders of the Owner are not visible to the machine.
- **Same request again:** 409, no second Batch, no Job.
- **Answer lost:** the client closed the connection without reading the answer, then only asked for its start ID. It found the original Batch, which ended PASS. Nothing was sent again.
  A blind resend, tried afterwards on purpose, got 409 and made no Job.
- Status reads over HTTPS: 265, P50 67 ms, P95 82 ms, max 1,058 ms. Submitting a 4 MiB Bundle: 0.5 to 1.0 s.

## 5. Work Orders (phase 3)

Two orders, each for 9 good units with 5 loads of two Sites, no makeup. Loading was manual (no Handler).

| Check | CLI order | REST order |
|---|---|---|
| PASS / FAIL / attempts | 9 / 0 / 9 | 9 / 0 / 9 |
| Fifth load, one unit left | one Site programs, the other BLOCKED `WORK_ORDER_QUOTA_RESERVED` | same |
| Load after the end | refused, `work_order_ended` | same |
| Same load number again | refused, no Job | same |
| Same order stated again | the same order, no second one | same |
| Same ID with another Bundle | refused, `work_order_conflict` | same |
| Time syncs for 5 Batches | 1, then 4 times reused | 1, then 4 times reused |

- REST, local CLI and remote CLI showed the same REST order, field by field.
- **The order binds the file that was submitted.** With a Bundle, `source_sha256` is the hash of the Bundle, not of the firmware in it. The firmware hash is proved per Job by the Receipt.
- No FAIL happened, so counting a FAIL and its makeup is NOT EXERCISED on hardware.

## 6. One Batch with 100 Jobs (phase 4)

`--repeat 50 --replace-ic no` (same-IC repeat, a supported mode), 21:32 to 21:41 (UTC+8), 533 s.

| Item | Result |
|---|---|
| Cycles | 50 for each Site, 100 different Jobs, all PASS, no retry |
| Time sync | **1** (`BATCH.TIME_SYNC` once in the log) |
| Bundle uploads / FPGA loads | 0 / 0 (Bundle and FPGA Image were already active) |
| Permanent history | 100 Cycles, every Job once |
| Open Receipts of this Batch | at most 2 at a time (26 samples), 0 at the end |
| Job time | P50 5,641 ms, P95 5,841 ms, P99 5,871 ms, max 5,952 ms; no slowdown from first to last |

| Resource | Idle, 60 s before | During the Batch |
|---|---|---|
| Z2 CPU, both cores | P50 2 %, P95 12 % | P50 90 %, P95 100 % |
| Z2 memory available | 282 MiB | at least 267 MiB, 282 MiB at the end; no OOM |
| Z2 server process RSS | 26.6 MiB | max 28.6 MiB, 26.6 MiB at the end |
| SD written | 0.9 MiB | 53.2 MiB, 4,625 requests |
| SD read | 0 | 0.2 MiB |
| STATUS (`GET /api/node`) | P50 20 ms, P95 20 ms, P99 28 ms | P50 36 ms, P95 72 ms, P99 109 ms, max 118 ms; no failure in 269 |
| Controller CPU, all cores | P50 1.1 % | P50 1.2 %, P95 1.8 %, P99 3.8 % |
| Manager PSS | 114.8 MiB | 116.1 MiB at the end |

The idle P99 is the largest of 30 values. Nine minutes do not prove memory behaviour over days (#1833 stays open).

## 7. The same facts from every entry (phase 5)

All 143 units (141 PASS, 2 BLOCKED by the quota) were compared:

- Manager API = the path of the Web UI = local CLI, every field.
- Machine REST = remote CLI = the machine's 22 units in the Manager's record. Only `seq` differs: it is the position in the caller's own list.
- History files on disk: every Cycle once, with the same Receipt.
- Log of the PPU: each of the 141 Jobs queued once, and no Job that the Manager does not know. The PPU's latest Job on each Site is the Manager's.
- Order counts equal the PASS units in the permanent record (9 and 9).
- 16 real time syncs: one for each Batch, one for each whole order.
- The 56 open Receipts from before are unchanged; nothing was acknowledged by hand.

The new PPU page (#2013) opened in English and Traditional Chinese without an error and sent no write.

## 8. Coverage

- **Newly Tested:** everything above.
- **Evidence Reused:** 520 Batches (`7f5b10c30`), fault injection and power cuts (`7f5b10c30`, `eebe0d77e`), final 100 Batches and time correction (`895b20bcd`), 64-Site Mock Fleet, Mock tests of AF-01, AF-02 and #2009.
- **Impact Audit Only:** PPU software. The Z2 stays on `895b20bcd`; the changes of the Controller since then do not touch it.

## 9. Not tested

- Handler (AF-03), MES, Modbus TCP (AF-04): **Mock only.** The Manager refuses a Handler order on a real PPU, and that was not bypassed.
- Four or eight real Sites; several real PPUs.
- FAIL, UNKNOWN and makeup inside a Work Order on hardware; an order across a Manager restart on hardware.
- The stop action, expiry and renewal of a credential on hardware; a TLS front other than the documented Caddy rule.
- 100 different ICs. A PPU update or pairing with this Controller version.

## 10. Findings

| Item | Effect |
|---|---|
| #2009, wrong request blocked all programming | found by the first attempt, fixed (#2011), confirmed here |
| #2016, the Web UI refuses a Bundle that carries its FPGA Image (about 4 MiB) with 413, after START | safe, no Job; CLI and REST accept it. Record only |

**Expected behaviour to know:** a refused submission leaves its unused start ID for 30 minutes. During that time the deployment check answers BLOCKED. This ends by itself.

## 11. Errors of the test tools

No product result was changed or repeated because of these.

- Phase 3 CLI: one check expected the firmware hash in `source_sha256`. Wrong expectation, corrected, not run again.
- Phase 5: the comparison was corrected three times (paging, BLOCKED units without a Cycle, the Web UI Batch left out) and run again; it only reads.
- The first Web UI attempt used the 4 MiB Bundle and led to #2016; the counted Web UI Batch used the firmware Image.

## 12. After the test

The TLS front, the Console setting and both credentials were removed. The Manager ran without a restart during the whole test. The Z2 is IDLE, self-test PASS, 0 file system errors.
