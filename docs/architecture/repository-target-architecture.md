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
| RAO-5A.2 | Manager, Storage, Python Distribution and Product Mock isolation | #1660 open; existing bounded Gate 1 only; part of M1 |
| CBO-1A–1D | Component build trigger isolation, canonical PPU release producer, artifact cache/provenance, merged-PR CI evidence reuse | #1629, #1632, #1634, #1641 merged |
| CBO-1E | Change Impact-Based CI Routing | #1653 Shadow Mode candidate passed 9/9 CI; not merged; outside M1 |
| Catalog CI decoupling | Family qualification and aggregate admission CI decoupling | #1672 merged |
| Later RAO | Remaining PS/PL/shared/CLI/native/build/tools and test organization | M2 below; detailed WBS not approved |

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
