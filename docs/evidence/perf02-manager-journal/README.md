# PERF-02 host-only journal persistence evidence

Source: `3c9af603aa7f759e248df0f832ea979ed651a8f1` plus the two scoped writer changes. No installed Manager, production Journal, Control Station service, PPU or DUT was touched. PERF-01B baseline: `/tmp/perf01b.BnQl7V/report.md`, repository `a409c55e5d3e4cdf6555423d2518d1298c866c3c`, installed release `f878c9da5675adae4bed312edd8063e164b3a94b`.

`raw.json` contains 30 uninstrumented alternating A/B full persistence samples per mode and payload, 4 warmups per mode, and separate 30-sample instrumented stage runs. The full persistence path uses `mkstemp`, UTF-8 text write, `flush`, `fsync`, `chmod(0600)`, and `os.replace` on temporary copies under `/tmp`. A/B modes run in alternating order. Each written file was byte-compared with `json.dumps(payload, sort_keys=True).encode('utf-8')`; the old `json.dump` output was also byte-compared. The benchmark uses Python 3.10.12, same host and filesystem conditions for both modes. P95 is the sorted sample at index `int(0.95*(30-1))`.

| Payload | Records | Bytes | Old full min / median / P95 / max (ms) | New full min / median / P95 / max (ms) | Median ratio |
| --- | ---: | ---: | ---: | ---: | ---: |
| Batch empty | 0 | 72 | 1.21 / 1.32 / 1.95 / 2.17 | 1.21 / 1.32 / 1.96 / 2.35 | 1.00× |
| Batch history | 21 | 69,205 | 4.96 / 5.63 / 6.00 / 6.06 | 1.90 / 2.53 / 3.20 / 3.34 | 2.22× |
| PERF-01B B04 response-derived Batch history | 5 | 944,071 | 41.36 / 42.27 / 44.36 / 47.67 | 9.30 / 9.68 / 10.63 / 11.12 | 4.37× |
| Run empty | 0 | 84 | 1.19 / 1.90 / 2.38 / 3.98 | 1.24 / 1.73 / 2.14 / 2.35 | 1.10× |
| Run retained history | 64 Runs + 87 Starts | 473,752 | 17.14 / 17.93 / 18.81 / 19.71 | 4.67 / 5.52 / 6.08 / 8.89 | 3.25× |

The 944 KB Batch payload is assembled from five actual PERF-01B B04 Manager GET Batch responses, not a copy of the 1,138,821-byte on-disk Batch Journal. The 473 KB Run and 69 KB Batch payloads are historical Journal snapshots from `/storage/projects/plasma/evidence/shared/wo2-m1-hil-timing-20261120/run/`. Source SHA256: Batch snapshot `f74ea5b13ac95f00ef575729af88616ea914b9ccf83645614f48e47f2dfc3a69`; Run snapshot `2452ec42595f188481fd5cf5ede37a2cb3657b7deddd2be55e5f341be8929a2d`. PERF-01B B04 response SHA256, R1–R5: `c619c760`, `84de4da8`, `40ddb550`, `5bc01355`, `3e1571be` (prefixes; complete hashes are in the benchmark host output). The 944 KB case is comparable in scale but not byte-identical to the PERF-01B 49.7 ms versus 11.3 ms reference. The new Batch median of 9.68 ms meets the proposed ≤15 ms host-only target under these conditions.

Instrumented stage medians in `raw.json` (old → new, ms): Batch 944 KB serialization 70.98 → 6.84, timed stream writes 18.81 → 0.35, flush/fsync 2.49 → 2.08, replace 0.14 → 0.11; Run 474 KB serialization 28.57 → 3.22, writes 8.74 → 0.15, flush/fsync 1.77 → 1.77, replace 0.08 → 0.07. Per-call timing inflates the old `json.dump` stage and total measurements because it invokes a timer for every small write. **Use the uninstrumented full persistence samples above for the performance comparison.** Stage measurements describe the cost distribution only.

Peak `tracemalloc` memory from one separate call increased from 65,308 to 4,276,381 bytes for the 944 KB Batch payload and from 59,755 to 2,519,123 bytes for the 474 KB Run payload. This is a material temporary allocation increase from building the complete JSON string. Process RSS under concurrent Manager load, CPU utilization, persistence call counts, lock wait, and exact lock-held time are **NOT_VERIFIED**; the synchronous persistence duration is a component of lock-held time, not a measurement of its entirety. Empty Journal performance is fsync-dominated and shows no meaningful gain.

The existing PERF-01B 20/20 Batch, 405/405 Mock Job, and SAFE_OFF evidence is reused as baseline only. No deployed A/B result is claimed. End-to-end B04 duration, Manager GET timeout rate, Plan latency, and actual Job concurrency remain future deployment validation targets.
