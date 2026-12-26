# Corrections

## 2026-12-26: Job submission timeout of Batch 30 is 18 s, not 10 s

| | |
|---|---|
| First version | The Controller waits 10 s |
| Correct | The Controller waits **18 s** for the answer to `POST /api/jobs` |
| Source | `controller/manager/src/plasma_manager/programming.py` of `daa002aa4`: `timeout_s=max(self.request_timeout_s, 18.0)` |

10 s is the general request timeout of that Controller. It does not apply to the Job submission.

The PPU writes the Jobs of one submission one after the other and answers once at the end: 16.7 s + 18.4 s, about 35 s in total. That is longer than 18 s, so the Controller got no answer.

**Unchanged:** Batch 30 stays `OUTCOME_UNKNOWN`, L3 of `daa002aa4` stays **NOT PASSED**, and no measurement changed. #1918 stays open.

Corrected text: `README.md`, `reports/Validation-Report.md`, `reports/Two-Site-Stage-Report.md`. The first versions are in `original/`, byte for byte, with `.txt` added to the name. `original/SHA256SUMS` is the first manifest, SHA-256 `547f4847c2131f10e68934b4d4269ea5b66611cc6fd9557fee775cf2a38a7605`. The raw archive was not changed.
