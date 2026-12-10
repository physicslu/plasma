# Repository Target Architecture — RAO baseline

Status: **RAO/CBO CLOSED 2026-12-09 (M1 and M2 closed); routine maintenance.** The original target below remains the Owner-confirmed planning reference (2026-12-07); the final architecture is the Owner-approved M2 record ([closure record](#raocbo-closure-record-2026-12-09)).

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

The tree above is the **Original Target** and stays as the planning record. The **Final Owner-approved Architecture** is this tree as amended by M2-DR-01–M2-DR-08; its approved retained paths and the actual repository tree are recorded under [M2 implementation status](#m2-implementation-status-gate-2-approved-and-merged-2026-12-09).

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

## Platform separation (M2-DR-01, Owner-approved 2026-12-08)

The Owner approved `pl/7010/` for XC7Z010 (z7-lite, xc7z010clg400-1, 33.333333 MHz) and `pl/7020/` for XC7Z020 (PYNQ-Z2, xc7z020clg400-1, 50 MHz). These directories hold only platform-specific board, device, clock and pin configuration. Shared RTL/IP (`pl/rtl/`), the parameterized Vivado projects (`pl/projects/`), the build framework (`tools/build/pl/`), simulation and verification stay shared. Implemented by #1701 (M2-02):

- `pl/7020/constraints/` holds the five checked-in PYNQ-Z2 XDC files (pure renames from the retired `pl/constraints/pynq-z2/`) and `board_profile.tcl`.
- `pl/7010/constraints/` holds `board_profile.tcl` only. No XC7Z010 XDC was ever checked in, and none is fabricated.
- `plasma_board::profile` maps the existing target (`pynq-z2`, `z7-lite`) to its platform directory.
- Generated XDC for both targets × 1/2/4 Sites is byte-identical to the baseline. Part, clock, pins and electrical constraints are unchanged.
- The ownership validator keeps platform directories constraints-only and rejects `pl/constraints/`.

No hardware qualification is implied.

## Known RAO / CBO status (snapshot, not complete master WBS)

| Phase | Scope | Status at 2026-12-08 |
| --- | --- | --- |
| RAO-3A-3 | Remaining engineering tool disposition | #1639 merged and owner-closed; retained tools/entrypoints are intentional |
| RAO-4A | Legacy engineering entrypoint retirement and remaining tool reconciliation | #1640 merged and closed |
| RAO-4B | Final repository ownership and engineering architecture acceptance | #1643 merged and closed |
| RAO-5A.1 | Controller Web/BFF, packaging and Demo isolation | #1656 merged |
| RAO-5A.2 | Manager, Storage, Python Distribution and Product Mock isolation | #1660 merged (M1 closed) |
| CBO-1A–1D | Component build trigger isolation, canonical PPU release producer, artifact cache/provenance, merged-PR CI evidence reuse | #1629, #1632, #1634, #1641 merged |
| CBO-1E | Change Impact-Based CI Routing | #1653 merged 2026-12-09 (M2-08); Shadow Mode retained; CBO closed |
| Catalog CI decoupling | Family qualification and aggregate admission CI decoupling | #1672 merged |
| M2 | Remaining PS/PL/shared/CLI/native/build/tools and test organization | #1653, #1697, #1699, #1701, #1700 merged 2026-12-09; M2 closed; RAO closed |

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

M2 Gate 1 was approved on 2026-12-08. M2 Gate 2 and M2-DR-01–M2-DR-08 were Owner-approved on 2026-12-09. CBO-1E #1653 is integrated into M2 as M2-08, and the #1647 backlog entry is closed as superseded by it. RAO/CBO closes when all five M2 PRs are merged into `main`; the project then moves to routine maintenance. No M3 is planned.

## Resume and governance

Before further RAO work, compare Original Target → current main → active approved PR → remaining gap. Record actual path, ownership, planned destination, migration status, dependencies, and acceptance evidence. Reuse existing Gate approvals and immutable evidence; obtain revised Gate 1 only for material scope changes. Do not expand #1660 to implement future destinations. Preserve APIs, installed namespaces, artifact and safety contracts, catalog independence, and the existing CBO policy. This planning record does not authorize merge, deployment or hardware operation.

## M2 implementation status (Gate 2 approved and merged 2026-12-09)

Baseline: `main` 0b1101fd2 (M1 closed). Stacked PRs, merge order **#1653 → #1697 → #1699 → #1701 → #1700** (each PR is based on the previous branch; #1701 sits after #1699 because it edits the `ps/`-aware CI domain contract and before #1700 because the D09 projection and audit cover it). Each PR is a direct move (git rename, no compatibility wrapper); installed namespaces, artifact identities and safety contracts are unchanged. The stack was synchronized with `main` bc2ad7cc7 (#1676) before acceptance; accepted combined candidate tree `f8cfa704f0c6fa18762838bbadf12012324521a3` (exact-HEAD CI: 75/75 workflow runs success; 180 check runs: 147 pass, 33 skip, 0 fail). Nothing is deployed or run on hardware.

| Owner record (2026-12-09) | Status |
| --- | --- |
| M2 Gate 1 | APPROVED (2026-12-08) |
| M2 technical acceptance | PASS |
| M2 Gate 2 | APPROVED |
| M2-DR-01–M2-DR-08 | OWNER APPROVED |
| Vivado full build | NOT_RUN — Owner accepted (Vivado unavailable; generated XDC byte-identical, RTL simulation PASS) |
| FPGA HIL | NOT_RUN — Owner accepted |
| CBO-1E actual CI savings | NOT_VERIFIED — Owner accepted |
| CBO-1E Shadow Mode | RETAINED; no active suppression |
| RAO/CBO closure condition | All five M2 PRs merged into `main` |

| ID | Status | Delivered by | Result / remaining gap |
| --- | --- | --- | --- |
| M2-01 PS Architecture Isolation | PASS | #1699 | 30 PS-only control-plane sources in `ps/{bootstrap,runtime,root,providers,utilities/install}`; installed flat layout unchanged; one resolver `control_plane_source()`; 10 sources retained in `scripts/` (M2-DR-04, M2-DR-05). |
| M2-02 PL 7010/7020 Platform Isolation | PASS | #1701 | M2-DR-01 (Owner-approved). `pl/7010/constraints/` and `pl/7020/constraints/` hold the platform board profiles and the PYNQ-Z2 XDC files; shared RTL and parameterized projects unchanged. Generated XDC is byte-identical. Vivado build NOT_RUN locally (Vivado unavailable); no HIL. |
| M2-03 Shared / Native / CLI | PASS (by M2-DR-02/04; no move) | this record | CLI: `utilities/plasmactl/` stays canonical (no `cli/`). Shared: `software/python/` stays the shared distribution. Native: `software/native/` is Engine identity input (M2-DR-04); a move needs an Engine rebuild, re-pin and Catalog re-lock outside M2. |
| M2-04 Build Tools Consolidation | PASS | #1697 | `tools/build/{native,pl}`; CPython/OpenOCD recipes retained (M2-DR-04); Vivado host build retained for Path 2 (M2-DR-03). |
| M2-05 Catalog / Test Infrastructure | PASS | #1697, this record | 15 Catalog tools in `catalog/tools/`; test infrastructure stays component-local (M2-DR-06). |
| M2-06 Remaining Legacy Cleanup | PASS | #1697 | 9 compatibility wrappers and 4 dormant ICPN tools/tests whose only workflows CBO-1E archived are retired with resurrection guards; PERF-03R disposition M2-DR-07. |
| M2-07 CI Domain Isolation | PASS (shadow) | #1697, M2-07/09 PR | CBO-1E classifier follows the M1+M2 layout; D01–D12 projection per path (evidence only); stale CI routes fixed; three host-only jobs restored after the M1 Mock move. |
| M2-08 CBO Finalization | PASS (shadow) | #1653 | Archive list re-verified (218 archived, 0 executable references, 105 live); Shadow Mode only; no active suppression. Savings **NOT_VERIFIED** (5/5 historical replays full validation, measured saved 0 s). |
| M2-09 Final Architecture Audit | PASS | #1700 | Gap matrix, final tree, D01–D12 mapping, retained paths and Decision Register below. |

### Gap matrix — Original Target vs. Final Owner-approved Architecture

| Target | State | Disposition |
| --- | --- | --- |
| `controller/{web,bff,manager,storage,integration,packaging,utilities/install}` | Present (M1) | Complete |
| `ps/{bootstrap,runtime,root,providers,utilities/install}` | Present (#1699) | Complete with retained sources (M2-DR-04/05) |
| `pl/` shared + 7010/7020 platform directories | `pl/rtl`, `pl/projects`, `pl/sim`, `pl/verification`, `pl/tests` shared; `pl/7010/constraints`, `pl/7020/constraints` present (#1701) | Complete (M2-DR-01); Z2-only Vivado projects stay in `pl/projects/` (M2-DR-08) |
| `shared/`, `cli/`, `native/` | Not created | By decision: `software/python`, `utilities/plasmactl`, `software/native` remain canonical (M2-03, M2-DR-02/04); no empty folders |
| `firmware/` | Present (pre-M2, Blue Pill CDC) | Complete; unchanged by M2 |
| `catalog/tools/` | Present (#1697) | Complete |
| `demo/{tools,tests}` | Present (M1) | Complete |
| `tools/{build,engineering,diagnostics,deployment,packaging,qualification,ci}` | Present except `tools/build/{cpython,openocd,controller}`, `tools/deployment`, `tools/packaging` directories | Recipes identity-bound (M2-DR-04); deployment/packaging entrypoints bound to Path 2 / #1694 (M2-DR-03) |
| `tests/` | Not created | Component-local tests (M2-DR-06) |
| `scripts/` | Retained entrypoints and identity-bound sources only | Every retained file has an ownership row and recorded reason |

### Decision Register

All entries are **OWNER APPROVED** (M2-DR-01 on 2026-12-08, M2-DR-01–M2-DR-08 at M2 Gate 2 on 2026-12-09). Original-target paths that differ from these decisions are closed gaps, not outstanding RAO work.

| ID | Decision | Evidence / consequence |
| --- | --- | --- |
| M2-DR-01 | **OWNER APPROVED; IMPLEMENTED (#1701); VERIFIED (byte-identical XDC, PL tests, ownership guard).** `pl/7010/` (XC7Z010) and `pl/7020/` (XC7Z020) hold platform configuration only. Original analysis: | `pl/projects/multi-protocol-native/board_profiles.tcl` selects `z7-lite` (xc7z010clg400-1, 33.333333 MHz) and `pynq-z2` (xc7z020clg400-1, 50 MHz); RTL is shared in `pl/rtl/`; only `pl/constraints/pynq-z2/` exists. Options for the Owner: (A) per-platform directories holding constraints and board definitions under a name the Owner chooses, shared RTL unchanged; (B) keep the single parameterized project and record that as the platform isolation. Recommended: (A) with names taken from the Owner's original plan, because the original plan named platform-specific directories. |
| M2-DR-02 | `utilities/plasmactl/` remains the one CLI; `software/python/` remains the shared distribution. | This document: `cli/` does not supersede the canonical CLI and `software/` is not a retirement decision; creating `cli/` or `shared/` would duplicate them. |
| M2-DR-03 | Path 2 dispatcher-admitted or imported scripts stay in `scripts/`. | `plasma_development_dispatch.py` admits only `(scripts|pl|software)/` operator scripts, imports `plasma_vivado_host_build` and names `plasma_program.py`; #1694 owns that file. |
| M2-DR-04 | Identity-bound inputs stay at their paths. | Engine `build_inputs_sha256` hashes the inject-script path, `software/native` and the recipe content; the CPython build identity is its recipe content, pinned with the formal artifact (Build Once, Deploy Many; the installer helper is not a build input); Engine inputs pin `scripts/z2/plasma_swd_site_admission.py`, and Catalog qualification source locks pin the Engine inputs file. IIC/SPI admissions import it as a sibling. |
| M2-DR-05 | PS modules imported by name by Host tools stay in `scripts/`. | `ppu_unified_deployment`, `ppu_site_engine`, `ppu_asset_set`, `ppu_provider_contract`, `ppu_provider_options`, `ppu_owner_authorization`, `ppu_bootstrap_request_auth` (callers: `plasma_program`, `plasma_site2_admission_diagnose`, `ppu_deploy_api`, OPF bundle builders). Registered in `RETAINED_CONTROL_PLANE_SOURCES` and `migration.m2.retained_control_plane_sources`. |
| M2-DR-06 | No top-level `tests/`. | Tests stay with their component (`controller/*/tests`, `software/python/tests`, `pl/tests`, `scripts/tests`); D12 covers all of them in the shadow projection. |
| M2-DR-07 | PERF-03R benchmark is immutable evidence. | `docs/evidence/perf03r-dispatch/benchmark.py` (#1658, merged) measures a `--root` checkout of its pinned versions and predates the M1 layout; PERF-04-01 (#1671, merged) is the current delta. Re-measurement on current `main`: NOT_VERIFIED. |
| M2-DR-08 | Z2-only Vivado projects stay in `pl/projects/`. | `pl/projects/z2-*` and `btled` are XC7Z020 projects, not board configuration. Their paths are cited by immutable HIL evidence (`docs/evidence/hil-pspl-0*`, `opp-common-hil-2026-11-29`, `pl/hil/releases/*`). M2-DR-01 limits platform directories to platform configuration. Moving them would also break those citations. |

### Actual repository tree (accepted combined candidate)

```text
plasma/
├── controller/{web,bff,manager,storage,integration,packaging,utilities/install}   # M1
├── ps/{bootstrap,runtime,root,providers,utilities/install}                        # M2-01
├── pl/
│   ├── rtl/  projects/  sim/  verification/  tests/  hil/  tools/  targets/        # shared
│   ├── 7010/constraints/board_profile.tcl                                         # XC7Z010 (z7-lite)
│   └── 7020/constraints/{board_profile.tcl,*.xdc}                                 # XC7Z020 (PYNQ-Z2)
├── software/{python,mock,native}      # shared distribution, Product Mock, Engine native input
├── utilities/plasmactl/               # canonical CLI
├── firmware/  data/  release/  specs/  docs/  examples/  handover/
├── catalog/                           # Research / Qualification (not Product; CIDA-B)
│   ├── catalog_engineering_*.py       # Engineering Publisher + engineering display
│   ├── research/  qualification/      # manufacturer research, Qualification registries
│   ├── tools/                         # M2-05
│   └── tests/                         # Research / Qualification / Publisher tests
├── demo/{tools,tests}                 # M1
├── tools/{build/{native,pl},ci,diagnostics,engineering,qualification}            # M2-04
├── scripts/                           # retained entrypoints / identity-bound sources only
└── .github/
```

### D01–D12 physical mapping (shadow projection, `.github/cbo-impact-shadow.py`)

| Domain | Physical paths after M2 | Owner-based additions |
| --- | --- | --- |
| D01 Console | `controller/web/`, `controller/bff/` | — |
| D02 Manager | `controller/manager/` | — |
| D03 ICPN | `data/`, `catalog/tools/`, `controller/storage/` | — |
| D04 PS Runtime | `ps/runtime/`, `ps/providers/` | retained `ppu.ps.runtime`/`ppu.ps.providers` sources in `scripts/` |
| D05 Bootstrap | `ps/bootstrap/`, `ps/utilities/install/` | `ppu.ps.bootstrap`/`ppu.ps.install` |
| D06 FPGA Root | `ps/root/` | `ppu.ps.root` |
| D07 CPython | — | `tools.build.cpython` (recipe retained, M2-DR-04) |
| D08 OpenOCD | — | `tools.build.openocd` (recipe retained, M2-DR-04) |
| D09 PL | `pl/` (incl. `pl/7010/`, `pl/7020/`), `tools/build/pl/` | `tools.build.pl` |
| D10 Engineering Tools | `tools/engineering/`, `tools/diagnostics/`, `tools/qualification/`, `tools/build/native/` | engineering owners |
| D11 Demo Mock | `demo/`, `software/mock/` | — |
| D12 Test Infrastructure | component-local `tests/` directories | `tests` |

Paths outside these (docs, workflows, root files) project to `UNMAPPED`. The projection is evidence only: Shadow Mode, no job is skipped, savings NOT_VERIFIED.

### Approved retained paths (M2-DR-02–M2-DR-08)

| Path | Reason |
| --- | --- |
| `scripts/z2/plasma_{swd,iic,spi}_site_admission.py` | M2-DR-04: Engine inputs pin the SWD admission; Catalog locks pin the Engine inputs; IIC/SPI import it as a sibling |
| `scripts/ppu_{unified_deployment,site_engine,asset_set,provider_contract,provider_options,owner_authorization,bootstrap_request_auth}.py` | M2-DR-05: imported by name by Host tools |
| `scripts/plasma_development_dispatch.py`, `plasma_program.py`, `plasma_vivado_host_build.py` and other Path 2 operator scripts | M2-DR-03: dispatcher admits `(scripts|pl|software)/`; #1694 owns the dispatcher |
| `scripts/ci/inject-plasma-openocd5088-native.py`, `scripts/build-plasma-openocd.sh`, `scripts/openocd-runtime.py`, `scripts/build-z2-python-runtime.sh`, `scripts/z2-python-runtime.py`, `software/native/` | M2-DR-04: hashed into Engine/CPython identities (CPython: recipe only; the helper installs the pinned artifact) |
| Engineering-module-format and immutable Work Order scripts | `retained_in_scripts` in `.github/component-ownership.json` |
| `pl/projects/z2-*`, `pl/projects/btled` | M2-DR-08 |
| `docs/evidence/perf03r-dispatch/` | M2-DR-07: immutable evidence |

### Related PR disposition

| PR | Disposition |
| --- | --- |
| #1653 CBO-1E | MERGED as M2-08 (Shadow Mode retained). |
| #1647 CBO-1E backlog entry | CLOSED — SUPERSEDED by #1653/M2-08, without merge (Owner-approved). The PLANNED TODO entry is not restored. |
| #1694 Unified Deployment Worktree | INDEPENDENT — not modified, not merged; outside M2. Deployment decisions and dispatcher ownership preserved (M2-DR-03). Read-only check after M2: no textual conflict with `main` c37cc1dd4 and no reference to any M2-moved path. |

Follow-up for #1694 (resolved after #1694 merged): AGENTS.md SWPC-01 names the host builds by their actual paths — `scripts/plasma_vivado_host_build.py` (M2-DR-03) and `tools/build/pl/plasma_{swd,multi_protocol}_host_build.py` (M2-04) — all using the Git-ignored `pl/build/` output. Issue #1646 (CBO-1E) is fully delivered by #1653; recommended disposition: close as completed (not closed by this record).

### RAO/CBO closure record (2026-12-09)

| Record | Value |
| --- | --- |
| M1 / M2 / RAO / CBO | CLOSED / CLOSED / CLOSED / CLOSED |
| M2-DR-01–M2-DR-08 | OWNER APPROVED |
| Physical repository reorganization | COMPLETE (Final Owner-approved Architecture; retained paths per M2-DR-02–08 are not open work) |
| #1653 | merge commit `08b9ba8a050b1e081a512de28c83ef118fd74f27` (head `fc44e02f1`) |
| #1697 | merge commit `5876a3e00470aa2a54f7190b58ea6382a9600fff` (head `76111edf0`) |
| #1699 | merge commit `be6d0bae7dd878fa2a138d11cc21d97b4aa600dc` (head `37fcd2e57`) |
| #1701 | merge commit `9fb1da87d87e457e556724fba3f3e1f1cadc77ca` (head `d68776a15`) |
| #1700 | merge commit `c37cc1dd4ba180158e79ff0ceca9561bdf1adbc1` (head `8fed0034e`, Owner-decision documentation added after acceptance of `11c4c016d`) |
| M2 final `main` / tree | `c37cc1dd4ba180158e79ff0ceca9561bdf1adbc1` / `d18744b260bbc91d7cfbf8d2ecf284bb85a1f706` |
| Accepted combined candidate tree | `f8cfa704f0c6fa18762838bbadf12012324521a3`; differs from the final tree only in the #1700 Owner-decision documentation (`docs/README.md`, this file, `docs/development/todo.md`) |
| #1647 / #1694 | CLOSED — SUPERSEDED / INDEPENDENT — NOT MODIFIED |
| Accepted verification limitations | Vivado full build NOT_RUN; FPGA HIL NOT_RUN; CBO-1E actual CI savings NOT_VERIFIED; Shadow Mode retained, no active CI suppression; baseline-identical local environment test failures |

This closure record lands through a documentation-only PR after the M2 merges, so `main` advances past `c37cc1dd4` by that PR alone. RAO/CBO moves to routine maintenance; no M3 is created.

## CIDA-B Research–Product decoupling

Research Software (`catalog/research/`, `catalog/qualification/`, the
Engineering Publisher `catalog/catalog_engineering_repository.py`) is a
separate physical source root imported as the `catalog` namespace from the
repository root. It is never mapped into a Product distribution, never shipped
in the Controller wheelhouse or the PPU zipapp, and never imported by Product
code. The Product consumes the verified Product Catalog artifact
(`product.sqlite3`, `product-revision.json`). Details, the migration mapping and
the dependency matrix: [research-product-decoupling.md](research-product-decoupling.md).
