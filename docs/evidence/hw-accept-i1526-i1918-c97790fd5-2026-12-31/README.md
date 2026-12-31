# Hardware acceptance of #1526 and #1918 on c97790fd5 (2026-12-31)

Real PYNQ-Z2 with two Sites (STM32F103C8T6). The Controller ran main `c97790fd5`, the Z2 `0.2.1-2531b3208` (differs from that main only in Manager files).

- **#1526, Console over an SSH tunnel: PASS.** `REPORT-1526.md` (Chinese, copy of the Issue comment).
- **#1918, slow SD card and faults: PARTIAL PASS, the Issue stays open.** `REPORT-1918.md`: load, latency, faults, untested items, faults of the test tool. `PLAN-1918.md` and `PLAN-1918-CHANGES.txt`: the plan and each later change.
- `results/`: every Batch (`batches.csv`; the column `counted` marks runs that are no evidence for slow storage or a lost answer), percentiles, Reservation time left, final state. `tools/`: the test programs as used.

No Job ran twice, no transaction was sent twice, no false PASS. The two results of one Batch stay OUTCOME_UNKNOWN by the rules of the product.

Host names, addresses and paths are replaced. Raw answers, logs and screenshots stay in the private evidence folder. SHA-256 of its lists:
- #1526: `b4db94a0347f42d872a0d0121144a20e4363bbb0bad26bd824aa90c550388489`
- #1918: `73cf05c9fab717faf4b6207a34423728d8437faba910e4ec53733fe074ae870f`
- Deployment and final state: `10b13388478c810f5099985120a0f9a68c1155c4b2b9e8706d5adae2226dc89a`

**Not accepted on hardware:** a worn SD card, several PPUs, four and eight Sites. No product code is changed here.
