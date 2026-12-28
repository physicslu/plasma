# Locked plan (English translation)

The plan locked before the run is in Chinese; its hash is in `SHA256SUMS.plan`. The exact order, Sites and stages are in `scenarios.json`, the verdicts in `h/fi.py`, the injection in `h/z2_inject.py`.

Common: Bundle B, no FPGA change, retry 0, one Batch per scenario, never sent again. Then wait up to 300 s for the product to recover by itself, then one ordinary Batch that must pass. Scripts never acknowledge, unlock, delete or restart.

| ID | Runs | Method | Expected |
|---|---|---|---|
| F01 | 5 | Blackhole route on the Z2 for 40 s, submit during it | No Job on the PPU; not PASS, not UNKNOWN |
| F02 | 5 | Same for 15 s from the start of a stage | Both PASS, one Job each |
| F03 | 5 | Same for 25 s after the PPU has the POST | UNANSWERED, FOUND, PASS, same Job ID |
| F04 | 5 | One signed cancel | `cancelled`, FAIL, SAFE_OFF proven, released |
| F05 | 5 | SIGSTOP of one OpenOCD until the 180 s limit | `timeout`, FAIL, SAFE_OFF proven; other Site PASS |
| F06 | 5 | `kill -9` Runtime | Interrupted Jobs FAIL; recovers |
| F07 | 5 | `kill -9` shared Site Worker | Interrupted Jobs FAIL; opened only after SAFE_OFF check |
| F09 | 10 | `kill -9` OpenOCD of one Site | That Site FAIL; other PASS |
| F14 | 5 | cgroup limit of 4 SD writes per second | Both PASS; no clear effect = invalid injection |
| F08 | up to 2 | `kill -9` Manager, once per Site | OUTCOME_UNKNOWN; history kept; Reservation released |

Injections live in `/run` only, revert by a timer of their own, and are checked after each run.

Stop at once: admission without SAFE_OFF proof, false PASS, a Job run twice or unknown to the Manager, changed FPGA or boot identity, ext4 error, OOM, no recovery within 300 s, ordinary Batch not passed, UNKNOWN outside F08.
