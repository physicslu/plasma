# CDO-01: Catalog Database Optimization

**Status:** Gate 1 proposal; baseline investigation started. No Product Runtime or schema change in this checkpoint.  
**Baseline:** `29f0c97041f8e9a843c305ac12eef79fcff4dcf6` (`main`, 2026-12-09). Recheck main before implementation.  
**Scope:** Controller Storage and the Manager-owned Product SQLite ICPN Selector. Independent of [CIDA-C #1720](https://github.com/physicslu/plasma/pull/1720); no dependency on an unmerged change. Preserve [Catalog Database v1](catalog-database-v1-data-only-publication.md), [CIDA-B](research-product-decoupling.md), and [ADR-0002](../adr/0002-openocd-software-qualified-catalog-visibility.md).

## Problem and evidence

The Console delegates search to Manager. The customer search endpoint calls `legacy_device_selector.search_response` → `read_selector_view` → `CatalogSqliteShadowRepository.read_active` → `_read_revision`. The repository fetches every row of the current revision, verifies digest and count, decodes Product record and qualification JSON, and builds a Python Catalog. Python then filters, ranks, limits and offsets the results. The official Profile-link lookup also derives a key set from the whole Catalog. This repeated work is on the request path, including for an exact-looking query. Catalog management has a separate official search handler that must be inventoried so a migrated UI does not retain a second full-load search path. Full export, publication, and recovery legitimately require full snapshots and are not this hot-path optimization.

The current `catalog_records` schema already declares `UNIQUE (revision_sha256, vendor_key, icpn_key)`. D01 will verify whether the deployed SQLite schema uses that index for an explicit exact key lookup. A free-text `q=STM32F103C8T6` is a different contract: an exact hit is ranked first but longer matches must remain in the response and count. Do not silently replace free-text search with exact-only matching.

The 378.82 s documented in [CIDA-C CI](https://github.com/physicslu/plasma/actions/runs/48305599756/job/148309101401) is one full projection and multi-page parity test, not single-request time. Measure the old and new paths separately on the same fixture and machine before claiming an improvement. Do not restore the withdrawn Python Snapshot Cache experiment.

## Initial D01/D02 measurements (observed on the baseline)

The existing Engineering Publisher created an isolated, verified Product artifact from this main; the standard Product test helper seeded a disposable Controller SQLite copy. The active revision is `1e5ea2b658600102c5d30d8bf07e920981057471755c140dc2f85f61c459a438`, with **6,957 rows** and a **33,693,696-byte** database. Python 3.12.16 and SQLite 3.53.1 were used. No live database was touched.

| Workload | Observed | Boundaries |
| --- | ---: | --- |
| Explicit three-key SQL lookup, read-only | 0.0038 ms median, 250 samples, 1 row | Warm existing connection, SQL + fetch only; not a shipped endpoint |
| Existing Selector, `q=STM32F103C8T6&limit=20` | 658–726 ms, 2 matches | 4 local `search_response` calls; no HTTP transport |
| Existing Selector, `q=STM32F103&levels=1,2,3&limit=7&offset=7` | 640–765 ms, 121 total | Same four-call method, matching limit/offset |
| Existing Selector, `q=ATSAML&levels=1&limit=5` | 641–710 ms, 122 total | Same four-call method, L1 filter |

`EXPLAIN QUERY PLAN` reported `SEARCH catalog_records USING INDEX sqlite_autoindex_catalog_records_2 (revision_sha256=? AND vendor_key=? AND icpn_key=?)`. This confirms that **the explicit exact lookup needs no new index** for this schema. It does not measure the eventual improved HTTP path or justify an exact-only shortcut for customer free text: that query returns two results today. CPU was similar to wall time for these short runs. The process high-water RSS was 295,988 KiB including Publisher/seed work; it is not an isolated request-memory result. D02/D08 must still run the controlled HTTP cold/warm, scale and independent RSS comparisons before targets can be judged.

## Bounded implementation proposal

1. **Reuse the existing repository and Product SQLite authority.** Implement read-only exact lookup and general search where the current storage queries live. Reuse the existing composite key for exact identity when the measured query plan supports it. Let SQLite apply filters, sort, count and page. Use bound parameters and retain the current normalization (`casefold` and whitespace token behavior), substring matching, rank and deterministic tie-break ordering. Use one read transaction for active revision, visible count, total matches, selected rows and Profile links. Only materialize the returned page and necessary linked data in Python.
2. **Measure before changing schema.** Compare using the existing v5 schema versus minimal, deterministic query metadata or indexes if needed. Exact, prefix and arbitrary substring matching have different costs. An ordinary index is not proof of faster substring ranking. Do not introduce FTS5 unless a measured need and exact parity justify it. If SQL-derived metadata is needed, bind and validate it with the Product revision rather than creating a second catalog. No Redis, PostgreSQL, duplicate Registry, per-request manifest read or persistent cache of all ICPN objects.
3. **Separate integrity validation from ordinary reads without weakening it.** Keep full verification on initial open of an unverified revision, import, activation, recovery and a detected change. A healthy query uses only a verified revision. Validate the read transaction is tied to the verified file and revision; explicitly check DB replacement, external writes, same-revision mutation, restart and concurrent activation in WAL mode. A file timestamp or unchanged revision identifier alone is insufficient. [SQLite data_version](https://www.sqlite.org/pragma.html#pragma_data_version) may be a connection-local invalidation signal, not file identity or a substitute for integrity. Unknown state fails closed; corruption in a row outside the returned page must still cause the existing 503 behavior on the next search. Preserve authenticated Publisher binding, existing backup/restore and local Profile isolation.
4. **Cut over only after parity.** Preserve the existing REST payloads, levels, errors, rankings, counts, limits, pagination and authority. L0 stays hidden; L1 remains non-job-selectable; L2/L3 admission and execution authorization are unchanged. After replacement, remove only the superseded hot-path reader, not legitimate full-snapshot publication, export or recovery interfaces and not Customer Profiles. Product stays Research-free.

## WBS and evidence

| Milestone | Scope | Deliverable |
| --- | --- | --- |
| D01–D02 | Baseline, index inventory, observed query plan and timings | Actual Product artifact, representative exact/free-text/filter/deep-page inputs; [query plan](https://www.sqlite.org/eqp.html), cold/warm time, CPU, peak RSS, DB size. |
| D03–D05 | Native SQL, smallest proven index/schema delta, validation and invalidation | One revision per request; deterministic SQL parity and explicit failure behavior. |
| D06–D07 | Runtime cutover and regression | All exact rows/qualification and public API parity; L0–L3, Customer Profiles, file replacement, WAL, concurrent activation, missing and corrupt DB. |
| D08–D09 | Scalability and cleanup | Clearly labeled synthetic 10K/100K/1M datasets outside the Registry; no redundant product readers, LOC delta. |
| D10 | Exact HEAD and Gate 2 preflight | Single Draft PR on latest main with verified CI, rulesets, mergeability/review threads, WBS, measured before/after and open risks. Owner controls merge. |

Use matched principal workloads and request limits; report explicit-key SQL separately from free-text API and HTTP end-to-end. Distinguish fresh-process/first request from warm runs and disclose OS cache handling. Take enough repeated samples for P50/P95/P99; report process Peak RSS and CPU with the measurement boundary. Initial proposed targets: warm explicit exact P95 ≤10 ms, representative general/page P95 ≤100 ms, no Python memory proportional to all records, no data or authority drift. Measure real inputs on the same machine and record target misses rather than adjusting requirements to manufacture PASS.

**Outside this scope:** changes to #1720, manufacturer qualification/admission policy, OpenOCD Engine, PPU, FPGA, CBO, deployment, hardware and live database operations. No merge without Owner Gate 2. Follow the project Gate 1 process before edits to Product Runtime/schema.
