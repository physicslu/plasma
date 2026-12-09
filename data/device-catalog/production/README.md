# Plasma ICPN v1 Production Catalog

This directory defines the **runtime source of truth** for IC Part Numbers (ICPNs) used by Plasma product paths.

## Production boundary

`icpn-v1-manifest.json` is the **single authoritative source of truth** for the currently admitted Production scope. This README is descriptive documentation only; it intentionally does **not** duplicate mutable Production state such as the current family list, per-family row counts, or aggregate ICPN count.

The runtime does **not** load `research/openocd-parts-canonical.csv` as a product catalog.

To inspect the current admitted scope, validate and load the manifest through the production catalog implementation:

```bash
PYTHONPATH=software/python python -m plasma_web.device_catalog --json
```

The resulting metadata (`catalog_size`, `source_count`, and `taxonomy`) is derived from the manifest and its integrity-bound admitted CSV sources. Do not copy those mutable values back into this README as a second source of truth.

Only rows that have completed the evidence → admission → canonical lifecycle may be referenced by the production manifest. OpenOCD research candidates, CMSIS device names, ordering patterns, family aliases, inferred commercial numbers, and unadmitted rows are excluded from the runtime selection surface.

## Runtime behavior

At startup the production loader:

1. reads the manifest;
2. requires `status = production` and the exact-ICPN-only selection policy;
3. resolves each admitted source relative to the manifest;
4. verifies each source by both Git blob identity and SHA-256 content digest, then verifies the declared row count;
5. validates the admitted canonical CSV schema and required provenance fields;
6. rejects duplicate `(manufacturer, ICPN)` identities across sources;
7. computes a SHA-256 runtime catalog revision from the bound source content digests;
8. exposes only the validated aggregate view.

Failure is **fail-closed**. There is no fallback from the production catalog to the research/candidate catalog.

`PLASMA_DEVICE_CATALOG_MANIFEST` may select another manifest for a packaged/deployed product, but that manifest must pass the same integrity checks. `PLASMA_DEVICE_CATALOG_PATH` remains only as a deprecated explicit CSV helper for research/tools/tests and is not used by the default product loader.

## Product API and UI

`GET /api/devices/search` remains the stable product API. It is served only by Plasma Manager (Console BFF `GET /api/manager/devices/search`); the PPU Gateway has no Selector route (OPF S5-B).

The search surface supports:

- exact ICPN;
- ICPN prefix/partial match;
- Vendor;
- Family;
- combinations such as `STMicroelectronics STM32F4`.

The shared `ICPickerField` is consumed by both PMode and EMode through `ProgrammingJobPanel`, so both modes use the same admitted production catalog. The browser submits only `vendor + identifier`; the Gateway resolves that identity again against its server-owned production catalog before creating a Job or Batch. Browser display metadata is never authoritative.

## Evidence domains stay separate

Production admission proves two things for rows referenced by the current manifest:

- exact commercial ICPN identity has authoritative retained evidence;
- the row has a deterministic OpenOCD target mapping.

It does **not** prove physical programming support. PPU and Socket validation remain separate evidence domains and must continue to report `no_evidence` until a Programming Configuration has been physically verified.

## Catalog version and update policy

`catalog_version` is a product contract version, not a row counter. The semantic version and the runtime content revision serve different purposes.

The runtime catalog revision is a SHA-256 derived from the admitted source content and is intended for release/audit correlation. A product release therefore has both:

- a semantic catalog version from the manifest;
- a content revision SHA-256 derived from the admitted source bindings.

v1 uses **release-bound updates**, not hot reload. Updating the catalog requires:

1. complete the normal manufacturer/family evidence and canonical admission flow;
2. update the production manifest source list / row counts / Git blob and SHA-256 content bindings;
3. validate the actual Catalog delta against the current family/source admission and Qualification contracts; reuse still-valid accepted evidence;
4. pass production manifest/runtime tests;
5. pass API and Web IC Selector tests;
6. merge through the normal Plasma Merge Gate;
7. deploy through the separate deployment approval process.

A running process keeps the successfully validated catalog loaded for its lifetime. It does not silently reload a modified file from disk.

## Historical acceptance and current validation

Completed Catalog write transactions are immutable historical evidence, not perpetual constraints on the current Catalog. Preserve their approval records, receipts, frozen digests, source evidence and replay scripts. Reproduce a historical acceptance against its accepted Git revision, not by rewinding the mutable current manifest or family CSVs. For example, OpenOCD v6.21 is recorded in PR #776 (merge `c53fcebf53183a5167f0a52bdd19581522da4153`) and v6.31 in PR #791 (merge `c597d14fca5ea3c0b021d740c45001efdddaf46b`; write `6034bd16197d655917b0c7450b218ad8e679335e`, approval/receipt `762879bdcbea7ff39e98c5b2f28029fb780a083b`). Their original workflow and code are retained in Git history; their historical scripts and evidence are not changed by the retirement of those workflow entrypoints.

Current CI owns current source descriptor/hash/row-count/schema/identity checks, per-exact backend provenance, the current Catalog Level and admission/qualification contracts, and applicable family/coverage/runtime regressions. A legitimate source revision must not be rejected solely because it no longer matches a completed transaction's frozen global manifest or historical mapping count. TODO-only changes must not trigger historical Catalog acceptance. Do not replace these retired live transaction gates with new per-revision rewind functions, nor waive current fail-closed integrity, Qualification, or execution-admission checks.

## ICPN v1 Production Ready acceptance

Phase 3.2 is complete only when all of the following are true:

- runtime default contains exactly the exact ICPNs referenced by the authoritative Production manifest;
- runtime metadata is derived from the loaded manifest and its integrity-bound sources rather than from documentation constants;
- research-only candidate identifiers cannot be selected through the product API;
- production source integrity failures stop catalog loading;
- `/api/devices/search` exposes package/memory/mapping/provenance and catalog revision data;
- both PMode and EMode consume the same shared admitted-ICPN picker;
- server-side Job/Batch target resolution rejects identities outside the production catalog;
- ICPN/OpenOCD evidence remains explicitly separate from PPU/Socket physical validation;
- the current admitted source bindings and applicable current admission/qualification regressions remain green; completed historical transactions are not permanent live-Catalog locks.

Deployment, service restart, FPGA/Z2 work, and real-IC programming are outside Phase 3.2 and require their own approval gates.

### HCD-01 mixed historical/current checks

Completed F2 4.3D/4.3G, U0.5 and C0.5 publication replay remains in the original scripts and Git history. Active entrypoints select the remaining current metadata, admission-denial, and isolated writer tests explicitly; the C0.5 publisher is not a current CI validator. Historical F4 4.2AJ/AK inventory counts and Phase 4.2AL/4.3A classification/prioritization replays are not live acceptance gates; retained lifecycle evidence validators, live catalog/REST exclusion checks, and current coverage inventory still run. Current family count and source bytes are derived from the authoritative manifest, not a historical inventory constant. Original mixed scripts before HCD-01 are available at `19e51c3ce6fd49b052cabde3288957c7d7357185`. No Catalog data, Qualification Registry or execution authority change.

F4: the active workflows select current/retained-evidence methods, not historical materialization methods. Later phase checks validate actual current rows, exact metadata, current inventory partition and residual blocked bases without requiring the historical 384/387-row snapshot or rewinding v6.16. Historical receipt and plan hashes still bind immutable historical files. Generic writer/idempotence/negative tests remain in the existing admission framework; F2's family dispatcher retains original-evidence mutation tests rather than rebuilding the 4.3E/H historical catalog. Historical validators remain directly accessible at their original revision, including the pre-HCD reference above.

F2 policy closure: the completed 4.3C/F policy CLI replays are retired from live CI; current metadata and rejection tests run the actual row builders against immutable approved 4.3D/G candidate inputs. Both D and G generic writer idempotence and stale-input tests run with isolated fixtures. The generic bounded-policy and actual admission/write APIs retain their explicit transaction bindings; no live qualification/admission authority or writer safeguards are altered. Historical policy baseline and snapshot assertions remain reproducible at the original pre-HCD Git revision.

CIDA-B integration: preserve the Product artifact consumer boundary and the existing `seed_product_catalog()` fixture. F4 AJ/AK and F2 D/G runtime/REST checks remain in the ICPN SQLite pytest suite (`test_device_catalog*.py`); remove their duplicate standalone invocations from current research validation. Research lifecycle evidence continues to be checked there. The two F4 Product tests use a current family-presence check rather than a frozen historical family size.
