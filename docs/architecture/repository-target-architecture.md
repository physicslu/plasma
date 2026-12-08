# Repository Target Architecture — RAO baseline

Status: **Owner-confirmed planning reference (2026-12-07); not blanket implementation approval.**

This preserves the original target directory and 12 CI domains supplied by the owner in deploy-13, recovered from prior deploy/RAO discussions. It is a planning single source of truth, not a claim that every directory exists, every migration is approved, or every domain is qualified. Current executable code/configuration, package manifests and tests retain their authority under AGENTS.md. Individual migrations require their existing bounded Gate 1 and Gate 2. No new Gate.

## Original target and existing directory overlay

```text
plasma/
├── controller/                 # Controller Side
│   ├── web/                    # Web Console
│   ├── bff/                    # Backend for Frontend
│   ├── manager/                # Manager Service
│   │   ├── src/
│   │   ├── config/
│   │   └── tests/
│   ├── storage/                # Catalog / Profile Storage
│   ├── integration/            # integration tests
│   ├── packaging/              # Controller packaging
│   └── utilities/install/      # installation tools
├── ps/                         # original PPU PS destination
│   ├── bootstrap/              # startup / installation control
│   ├── runtime/                # Gateway / Server / Site
│   ├── root/                   # Root Guard
│   ├── providers/              # Programming Provider
│   └── utilities/install/      # PPU installation tools
├── pl/                         # FPGA / RTL / IP
├── shared/                     # shared code
├── cli/                        # Unified CLI
├── software/                   # existing shared Distribution
│   ├── python/                 # Python packages / Build Manifest
│   └── mock/                   # Product Mock Runtime
├── native/                     # Native C Library
├── firmware/                   # Firmware
├── data/                       # ICPN / IC Support
├── catalog/                    # original Catalog tools destination
│   └── tools/
├── demo/                       # Demo-specific functionality
│   ├── tools/
│   └── tests/
├── tools/                      # non-product engineering tools
│   ├── build/
│   │   ├── pl/                 # Vivado
│   │   ├── cpython/            # Python Build
│   │   ├── openocd/            # OpenOCD Build
│   │   ├── controller/         # Controller Build
│   │   └── native/             # Native Build
│   ├── engineering/
│   ├── diagnostics/
│   ├── deployment/
│   ├── packaging/
│   ├── qualification/
│   └── ci/
├── tests/                      # shared test infrastructure
├── utilities/                  # existing operator tools
├── scripts/                    # pending organization / retained entrypoints
├── release/                    # release definitions
├── docs/                       # technical documentation
├── specs/                      # specifications / contracts
└── .github/                    # CI / repository governance
```

The owner supplied an overlay of intended destinations and existing directories, not a final filesystem audit. Preserve the distinction between existing/merged, in progress/unmerged, original planned destinations, and other existing directories. Do not create empty folders or move code solely to match this tree. In particular, software/ is the existing shared distribution, not a confirmed retirement decision; cli/ is a planning destination and does not supersede the canonical utilities/plasmactl/ implementation. No new CLI or duplicate distribution.

## Original 12 CI domains

| ID | Domain | Original target paths |
| --- | --- | --- |
| D01 | Console | controller/web/, controller/bff/ |
| D02 | Manager | controller/manager/ |
| D03 | ICPN | data/, catalog/tools/, controller/storage/ |
| D04 | PS Runtime | ps/runtime/, ps/providers/ |
| D05 | Bootstrap | ps/bootstrap/ |
| D06 | FPGA Root | ps/root/ |
| D07 | CPython | tools/build/cpython/ |
| D08 | OpenOCD | tools/build/openocd/ |
| D09 | PL | pl/, tools/build/pl/ |
| D10 | Engineering Tools | tools/engineering/ and related tools |
| D11 | Demo Mock | demo/, software/mock/ |
| D12 | Test Infrastructure | tests/, component-local test directories |

These are planning/build domains, distinct from the workstream governance described in WORKSTREAMS.md. Actual executable dependency ownership governs CI routing. No CBO policy or workflow changes follow from this document.

## Platform separation — outstanding detail

The owner explicitly recalls PL separation for XC7Z010 (7010) and XC7Z020 (7020), including shared FPGA resources and platform-specific directories. Preserve this requirement. The original detailed subtree and migration sequence have not yet been recovered; do not invent path spellings or claim that pl/7010/ or pl/7020/ already exists. Current multi-protocol board profiles distinguish z7-lite and pynq-z2; this is not evidence of a physical directory migration or hardware qualification. PS platform layout, shared IP ownership, and software naming decisions require reconciliation with the original plan.

## Known RAO / CBO status (snapshot, not complete master WBS)

| Phase | Scope | Status at 2026-12-08 |
| --- | --- | --- |
| RAO-3A-3 | Remaining engineering tool disposition | #1639 merged and owner-closed; retained tools/entrypoints are intentional |
| RAO-4A | Legacy engineering entrypoint retirement and remaining tool reconciliation | #1640 merged and closed |
| RAO-4B | Final repository ownership and engineering architecture acceptance | #1643 merged and closed |
| RAO-5A.1 | Controller Web/BFF, packaging and Demo isolation | #1656 merged |
| RAO-5A.2 | Manager, Storage, Python Distribution and Product Mock isolation | #1660 merged (M1 closed) |
| CBO-1A–1D | Component build trigger isolation, canonical PPU release producer, artifact cache/provenance, merged-PR CI evidence reuse | #1629, #1632, #1634, #1641 merged |
| CBO-1E | Change Impact-Based CI Routing | #1653 Shadow Mode; reused for M2-08 (re-verified against main 0b1101fd2); not merged |
| Catalog CI decoupling | Family qualification and aggregate admission CI decoupling | #1672 merged |
| M2 | Remaining PS/PL/shared/CLI/native/build/tools and test organization | Gate 1 approved 2026-12-08; status below |

References: [RAO-3A-3](https://github.com/physicslu/plasma/pull/1639), [RAO-4A](https://github.com/physicslu/plasma/pull/1640), [RAO-4B](https://github.com/physicslu/plasma/pull/1643), [RAO-5A.1](https://github.com/physicslu/plasma/pull/1656), [RAO-5A.2](https://github.com/physicslu/plasma/pull/1660), [CBO-1E](https://github.com/physicslu/plasma/pull/1653), [Catalog CI decoupling](https://github.com/physicslu/plasma/pull/1672), [CI/CD Validation Architecture](ci-cd-validation-architecture.md), [FPGA Development Guide](../development/fpga-development-guide.md).

## Owner-confirmed RAO/CBO milestones (2026-12-08)

**M1 — Repository / CI Usable**

- #1660 (RAO-5A.2) and #1668 (this baseline) completed and merged.
- Controller architecture separated (Web/BFF, Manager, Storage, packaging under controller/).
- Integration, regression and benchmark acceptance completed.
- Existing CI stably supports product development.

**M2 — Repository / CI Optimized**

| ID | Work package |
| --- | --- |
| M2-01 | PS Architecture Isolation |
| M2-02 | PL 7010/7020 Platform Isolation |
| M2-03 | Shared / Native / CLI Isolation |
| M2-04 | Build Tools Consolidation |
| M2-05 | Catalog / Test Infrastructure |
| M2-06 | Remaining Legacy Cleanup |
| M2-07 | CI Domain Isolation |
| M2-08 | CBO Finalization |
| M2-09 | Final Architecture Audit |

The detailed M2 WBS still requires Gate 1; this list authorizes no M2 implementation. CBO-1E #1653 integration and the #1647 backlog are deferred to M2. After M2 is completed and accepted, the RAO/CBO project closes and moves to routine maintenance.

## Resume and governance

Before further RAO work, compare Original Target → current main → active approved PR → remaining gap. Record actual path, ownership, planned destination, migration status, dependencies, and acceptance evidence. Reuse existing Gate approvals and immutable evidence; obtain revised Gate 1 only for material scope changes. Do not expand #1660 to implement future destinations. Preserve APIs, installed namespaces, artifact and safety contracts, catalog independence, and the existing CBO policy. This planning record does not authorize merge, deployment or hardware operation.

## M2 implementation status (2026-12-08)

Baseline: `main` 0b1101fd2 (M1 closed). Stacked draft PRs, merge order **#1653 → #1697 → #1699 → M2-07/09 PR**. Each PR is a direct move (git rename, no compatibility wrapper); installed namespaces, artifact identities and safety contracts are unchanged. Nothing is merged, deployed or run on hardware.

| ID | Status | Delivered by | Result / remaining gap |
| --- | --- | --- | --- |
| M2-01 PS Architecture Isolation | DONE (draft) | #1699 | 30 PS-only control-plane sources in `ps/{bootstrap,runtime,root,providers,utilities/install}`; installed flat layout unchanged; one resolver `control_plane_source()`; 10 sources retained in `scripts/` (M2-DR-04, M2-DR-05). |
| M2-02 PL 7010/7020 Platform Isolation | **BLOCKED — Owner naming decision** | — | M2-DR-01. Shared RTL and the parameterized build already exist; no repository evidence of the original platform directory names. |
| M2-03 Shared / Native / CLI | DONE by decision (no move) | this record | CLI: `utilities/plasmactl/` stays canonical (no `cli/`). Shared: `software/python/` stays the shared distribution. Native: `software/native/` is Engine identity input (M2-DR-04); a move needs an Engine rebuild, re-pin and Catalog re-lock outside M2. |
| M2-04 Build Tools Consolidation | DONE (draft) | #1697 | `tools/build/{native,pl}`; CPython/OpenOCD recipes retained (M2-DR-04); Vivado host build retained for Path 2 (M2-DR-03). |
| M2-05 Catalog / Test Infrastructure | DONE (draft) | #1697, this record | 15 Catalog tools in `catalog/tools/`; test infrastructure stays component-local (M2-DR-06). |
| M2-06 Remaining Legacy Cleanup | DONE (draft) | #1697 | 9 compatibility wrappers and 4 dormant ICPN tools/tests whose only workflows CBO-1E archived are retired with resurrection guards; PERF-03R disposition M2-DR-07. |
| M2-07 CI Domain Isolation | DONE (draft, shadow) | #1697, M2-07/09 PR | CBO-1E classifier follows the M1+M2 layout; D01–D12 projection per path (evidence only); stale CI routes fixed; three host-only jobs restored after the M1 Mock move. |
| M2-08 CBO Finalization | DONE (draft, shadow) | #1653 | Archive list re-verified (218 archived, 0 executable references, 105 live); Shadow Mode only; no active suppression. Savings **NOT_VERIFIED** (5/5 historical replays full validation, measured saved 0 s). |
| M2-09 Final Architecture Audit | DONE except M2-02 | this record | Gap matrix and Decision Register below. |

### Gap matrix — original target vs. state after the M2 PRs

| Target | State | Disposition |
| --- | --- | --- |
| `controller/{web,bff,manager,storage,integration,packaging,utilities/install}` | Present (M1) | Complete |
| `ps/{bootstrap,runtime,root,providers,utilities/install}` | Present (#1699) | Complete with retained sources (M2-DR-04/05) |
| `pl/` shared + 7010/7020 platform directories | Shared RTL/parameterized build present; platform directories absent | Blocked: M2-DR-01 |
| `shared/`, `cli/`, `native/`, `firmware/` | Not created | By decision: `software/python`, `utilities/plasmactl`, `software/native` remain canonical (M2-03, M2-DR-04); no empty folders |
| `catalog/tools/` | Present (#1697) | Complete |
| `demo/{tools,tests}` | Present (M1) | Complete |
| `tools/{build,engineering,diagnostics,deployment,packaging,qualification,ci}` | Present except `tools/build/{cpython,openocd,controller}`, `tools/deployment`, `tools/packaging` directories | Recipes identity-bound (M2-DR-04); deployment/packaging entrypoints bound to Path 2 / #1694 (M2-DR-03) |
| `tests/` | Not created | Component-local tests (M2-DR-06) |
| `scripts/` | Retained entrypoints and identity-bound sources only | Every retained file has an ownership row and recorded reason |

### Decision Register

| ID | Decision | Evidence / consequence |
| --- | --- | --- |
| M2-DR-01 | PL 7010/7020 directory names are **not invented**. Owner decision required. | `pl/projects/multi-protocol-native/board_profiles.tcl` selects `z7-lite` (xc7z010clg400-1, 33.333333 MHz) and `pynq-z2` (xc7z020clg400-1, 50 MHz); RTL is shared in `pl/rtl/`; only `pl/constraints/pynq-z2/` exists. Options for the Owner: (A) per-platform directories holding constraints and board definitions under a name the Owner chooses, shared RTL unchanged; (B) keep the single parameterized project and record that as the platform isolation. Recommended: (A) with names taken from the Owner's original plan, because the original plan named platform-specific directories. |
| M2-DR-02 | `utilities/plasmactl/` remains the one CLI; `software/python/` remains the shared distribution. | This document: `cli/` does not supersede the canonical CLI and `software/` is not a retirement decision; creating `cli/` or `shared/` would duplicate them. |
| M2-DR-03 | Path 2 dispatcher-admitted or imported scripts stay in `scripts/`. | `plasma_development_dispatch.py` admits only `(scripts|pl|software)/` operator scripts, imports `plasma_vivado_host_build` and names `plasma_program.py`; #1694 owns that file. |
| M2-DR-04 | Identity-bound inputs stay at their paths. | Engine `build_inputs_sha256` hashes the inject-script path, `software/native` and the recipe content; the CPython cache key hashes its recipe and helper; Engine inputs pin `scripts/z2/plasma_swd_site_admission.py`, and Catalog qualification source locks pin the Engine inputs file. IIC/SPI admissions import it as a sibling. |
| M2-DR-05 | PS modules imported by name by Host tools stay in `scripts/`. | `ppu_unified_deployment`, `ppu_site_engine`, `ppu_asset_set`, `ppu_provider_contract`, `ppu_provider_options`, `ppu_owner_authorization`, `ppu_bootstrap_request_auth` (callers: `plasma_program`, `plasma_site2_admission_diagnose`, `ppu_deploy_api`, OPF bundle builders). Registered in `RETAINED_CONTROL_PLANE_SOURCES` and `migration.m2.retained_control_plane_sources`. |
| M2-DR-06 | No top-level `tests/`. | Tests stay with their component (`controller/*/tests`, `software/python/tests`, `pl/tests`, `scripts/tests`); D12 covers all of them in the shadow projection. |
| M2-DR-07 | PERF-03R benchmark is immutable evidence. | `docs/evidence/perf03r-dispatch/benchmark.py` (#1658, merged) measures a `--root` checkout of its pinned versions and predates the M1 layout; PERF-04-01 (#1671, merged) is the current delta. Re-measurement on current `main`: NOT_VERIFIED. |

Follow-ups outside this record: after #1694 merges, AGENTS.md (SWPC-01) still names `scripts/plasma_*_host_build.py`; two of those builds now live in `tools/build/pl/`. #1647 (CBO-1E backlog entry, PLANNED) is superseded by #1653 and M2-08.
