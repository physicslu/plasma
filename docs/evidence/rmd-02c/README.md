# RMD-02C-1 — Performance attribution and targeted simplification

Tracking: #1774; parent #1771. Gate 1 approved C01–C04; owner subsequently selected Path 3 to resolve the SWPC execution-access blocker. No merge or deployment. Host-only isolated Mock, ordinary workspace-write, existing Runner identity; no physical hardware or shared service operations.

Baseline at handover: main `30b98b1d2f54bce09e6066b07ac392543113c584`; deployed Render `da88658dafb0cc2dee4e2cb732cb2ae702357ffd`; historical SWPC image source `cc19cc2507f0c7a740e0ba18fdae988f742dd6ea`. See #1774 for exact prior evidence, approved scope and acceptance. Historical measurements are not fresh exact-main validation.

- C01 partial: SWPC 64-Site historical 0.15-core mean 70.875s, 1-core comparator 18.012s; throttled period fractions ~95% vs 19.58%. Current Route directory two JSON files/2782 bytes; local microbenchmark 66 concurrent scans ~25ms CPU median, not sufficient evidence to change invalidation. Render T04/T05 32/48 sites 60/93s, no retry, sampled peak memory 405.8/448.3 MiB. Logical readiness events 136/196, not necessarily wire HTTP.
- C02–C03 not run; no product changes. Prioritize attributed journal/lock/sync/fsync, health relay/status coalescing, preparation/reservation, CPU scheduling and receipt tail. Preserve safety and durable identity.
- C04: replace this seed with concise actual evidence, exact commands/SHAs, measurement conditions, PASS/FAIL/NOT_RUN, LOC and remaining blockers. Reuse existing evidence rather than add frameworks. Do not claim Gate 2 READY without applicable real acceptance and exact-HEAD CI.

Use only permitted isolated execution and evidence staging per AGENTS.md/Common/Path 3. No permission escalation or sandbox bypass. If exact runtime cannot be executed under existing permissions, preserve blocker and perform safe bounded fixture diagnostics where useful, without mislabeling them as full runtime acceptance.
