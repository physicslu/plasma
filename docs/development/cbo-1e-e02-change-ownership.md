# CBO-1E E02 — Change ownership and contract classification

Status: Gate 1 E02 mapping and owner-approved E08 bounded shadow closeout; no active CI suppression. Tracking issue #1646, draft PR #1653. Observed source baseline: `51e21cced6396ff29c5402392f2a3e538454ac39`. E01 exact-head CI: nine observed successful PR workflows. This document does not authorize suppression of any check, publication, deployment, hardware operation or merge.

## Authority and boundary

Reuse `.github/component-ownership.json` for exact source ownership (273 inventory entries at the baseline, under scripts and tools/engineering), `.github/ci-workstreams.json` for primary workstream ownership, and `.github/validate-component-ownership.py` for the existing inventory and product shipment checks. Do not duplicate their inventories or infer product impact from the shipment policy. A single owner can have several affected contracts; a workstream is not a dependency graph.

The following mapping assigns *direct* contract labels, not required jobs. E03 supplies reviewed directional edges; E04 implements deterministic classification and reasons; E05–E07 retain existing validation until separately qualified. All matching applicable contract labels are retained. An exact inventory entry takes precedence for ownership but never excludes additional contract labels. A missing, conflicting or unreviewed mapping is UNKNOWN, not documentation-only or data-only.

## Direct mapping

| Contract label | Source selector / authority | Qualification boundary |
| --- | --- | --- |
| CATALOG_DATA | Production manifest at data/device-catalog/production/icpn-v1-manifest.json and sources referenced by either base or head manifest | Commercial identity, admitted source integrity, revision and catalog consumers; apply the content rule below before calling it data-only. |
| CATALOG_SCHEMA | Manifest schema/selection policy/version; canonical CSV headers and loader; software/python/plasma_web/device_catalog.py, catalog_sqlite*.py, catalog_product_projection.py, legacy_device_selector.py | Loader, storage, projection and selector contract; not an ordinary row update. |
| CATALOG_ADMISSION | Catalog canonical mapping, provenance, qualification and promotion code/data; data/ic-support/admission/, software/python/plasma_web/backend_*.py, catalog_promotion_framework.py, family_ready.py, programming_qualification.py, route_evidence_admission.py, catalog_engineering*.py, vendor-specific qualification and guard modules | Commercial identity, provider mapping and execution admission remain distinct; no readiness escalation inferred from ICPN visibility. |
| CATALOG_RESEARCH | data/device-catalog/research/ not referenced by either manifest; data/ic-support/research/, evidence/, evidence-pack/, manufacturer-baseline/ | Research and provenance; never exclude product impact if referenced by another contract or authority is unresolved. Unclassified files retain UNKNOWN. |
| PROGRAMMING_PROFILE | data/ic-support/profiles/, socket-profiles/, bindings/, execution-ir/, schema/, data/opf/programming-routes/; software/python/plasma_core/ic_support.py and manufacturer_device_basic.py | Programming algorithm, geometry, package/pin, voltage, option/security and route applicability. |
| ENGINE | release/plasma-openocd-engine.json, plasma-openocd-engine-artifacts.json, release/openocd-qualification/, release/openocd.json, data/ic-support/target/, software/native/swd/, scripts/ci/inject-plasma-openocd5088-native.py and inputs referenced by engine manifest | Separate compile, packaging and qualification input contracts; include native ABI where applicable. |
| RUNTIME | software/python/plasma_server/, plasma_interfaces/, plasma_handlers/, plasma_opf/, native/, software/native/pin_router/, the PS control plane under ps/ (also DEPLOYMENT), and exact ppu.ps.runtime/root/providers/bootstrap/install ownership | PPU PS runtime, Site ownership, providers and safety. Shipment does not imply deployment authority. |
| CONTROLLER_API | controller/manager/src/plasma_manager/, controller/storage/src/plasma_web/, software/python/plasma_client/, plasma_web/ product modules; software/python/plasma_core/protocol.py, models.py, enums.py, errors.py | Manager/BFF/API, identity resolution and shared wire semantics; Catalog-specific modules keep their additional labels. |
| WEB | controller/web/, controller/bff/, controller/integration/ | Browser selector, API consumers, UI/build/test contracts; cannot grant execution authority. |
| PL | pl/; tools.build.pl ownership | RTL, constraints, implementation, simulation and FPGA image. |
| PS_PL_ABI | software/native/swd/, software/native/pin_router/, software/python/plasma_interfaces/ MMIO/driver/pin-router/site-safety interfaces; pl/ register/port contracts and driver-consumed definitions | Both producer and consumer contract labels when applicable. Until a narrower reviewed mapping exists, conservatively include this label for PL source and interface changes. |
| DEPLOYMENT | controller/packaging/, controller/utilities/, release/product.json, render.yaml, exact tools.packaging/tools.deployment/controller.install ownership; product input closure in component-ownership.json | Bundle v3, release identity, installer and product packaging, including shared shipped source. |
| SHARED | software/python/plasma_core/, pyproject.toml, config/, controller/manager/config/, utilities/plasmactl/, shared.cli and relevant build/CI/test owners | Shared source, protocol, dependencies and build/test infrastructure; use known contracts where possible, UNKNOWN when affected domains cannot be bounded. |
| CI_GOVERNANCE | .github/, scripts/ci/, tools/ci/, workflow archives under docs/archive/ci-workflows/, AGENTS.md, repository development contracts | Existing trigger, required-check, evidence, security and ownership contracts. Archive is not a live trigger but lifecycle changes affect CI governance. |
| DOCUMENTATION | Reviewed non-executable prose only, including ordinary README files | Do not treat normative contracts, embedded executable recipes, generated input, link targets or CI archives as harmless prose solely because of extension. |
| UNKNOWN | Any unmatched path, uncertain content, unreviewed shared dependencies, unavailable evidence | Fail closed to full relevant validation (full CI if unbounded); retain other known labels. |

Relocated Python package roots (controller/manager/src/, controller/storage/src/, software/mock/src/) are classified by their logical package path (software/python/<package>/...), so a relocation alone never changes a label; ownership still uses the physical path. Paths relative to repository root. Entries written with a trailing slash denote a directory subtree. Bare module names in a row follow the immediately preceding directory; wildcard notation is descriptive, not an executable matcher. Tests, examples, firmware, specs, tools and other roots without a reviewed precise contract must retain UNKNOWN unless resolved through the existing ownership inventory and a documented affected contract. Do not infer "unrelated" from absence in this table.

## ICPN data-only decision

The production directory does not contain the admitted CSV payloads. At the observed baseline, the manifest references 36 sources under the research directory. The loader defines 19 ADMITTED_CANONICAL_FIELDS, observed in ST STM32F0, NXP MCX and Microchip PIC32MX source headers. File extension and directory alone are insufficient. Production Catalog README requires retained historical family, manifest/runtime, API and Web IC Selector tests for catalog updates; do not drop those consumers.

A narrow data-only candidate requires all of the following, to be implemented in E04:

1. Parse base and head manifest and bound CSVs as data, without importing changed product code. Resolve source paths against the manifest in both trees. Reject malformed/duplicate identities, missing inputs, unsupported schemas, ambiguous paths or invalid binding evidence. Verify the declared Git blob, SHA-256 and row-count contract. Never use only the HEAD manifest to decide whether a deleted source was product input.
2. Unchanged manifest contract (schema_version, catalog_id, catalog_version, status, selection_policy); for a narrow candidate, same source set and manufacturer/family/path binding, with only row_count/git_blob_sha/sha256 changes. A new or removed source or other manifest semantic change is CATALOG_ADMISSION or CATALOG_SCHEMA as applicable, not automatically data-only.
3. Unchanged CSV header and unique (manufacturer, icpn) keys. For a deliberately conservative initial rule, permit only changes to temperature_grade on existing identities. Other metadata changes, new/removed identities, or identity/qualification changes require explicit admission/consumer review; this initial allowlist is intentionally narrow until E03/E04 establish a broader safe semantic predicate. Never ignore changed series, base_device, package, pin_count, flash_size, option_suffix, cmsis_device_name, existing_identifier, existing_identifier_kind, mapping_status, openocd_target_config, source_type, source_reference, source_authority or verification_status: retain CATALOG_ADMISSION and relevant programming/engine contract labels. Even new exact identities mapped to an existing provider must demonstrate applicability before a future broader data-only rule.
4. No changed schema, source loader, product projection, profile, route, provider/engine, ABI, shared tooling, workflow or other unresolved path. A mixed diff retains all applicable labels. Research evidence referenced by an admitted source or other contract must be included in the review, not silently ignored.
5. Data-only is a candidate label for impact analysis, not permission to skip checks. Catalog consumer validation and CBO-1D exact-input evidence rules remain intact.

## Acceptance cases for E03/E04 and later regression

| Example | Expected direct labels / disposition |
| --- | --- |
| Existing STM32F0 identity temperature_grade correction with valid manifest rebinding only | CATALOG_DATA, narrow data-only candidate; consumer checks remain |
| Same CSV but changed openocd_target_config or mapping_status | CATALOG_DATA + CATALOG_ADMISSION + ENGINE; not data-only |
| Changed flash_size, package or pin_count | CATALOG_DATA + CATALOG_ADMISSION + PROGRAMMING_PROFILE; not data-only |
| New exact ICPN or source removal | CATALOG_DATA + CATALOG_ADMISSION; not data-only |
| Changed canonical header or manifest selection_policy | CATALOG_SCHEMA + CATALOG_DATA; not data-only |
| Changed catalog_sqlite_repository.py | CATALOG_SCHEMA plus applicable Controller contracts |
| Changed programming/memory-geometry profile | PROGRAMMING_PROFILE |
| Changed engine manifest native_driver.driver_abi | ENGINE + PS_PL_ABI |
| Changed software/native/pin_router/ source | RUNTIME + PS_PL_ABI; ENGINE if referenced by its input closure |
| Changed pl/rtl/ source | PL + PS_PL_ABI (conservative) |
| Changed controller/web/app/ source | WEB |
| Changed scripts/ppu-runtime.py | Existing exact ownership plus RUNTIME/DEPLOYMENT as applicable |
| Changed controller/packaging/ or release/product.json | DEPLOYMENT |
| Changed shared protocol plus Catalog data | Union of direct labels, not data-only |
| Unknown new file or unavailable base diff | UNKNOWN; no skip |
| Rename/delete of a manifest-bound CSV | Inspect both old and new paths and manifests; not data-only until proven |
| Archived workflow or active workflow modification | CI_GOVERNANCE, not ordinary documentation |

The table is the original E02 expectation set, not a claim that every row has an independent real-world run. E03–E07 implemented the shadow graph, classifier and read-only event/path comparison. Hosted semantic and real Git-fixture regression passed at 133f7924fe41 and 2c6d8ab1c180. Actual suppression remains prohibited.

## E08 bounded closeout (owner-approved)

Freeze the analyzer as advisory-only. E01 archived 218 of the 322 baseline workflow definitions, leaving 104 active at the reviewed head. Retain the five historical PR baseline snapshots in .github/cbo-impact-baseline: 52 completed workflow runs, 114 job records, 7,130 elapsed runner seconds (not billed minutes or wall-clock critical path). The five replayed cases selected full validation; observed candidate and measured saved time are both zero. Static inspection of 37 actual Catalog manifest/source paths found no match for the four reviewed FPGA PR filters (and none for their existing push filters). Do not attribute pre-existing exclusions to this work.

Ordinary changes generate only the current shadow classification. Analyzer, baseline, workflow, archive or covered governance changes run full fixture regression, historical replay and direct archived-workflow caller audit in the existing Repository contracts route-contracts job. The advisory report does not control downstream validation jobs. Unknown/privileged routes remain preserved. No new workflow, Framework, publication, deployment or hardware authority.

Direct same-repository reusable-workflow references and workflow_run display-name references are checked against archived definitions. Dynamic, CLI and external callers are not exhaustively established; classic branch protection detail was inaccessible (HTTP 403), while the branch summary reported disabled and the active main ruleset contained no required status-check rule. Owner-approved retirement remains bounded; no additional archival in E08.

Actual optimization savings and a complete false-negative audit for future suppression are NOT_VERIFIED and explicitly outside this bounded shadow closeout. Do not change real CI scheduling based on this analysis without a separately approved implementation scope. Exact-head CI and final PR status remain the actual Gate 2 preflight evidence.

## RAO M2-07 layout update and D01–D12 projection

The classifier follows the M1+M2 layout above (retired software/web/ and packaging/ roots now fail closed to UNKNOWN). Each classified path also carries `ci_domains`, a projection onto the original RAO D01–D12 build domains (docs/architecture/repository-target-architecture.md): target path prefixes first, then the ownership component for retained sources (for example scripts/ppu_site_engine.py → ppu.ps.runtime → D04), and D12 for any component-local tests/ directory. Unmatched paths (docs, .github, utilities/) are `UNMAPPED`. The projection is evidence only: routing, closure and full-validation decisions remain on the contract graph, and no job is selected, skipped or suppressed by it. The self-test holds one positive path per domain, cross-domain negatives, and relocated-package label parity.

