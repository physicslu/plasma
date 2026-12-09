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

## 2026-12-09 — owner-approved 18-exact delta (A01–A07)

Reconcile nine 48-to-49 ball corrections against exact ST product pages and visually observed DS11453 Rev3 p57 Fig11, DS11449 Rev8 p59 Fig12, DS11421 Rev6 p59 Fig11. The ordering code C is a nominal pin class, not the actual WLCSP49 ball count. Retain F-specific Thin WLCSP identity (DS11421 p214, exact ST product page 0.33 mm); permit only its fixed F XML WLCSP49 label for pin equivalence, not mechanical equivalence. All nine use existing B2 profiles and geometry; SWDIO B2, SWCLK A2, NRST D5; package-specific supply evidence recorded in packet. Original PDF bytes not attested. Pin XML content locked previously and reobserved. No new profile files or routes.

Nine ordinary-ordering exact keys newly qualify in the proposed source-only registry; all nine special-ordering keys retain L1. AN4978 Rev6 p1 visually confirms optional external SMPS and LDO operation for listed P base devices only. Existing shared profiles explicitly exclude special electrical variants; three L412CB/TB variants are outside the table, L452REY6PTR XML lacks VDD12, L433RCY6STR exact XML absent. No new special-variant electrical authority claimed. The 187 original L2 keys and 77 global L3 keys must remain unchanged. Proposed L4 totals: 196 L2 /253 L1; global L2 2093, L3 77, L2+ 2170, subject to actual exact-HEAD CI. No Engine, Runtime, CBO, hardware, deployment or merge. Gate 2 pending.
