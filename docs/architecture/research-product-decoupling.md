# Research–Product Decoupling (CIDA-B)

Owner direction: Research Software produces qualified data; Product Software
consumes qualified data; Research Software is not Product Software. Baseline
`main` `19e51c3ce6fd49b052cabde3288957c7d7357185`. No Engine, Runtime behaviour,
CBO policy, SQLite schema, Catalog Level, research algorithm or Qualification
Policy change. No new Qualification Framework, Publisher or Gate.

## Boundary

| Domain | Location | Shipped | Imports |
|---|---|---|---|
| Research | `catalog/research/` | never | Shared Product Data Model |
| Qualification | `catalog/qualification/` | never | Research, Shared Product Data Model |
| Engineering Publisher | `catalog/catalog_engineering_repository.py`, `catalog/catalog_engineering_display.py` | never | Qualification, Product Projection/Storage contract |
| Research tests | `catalog/tests/` | never | all of the above |
| Product Catalog storage / projection / selector | `controller/storage/src/plasma_web/catalog_*` | Controller | Product only |
| Product Data Model | `software/python/plasma_web/device_catalog.py`, `runtime_evidence_root.py` | Controller | Product only |
| Product Runtime | Controller, Manager, PPU, PS, PL | yes | never `catalog` |
| Product Data | `product.sqlite3` + `product-revision.json` | Controller (Manager catalog) | — |

`catalog` is a namespace package imported from the repository root (no
`__init__.py`), the same way as `pl.hil`. It is not a Python distribution; the
Engineering Publisher adds the repository root to `sys.path` only for the
`publish-catalog` command. The Controller wheelhouse rejects any wheel member
under `catalog/` and probes the clean install for it; the PPU zipapp is built
from Product sources only and keeps its existing Controller-only Catalog
exclusions (`scripts/ppu-runtime.py:CATALOG_ONLY_MODULES`).

## Dependency inversion

`plasma_web.catalog_sqlite_repository.CatalogSqliteShadowRepository` is the
Product storage class: it reads only Product schema v5, installs verified
artifacts, keeps Controller-local records/Profiles, backup/restore and
rollback. It has no engineering operation, compatibility schema, or lazy
Research import.
Engineering SQLite staging, publication, export, and whole-Registry
projection were retired after the #1824 evidence custody audit. Git Accepted
Results are the only Product Catalog authority; original source and physical
evidence remain owned by Research and their Git locks. Previously retained
Engineering databases and adjacent evidence are not modified by retirement.
`publish_product_catalog()` is the single Engineering Publisher entry point used
by `control-station-runtime.py publish-catalog` and by tests.

The former `PLASMA_CATALOG_PRODUCT_ONLY` switch is retired from current Product
code: the Product is unconditionally product-only. `plasmactl` still writes it
into the Manager unit because retained older releases on a host read it.

## Artifact flow

```text
data/ + release/ evidence ──► catalog/ (Research, Qualification) ──► publish-catalog
      ──► product.sqlite3 + product-revision.json ──► Component Artifact Cache (trusted main)
      ──► Controller build (--catalog-artifact/--catalog-revision), Mock CD, Mock Browser, Product tests
```

Product builds require `--catalog-artifact` and `--catalog-revision`; the
implicit in-build Research fallback is removed. CI resolves the artifact from
the trusted-main Component Artifact Cache and runs the explicit Engineering
Publisher only on a cache miss. Seeding verifies the revision; a missing,
mismatched or modified artifact fails closed.

## CI routing

| Change | Validation |
|---|---|
| `catalog/research/`, `catalog/qualification/`, `catalog/*.py`, `catalog/tests/` | Python ICPN SQLite (Catalog CI) and their dedicated family workflows |
| Product Catalog data the Publisher reads | Catalog CI, enforced from a traced real publish (`catalog/tests/test_publisher_input_routing.py`) |
| Shared Product contract (Data Model, Projection, SQLite reader) | Catalog CI and the Product consumers (PS, Mock CD, Mock Browser) |
| Controller / Manager / PS Runtime | Runtime CI; not Catalog CI |

`scripts/tests/test-ci-domain-boundaries.py` (`validate_research_product_isolation`)
checks: no Product source imports or names a Research module; no Research
module name reappears in a Product package; the Publisher import closure and
representative Research/NXP/ST/Microchip/test paths route Catalog CI and never
PS, Mock CD, Mock Browser, Z2/PPU release or Web; shared contracts still route
the Product consumers. The real wheelhouse router is exercised on Git-backed
commits for the same Research paths.

The Catalog artifact key (`tools/ci/component-artifact-cache.py:catalog_inputs`)
uses the Publisher's static import closure (47 files: 43 Research, 4 Product);
the committed data export stays conservative. The Controller wheel key no
longer has an engineering exclusion list: Research is outside the Product
package sources.

## data/ Python scripts

`data/` holds 1,104 tracked Python files (213 cited by immutable evidence, 202
by workflows). They are not in any Product package. They are not moved here:
moving them would rewrite evidence-pinned paths. Minimal follow-up: move the
unpinned research tools to `catalog/research/` family by family with their
workflows.

## Source migration mapping

Module identities are replaced, not aliased: no compatibility module remains at
an old path. Frozen research evidence that names an old source path
(`data/device-catalog/research/NXP_277_GAP_AND_212_PROFILE_V6.md`,
`data/ic-support/research/stm32l0-qualification-candidates-v1.json`) is historical
provenance and is not rewritten.

| Old path | New path | Old → new module | Import consumers | Refs in docs/evidence, data, handover |
|---|---|---|---|---|
| `software/python/plasma_core/ic_support.py` | `catalog/research/ic_support.py` | `plasma_core.ic_support` → `catalog.research.ic_support` | 7 | 0 |
| `software/python/plasma_core/manufacturer_device_basic.py` | `catalog/research/manufacturer_device_basic.py` | `plasma_core.manufacturer_device_basic` → `catalog.research.manufacturer_device_basic` | 2 | 0 |
| `software/python/plasma_web/backend_candidate_registry.py` | `catalog/qualification/backend_candidate_registry.py` | `plasma_web.backend_candidate_registry` → `catalog.qualification.backend_candidate_registry` | 10 | 0 |
| `software/python/plasma_web/backend_provenance.py` | `catalog/qualification/backend_provenance.py` | `plasma_web.backend_provenance` → `catalog.qualification.backend_provenance` | 5 | 0 |
| `software/python/plasma_web/backend_source_reference.py` | `catalog/qualification/backend_source_reference.py` | `plasma_web.backend_source_reference` → `catalog.qualification.backend_source_reference` | 5 | 0 |
| `software/python/plasma_web/c5_host_loader_guard.py` | `catalog/qualification/c5_host_loader_guard.py` | `plasma_web.c5_host_loader_guard` → `catalog.qualification.c5_host_loader_guard` | 2 | 0 |
| `software/python/plasma_web/catalog_engineering_display.py` | `catalog/catalog_engineering_display.py` | `plasma_web.catalog_engineering_display` → `catalog.catalog_engineering_display` | 7 | 0 |
| `software/python/plasma_web/catalog_engineering_repository.py` | `catalog/catalog_engineering_repository.py` | `plasma_web.catalog_engineering_repository` → `catalog.catalog_engineering_repository` | 30 | 1 |
| `software/python/plasma_web/family_ready.py` | `catalog/qualification/family_ready.py` | `plasma_web.family_ready` → `catalog.qualification.family_ready` | 3 | 0 |
| `software/python/plasma_web/h5_host_readback_guard.py` | `catalog/qualification/h5_host_readback_guard.py` | `plasma_web.h5_host_readback_guard` → `catalog.qualification.h5_host_readback_guard` | 2 | 0 |
| `software/python/plasma_web/microchip_phase1_admission_guard.py` | `catalog/qualification/microchip_phase1_admission_guard.py` | `plasma_web.microchip_phase1_admission_guard` → `catalog.qualification.microchip_phase1_admission_guard` | 4 | 0 |
| `software/python/plasma_web/microchip_pic32mx_route_evidence.py` | `catalog/qualification/microchip_pic32mx_route_evidence.py` | `plasma_web.microchip_pic32mx_route_evidence` → `catalog.qualification.microchip_pic32mx_route_evidence` | 3 | 0 |
| `software/python/plasma_web/microchip_saml1x_route_evidence.py` | `catalog/qualification/microchip_saml1x_route_evidence.py` | `plasma_web.microchip_saml1x_route_evidence` → `catalog.qualification.microchip_saml1x_route_evidence` | 2 | 0 |
| `software/python/plasma_web/microchip_upstream_openocd_evidence.py` | `catalog/qualification/microchip_upstream_openocd_evidence.py` | `plasma_web.microchip_upstream_openocd_evidence` → `catalog.qualification.microchip_upstream_openocd_evidence` | 2 | 0 |
| `software/python/plasma_web/nxp_manufacturer_device_evidence.py` | `catalog/qualification/nxp_manufacturer_device_evidence.py` | `plasma_web.nxp_manufacturer_device_evidence` → `catalog.qualification.nxp_manufacturer_device_evidence` | 4 | 1 |
| `software/python/plasma_web/nxp_mcxa_route_evidence.py` | `catalog/qualification/nxp_mcxa_route_evidence.py` | `plasma_web.nxp_mcxa_route_evidence` → `catalog.qualification.nxp_mcxa_route_evidence` | 2 | 0 |
| `software/python/plasma_web/nxp_s12xe_route_evidence.py` | `catalog/qualification/nxp_s12xe_route_evidence.py` | `plasma_web.nxp_s12xe_route_evidence` → `catalog.qualification.nxp_s12xe_route_evidence` | 2 | 0 |
| `software/python/plasma_web/nxp_s12g_route_evidence.py` | `catalog/qualification/nxp_s12g_route_evidence.py` | `plasma_web.nxp_s12g_route_evidence` → `catalog.qualification.nxp_s12g_route_evidence` | 2 | 0 |
| `software/python/plasma_web/nxp_mpc5604b_route_evidence.py` | `catalog/qualification/nxp_mpc5604b_route_evidence.py` | `plasma_web.nxp_mpc5604b_route_evidence` → `catalog.qualification.nxp_mpc5604b_route_evidence` | 2 | 0 |
| `software/python/plasma_web/nxp_s12p_route_evidence.py` | `catalog/qualification/nxp_s12p_route_evidence.py` | `plasma_web.nxp_s12p_route_evidence` → `catalog.qualification.nxp_s12p_route_evidence` | 2 | 0 |
| `software/python/plasma_web/nxp_s12xs_route_evidence.py` | `catalog/qualification/nxp_s12xs_route_evidence.py` | `plasma_web.nxp_s12xs_route_evidence` → `catalog.qualification.nxp_s12xs_route_evidence` | 2 | 0 |
| `software/python/plasma_web/nxp_k10_route_evidence.py` | `catalog/qualification/nxp_k10_route_evidence.py` | `plasma_web.nxp_k10_route_evidence` → `catalog.qualification.nxp_k10_route_evidence` | 2 | 0 |
| `software/python/plasma_web/nxp_mpc5602b_route_evidence.py` | `catalog/qualification/nxp_mpc5602b_route_evidence.py` | `plasma_web.nxp_mpc5602b_route_evidence` → `catalog.qualification.nxp_mpc5602b_route_evidence` | 2 | 0 |
| `software/python/plasma_web/nxp_mpc5603b_route_evidence.py` | `catalog/qualification/nxp_mpc5603b_route_evidence.py` | `plasma_web.nxp_mpc5603b_route_evidence` → `catalog.qualification.nxp_mpc5603b_route_evidence` | 2 | 0 |
| `software/python/plasma_web/nxp_mpc5746c_route_evidence.py` | `catalog/qualification/nxp_mpc5746c_route_evidence.py` | `plasma_web.nxp_mpc5746c_route_evidence` → `catalog.qualification.nxp_mpc5746c_route_evidence` | 2 | 0 |
| `software/python/plasma_web/nxp_mpc5748g_route_evidence.py` | `catalog/qualification/nxp_mpc5748g_route_evidence.py` | `plasma_web.nxp_mpc5748g_route_evidence` → `catalog.qualification.nxp_mpc5748g_route_evidence` | 2 | 0 |
| `software/python/plasma_web/nxp_mpc5607b_route_evidence.py` | `catalog/qualification/nxp_mpc5607b_route_evidence.py` | `plasma_web.nxp_mpc5607b_route_evidence` → `catalog.qualification.nxp_mpc5607b_route_evidence` | 2 | 0 |
| `software/python/plasma_web/nxp_mpc5605bk_route_evidence.py` | `catalog/qualification/nxp_mpc5605bk_route_evidence.py` | `plasma_web.nxp_mpc5605bk_route_evidence` → `catalog.qualification.nxp_mpc5605bk_route_evidence` | 2 | 0 |
| `software/python/plasma_web/nxp_mpc5606bk_route_evidence.py` | `catalog/qualification/nxp_mpc5606bk_route_evidence.py` | `plasma_web.nxp_mpc5606bk_route_evidence` → `catalog.qualification.nxp_mpc5606bk_route_evidence` | 2 | 0 |
| `software/python/plasma_web/nxp_mpc5602d_route_evidence.py` | `catalog/qualification/nxp_mpc5602d_route_evidence.py` | `plasma_web.nxp_mpc5602d_route_evidence` → `catalog.qualification.nxp_mpc5602d_route_evidence` | 2 | 0 |
| `software/python/plasma_web/nxp_mpc5604c_route_evidence.py` | `catalog/qualification/nxp_mpc5604c_route_evidence.py` | `plasma_web.nxp_mpc5604c_route_evidence` → `catalog.qualification.nxp_mpc5604c_route_evidence` | 2 | 0 |
| `software/python/plasma_web/openocd_provider_registry.py` | `catalog/qualification/openocd_provider_registry.py` | `plasma_web.openocd_provider_registry` → `catalog.qualification.openocd_provider_registry` | 8 | 0 |
| `software/python/plasma_web/physical_compatibility.py` | `catalog/qualification/physical_compatibility.py` | `plasma_web.physical_compatibility` → `catalog.qualification.physical_compatibility` | 3 | 0 |
| `software/python/plasma_web/route_evidence_admission.py` | `catalog/qualification/route_evidence_admission.py` | `plasma_web.route_evidence_admission` → `catalog.qualification.route_evidence_admission` | 20 | 0 |
| `software/python/plasma_web/catalog_promotion_framework.py` | `catalog/qualification/catalog_promotion_framework.py` | `plasma_web.catalog_promotion_framework` → `catalog.qualification.catalog_promotion_framework` | 9 | 0 |
| `software/python/plasma_web/nxp_kl25_qualification.py` | `catalog/qualification/nxp_kl25_qualification.py` | `plasma_web.nxp_kl25_qualification` → `catalog.qualification.nxp_kl25_qualification` | 5 | 0 |
| `software/python/plasma_web/openocd_software_qualification.py` | `catalog/qualification/openocd_software_qualification.py` | `plasma_web.openocd_software_qualification` → `catalog.qualification.openocd_software_qualification` | 9 | 1 |
| `software/python/plasma_web/programming_qualification.py` | `catalog/qualification/programming_qualification.py` | `plasma_web.programming_qualification` → `catalog.qualification.programming_qualification` | 50 | 1 |
| `software/python/plasma_web/stm32f0_qualification.py` | `catalog/qualification/stm32f0_qualification.py` | `plasma_web.stm32f0_qualification` → `catalog.qualification.stm32f0_qualification` | 2 | 0 |
| `software/python/plasma_web/stm32f103_low_density_candidate.py` | `catalog/qualification/stm32f103_low_density_candidate.py` | `plasma_web.stm32f103_low_density_candidate` → `catalog.qualification.stm32f103_low_density_candidate` | 4 | 0 |
| `software/python/plasma_web/stm32f2_qualification.py` | `catalog/qualification/stm32f2_qualification.py` | `plasma_web.stm32f2_qualification` → `catalog.qualification.stm32f2_qualification` | 2 | 0 |
| `software/python/plasma_web/stm32f3_qualification.py` | `catalog/qualification/stm32f3_qualification.py` | `plasma_web.stm32f3_qualification` → `catalog.qualification.stm32f3_qualification` | 2 | 0 |
| `software/python/plasma_web/stm32f4_qualification.py` | `catalog/qualification/stm32f4_qualification.py` | `plasma_web.stm32f4_qualification` → `catalog.qualification.stm32f4_qualification` | 2 | 0 |
| `software/python/plasma_web/stm32f7_qualification.py` | `catalog/qualification/stm32f7_qualification.py` | `plasma_web.stm32f7_qualification` → `catalog.qualification.stm32f7_qualification` | 3 | 0 |
| `software/python/plasma_web/stm32g0_qualification.py` | `catalog/qualification/stm32g0_qualification.py` | `plasma_web.stm32g0_qualification` → `catalog.qualification.stm32g0_qualification` | 2 | 0 |
| `software/python/plasma_web/stm32g4_qualification.py` | `catalog/qualification/stm32g4_qualification.py` | `plasma_web.stm32g4_qualification` → `catalog.qualification.stm32g4_qualification` | 2 | 0 |

| Old test path | New test path |
|---|---|
| `software/python/tests/test_c5_host_loader_guard_v1.py` | `catalog/tests/test_c5_host_loader_guard_v1.py` |
| `software/python/tests/test_catalog_promotion_framework.py` | `catalog/tests/test_catalog_promotion_framework.py` |
| `software/python/tests/test_h5_host_readback_guard_v1.py` | `catalog/tests/test_h5_host_readback_guard_v1.py` |
| `software/python/tests/test_ic_selector_evidence_consistency_gate_a.py` | `catalog/tests/test_ic_selector_evidence_consistency_gate_a.py` |
| `software/python/tests/test_ic_support_resolver.py` | `catalog/tests/test_ic_support_resolver.py` |
| `software/python/tests/test_icpn_backend_candidate_registry_v1.py` | `catalog/tests/test_icpn_backend_candidate_registry_v1.py` |
| `software/python/tests/test_icpn_backend_provenance_v1.py` | `catalog/tests/test_icpn_backend_provenance_v1.py` |
| `software/python/tests/test_icpn_backend_source_reference_v1.py` | `catalog/tests/test_icpn_backend_source_reference_v1.py` |
| `software/python/tests/test_kl25_runtime_root_contract_v1.py` | `catalog/tests/test_kl25_runtime_root_contract_v1.py` |
| `software/python/tests/test_manufacturer_device_basic.py` | `catalog/tests/test_manufacturer_device_basic.py` |
| `software/python/tests/test_microchip_pic32mx_893_l1_admission.py` | `catalog/tests/test_microchip_pic32mx_893_l1_admission.py` |
| `software/python/tests/test_microchip_saml1x_route_evidence.py` | `catalog/tests/test_microchip_saml1x_route_evidence.py` |
| `software/python/tests/test_nxp_batch_l1_admission.py` | `catalog/tests/test_nxp_batch_l1_admission.py` |
| `software/python/tests/test_nxp_k10_l1_admission.py` | `catalog/tests/test_nxp_k10_l1_admission.py` |
| `software/python/tests/test_nxp_kl25_current_provider_candidate_v1.py` | `catalog/tests/test_nxp_kl25_current_provider_candidate_v1.py` |
| `software/python/tests/test_nxp_kl25_source_review_v2.py` | `catalog/tests/test_nxp_kl25_source_review_v2.py` |
| `software/python/tests/test_nxp_lpc111x_l1_admission.py` | `catalog/tests/test_nxp_lpc111x_l1_admission.py` |
| `software/python/tests/test_nxp_lpc11u6x_l1_admission_v1.py` | `catalog/tests/test_nxp_lpc11u6x_l1_admission_v1.py` |
| `software/python/tests/test_nxp_lpc11uxx_l1_admission.py` | `catalog/tests/test_nxp_lpc11uxx_l1_admission.py` |
| `software/python/tests/test_nxp_lpc81x_lpc11u24_l1_admission_v1.py` | `catalog/tests/test_nxp_lpc81x_lpc11u24_l1_admission_v1.py` |
| `software/python/tests/test_nxp_manufacturer_device_evidence_v6.py` | `catalog/tests/test_nxp_manufacturer_device_evidence_v6.py` |
| `software/python/tests/test_nxp_mcxa_route_evidence.py` | `catalog/tests/test_nxp_mcxa_route_evidence.py` |
| `software/python/tests/test_nxp_mpc5602b_l1_admission.py` | `catalog/tests/test_nxp_mpc5602b_l1_admission.py` |
| `software/python/tests/test_nxp_mpc5602d_l1_admission.py` | `catalog/tests/test_nxp_mpc5602d_l1_admission.py` |
| `software/python/tests/test_nxp_mpc5603b_l1_admission.py` | `catalog/tests/test_nxp_mpc5603b_l1_admission.py` |
| `software/python/tests/test_nxp_mpc5604b_l1_admission.py` | `catalog/tests/test_nxp_mpc5604b_l1_admission.py` |
| `software/python/tests/test_nxp_mpc5604c_l1_admission.py` | `catalog/tests/test_nxp_mpc5604c_l1_admission.py` |
| `software/python/tests/test_nxp_mpc5605bk_l1_admission.py` | `catalog/tests/test_nxp_mpc5605bk_l1_admission.py` |
| `software/python/tests/test_nxp_mpc5606bk_l1_admission.py` | `catalog/tests/test_nxp_mpc5606bk_l1_admission.py` |
| `software/python/tests/test_nxp_mpc5607b_l1_admission.py` | `catalog/tests/test_nxp_mpc5607b_l1_admission.py` |
| `software/python/tests/test_nxp_mpc5746c_l1_admission.py` | `catalog/tests/test_nxp_mpc5746c_l1_admission.py` |
| `software/python/tests/test_nxp_mpc5748g_l1_admission.py` | `catalog/tests/test_nxp_mpc5748g_l1_admission.py` |
| Installed-wheel NXP evidence-root and Selector | `catalog/tests/test_runtime_openocd_evidence_root_v1.py` |
| `software/python/tests/test_nxp_s12g_l1_admission.py` | `catalog/tests/test_nxp_s12g_l1_admission.py` |
| `software/python/tests/test_nxp_s12p_l1_admission.py` | `catalog/tests/test_nxp_s12p_l1_admission.py` |
| `software/python/tests/test_nxp_s12xe_l1_admission.py` | `catalog/tests/test_nxp_s12xe_l1_admission.py` |
| `software/python/tests/test_nxp_s12xs_l1_admission.py` | `catalog/tests/test_nxp_s12xs_l1_admission.py` |
| `software/python/tests/test_nxp_s32k144_l1_admission.py` | `catalog/tests/test_nxp_s32k144_l1_admission.py` |
| `software/python/tests/test_nxp_s32k146_l1_admission.py` | `catalog/tests/test_nxp_s32k146_l1_admission.py` |
| `software/python/tests/test_nxp_s32k148_l1_admission.py` | `catalog/tests/test_nxp_s32k148_l1_admission.py` |
| `software/python/tests/test_openocd_software_qualification_v1.py` | `catalog/tests/test_openocd_software_qualification_v1.py` |
| `software/python/tests/test_openocd_versioned_provider_registry_v1.py` | `catalog/tests/test_openocd_versioned_provider_registry_v1.py` |
| `software/python/tests/test_physical_compatibility_l3.py` | `catalog/tests/test_physical_compatibility_l3.py` |
| `software/python/tests/test_programming_qualification.py` | `catalog/tests/test_programming_qualification.py` |
| `software/python/tests/test_route_evidence_admission.py` | `catalog/tests/test_route_evidence_admission.py` |
| `software/python/tests/test_runtime_openocd_evidence_root_v1.py` | `catalog/tests/test_runtime_openocd_evidence_root_v1.py` |
| `software/python/tests/test_stm32f103_low_density_v10_candidate.py` | `catalog/tests/test_stm32f103_low_density_v10_candidate.py` |
| `software/python/tests/fixtures/c5_stldr_array_lookup_v1.tcl` | `catalog/tests/fixtures/c5_stldr_array_lookup_v1.tcl` |
| `software/python/tests/catalog_admission_expectations.py` | `catalog/tests/catalog_admission_expectations.py` |
| `software/python/tests/test_catalog_sqlite_repository.py` | `catalog/tests/test_catalog_sqlite_repository.py` |
| `software/python/tests/test_catalog_product_projection.py` | `catalog/tests/test_catalog_product_projection.py` |
