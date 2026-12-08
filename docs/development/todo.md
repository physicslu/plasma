# Plasma Development Debt Register

Active, unfinished engineering work only. Completed or superseded items and items without a substantive update in more than 20 calendar days are removed from this register; Git history, Issues, PRs and evidence remain unchanged. Removal for age does not mean completion. Dates below are the latest verified substantive record used for each item, not the date of this cleanup.

P0 = blocking or reliability-critical; P1 = next engineering priority; P2 = planned follow-up; P3 = deferred. This register does not grant Gate 1 or Gate 2 approval.

## Active TODO

| ID | Work item | Priority | Status | Updated | Reference |
| --- | --- | --- | --- | --- | --- |
| DEP | PPU factory-ready provisioning, Register/Update, release archive and verified installed-release recovery; resolve local deployment failure and stale Runtime process where still applicable. | P0 | NOT_STARTED | 2026-12-03 | [#1613](https://github.com/physicslu/plasma/issues/1613), [#1603](https://github.com/physicslu/plasma/issues/1603), [#1263](https://github.com/physicslu/plasma/issues/1263) |
| RAO-M2 | Repository / CI Optimized: M2-01–M2-09 delivered as stacked drafts (#1653 → #1697 → #1699 → #1701 → #1700); M2-DR-01 Owner-approved and implemented (#1701); M2-DR-02–08 Claude-proposed, need Owner confirmation; awaiting Owner review and merge (Gate 2). | P0 | IN_PROGRESS | 2026-12-08 | [M2 status](../architecture/repository-target-architecture.md#m2-implementation-status-2026-12-08), [#1653](https://github.com/physicslu/plasma/pull/1653), [#1697](https://github.com/physicslu/plasma/pull/1697), [#1699](https://github.com/physicslu/plasma/pull/1699) |
| PERF-04-01 | Unified Production Logging and Persistence: one authoritative log, crash recovery, evidence ACK, operator audit and remaining log transport/producer coverage; confirm the remaining scope against the approved five-category contract. | P0 | IN_PROGRESS | 2026-12-07 | [#1671](https://github.com/physicslu/plasma/pull/1671), [#1665](https://github.com/physicslu/plasma/issues/1665), [log contract](../architecture/web-product-modes.md#6-factory-log-contract-and-current-boundary) |
| PERF-04-02 / 04 | Measure and improve grouped dispatch and actual 64-Site concurrency after persistence changes; retain ownership and UNKNOWN/no-blind-resubmit. | P1 | NOT_STARTED | 2026-12-07 | [#1665](https://github.com/physicslu/plasma/issues/1665) |
| CATALOG-CI | Decouple family qualification and aggregate admission; verify historical v6.31 replay against pinned source and resolve remaining validation drift. | P0 | IN_PROGRESS | 2026-12-07 | [#1672](https://github.com/physicslu/plasma/pull/1672), [#1591](https://github.com/physicslu/plasma/issues/1591) |
| OPF-REGIONS | Data-driven Memory Regions, banks/partitions, per-region operation qualification and safe readback; provider support for EEPROM/OTP/Option Bytes and bounded operation timeout remain separate unimplemented capabilities. | P1 | NOT_STARTED | 2026-11-29 | [#1499](https://github.com/physicslu/plasma/pull/1499), [Profile v2](../architecture/opf-programming-profile-v2-provider-neutral.md) |
| OPF-HIL | Qualify Profile-selected SWD clock/Region and remaining NO_RESET/RESET_HALT/RESET_RUN hardware behavior; the recorded Site 2 E/P/V and read PASS do not qualify every policy or Site. | P1 | VALIDATION_PENDING | 2026-11-29 | [#1573](https://github.com/physicslu/plasma/pull/1573), [completion policy](../architecture/opf-target-finalization-controlled-run-todo.md) |
| HIL-SCHEDULER | Qualify remaining physical multi-Site and real IC quantity/MES handoff, including measured eight-Site concurrency; do not equate Mock or same-target repeat with multiple physical ICs. | P1 | VALIDATION_PENDING | 2026-11-19 | [#1504](https://github.com/physicslu/plasma/pull/1504), [scheduler contract](../architecture/unified-8site-scheduler-repeat-work-order-v1.md) |
| OPENOCD-U5 | Independent Unified Engine release. | P3 | DEFERRED | 2026-11-30 | [#1594](https://github.com/physicslu/plasma/pull/1594), [ADR-0011](../adr/0011-unified-plasma-openocd-engine.md) |
| OPENOCD-FLASH-BANK | Declarative Flash Bank Configuration. | P2 | DEFERRED | 2026-11-30 | [#1585](https://github.com/physicslu/plasma/pull/1585) |
| KL25 | Obtain real SWD/silicon programming evidence before promoting the L1 candidate. | P2 | NOT_STARTED | 2026-11-30 | [#1594](https://github.com/physicslu/plasma/pull/1594) |
| ICPN-QUAL-HISTORY | Versioned, immutable qualification history keyed by exact ICPN, Provider/Engine, Profile and hardware identity; do not inherit PASS without evidence. | P2 | DEFERRED | 2026-11-30 | [ADR-0011](../adr/0011-unified-plasma-openocd-engine.md) |
| OFE-3 / OFE-4 | Advanced Console import/preview of canonical Bundle v3 and visual Bundle Builder; reuse the canonical writer/verifiers; no implicit activation. | P3 | DEFERRED | 2026-11-19 | [#1498](https://github.com/physicslu/plasma/pull/1498) |
| MOCK-M4 | Built-in Mock PPU on Windows/macOS with platform-native peer authentication, state locks, process/service supervision and isolated loopback identities. Linux M1–M3 are not open implementation debt. | P3 | DEFERRED | 2026-11-28 | [#1557](https://github.com/physicslu/plasma/pull/1557), [#1560](https://github.com/physicslu/plasma/pull/1560) |

### IC Electrical Programming Profile / Voltage Capability Database

| ID | Work item | Priority | Status | Updated | Reference |
| --- | --- | --- | --- | --- | --- |
| HW-01 | Per-Site programmable multi-rail power/NPOR, sequencing, voltage/current readback, protection and SAFE_OFF; exact-IC electrical profile and Site capability matching must fail closed before power enable. Keep unqualified hardware operations unsupported. | P1 | NOT_STARTED | 2026-12-03 | [#1628](https://github.com/physicslu/plasma/issues/1628), [Profile v2](../architecture/opf-programming-profile-v2-provider-neutral.md) |
