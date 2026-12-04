# STM32L4 source-only L2 qualification — 449 exact review scope

Gate 1 approved, single Draft PR #1654. No physical qualification, installed runtime attestation or operation authorization.

| Batch | Reviewed L2 | Held L1 | Total |
|---|---:|---:|---:|
| L4-B1 | 38 | 5 | 43 |
| L4-B2 | 90 | 11 | 101 |
| L4-B3 | 59 | 2 | 61 |
| L4-B4 | 0 | 94 | 94 |
| L4-B5 | 0 | 52 | 52 |
| L4-B6 | 0 | 46 | 46 |
| L4-B7 | 0 | 52 | 52 |
| Total | 187 | 262 | 449 |

All 449 identities reconcile to unchanged Production CSV. The packet retains exact pin evidence, revision applicability, 15 geometry cohorts/22 candidate bank modes and per-row disposition. Only B1–B3 ordinary ordering (blank/TR), exact pin matches and reviewed revision, 2 KiB page/8-byte standard programming enter L2. Nine WLCSP conflicts and five exact XML misses retained L1; no implicit correction. B4–B7 held because dual-bank protection, mode selection, silicon errata and product projection are not qualified; current page-bank projection is G4-specific. B7 1 MiB specifically affected by ES0393 §2.2.10. Special ordering electrical conditions remain held.

Pinned Engine unchanged (5088db4c9154). NoInit configuration PASS on ARMv7 with WORKAREASIZE=0; no operations. Direct program/read/host CRC/blank-check fallback source-reviewed. RM0394 Rev5 indexed text p108 EOP is conditional on EOPIE; no raw PDF SHA256 attestation; full PDF retrieval unavailable. Require BSY clear, clean error/ECC flags and independent byte readback; no RAM loader, target execution, low power, concurrent access, option/protection/security change, bank mode change, OTP/external flash or mass erase. ES0456, ES0318, ES0387 visual applicability and relevant errata reviewed. Other four errata applicability observed. Actual execution preconditions and throughput not attested.

Three programming and six geometry profiles, exact Git blob locks, existing Registry and tests. Adapter intentionally located in already Catalog-only programming_qualification.py, not a new framework or CBO ownership/packaging change. Expected canonical totals L0=204, L1=3520, L2=2084, L3=77; selectable L2+=2161. CI must validate prior L3 preservation and exact L4 bounds before Gate 2 READY.
