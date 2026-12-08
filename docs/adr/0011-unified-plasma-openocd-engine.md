# ADR-0011 — Unified PLASMA OpenOCD Engine; Generic Engine Deployment Retirement

- **Status:** Accepted (Owner, 2026-11-30); rulings Q1–Q6 accepted (baseline `5088db4c`); U1 build merged (#1588); U2 Kit/selection/Generic deploy retirement merged and deployed (#1590); **Final Consolidation (U3+U4+U6, owner Gate 1 2026-11-30) implemented** — see Decision 8
- **Owner scope:** Gate 1 design only. No production code, Engine rebuild or publication, Engine selection change, deployment, FPGA/DUT operation or HIL authorisation.
- **Normative design details:** [Unified OpenOCD Engine — Gate 1 design](../architecture/plasma-unified-openocd-engine-gate1.md)

## Context

PLASMA currently maintains two OpenOCD Engines:

- **Generic engine.** OpenOCD `v0.12.0` (`9ea7f3d6`). It is reproducible and content-addressed (#1584), and the Runtime Kit and `plasmactl install/deploy` require it. On a PPU, the only thing that executes it is a Gateway dummy-adapter diagnostic.
- **Native engine.** OpenOCD `0.12.0+dev` (`5088db4c`) plus the `plasma_swd` adapter. Every real Site Job runs on it, and it holds all physical HIL evidence. However:
  - its build is not reproducible;
  - it is not shipped in the Kit, so it has to be installed by hand from a short-lived CI candidate;
  - it lacks the `plasma_stm32f103xl.cfg` extension.

## Decision

1. **One Production Engine.** PLASMA OpenOCD = OpenOCD upstream + PLASMA Native Adapter Driver + `plasma_*` extension CFG, and it is a functional superset of the Generic engine.
2. **One build contract.** There is one upstream baseline, one source tree, one build pipeline and one artifact contract for ARMv7 PPU production. The build script retains the ability to produce x86_64 artifacts for explicit offline investigation, but routine CI uses a separately pinned upstream x86 OpenOCD test tool for dummy/Tcl RPC only; the historical x86 Unified Engine pin remains historical evidence, not a current production qualification claim. See the CI lifecycle amendment below.
3. **Lifecycle.** The #1584 lifecycle applies to the Unified engine: reproducible, content-addressed, fully pinned, immutable, relocatable and air-gapped install, with a structured pre-install refusal.
4. **Rebuild triggers.** A rebuild is triggered only by real Engine build inputs. A change to the Admission script repackages the engine (giving a new `engine_id`) but never recompiles it.
5. **Selection.** Root-owned Engine selection stays the only selection authority. There is no automatic fallback and no guessing from directory names.
6. **Generic engine retirement.** The Generic engine stops being a PPU deployment dependency. Historical immutable artifacts may remain, but only for explicit rollback or evidence use.
7. **Software qualification.** Software qualification moves to the Unified engine (dummy adapter + `noinit`). Existing L2 and L3 evidence keeps its original scope and is never promoted automatically.

## Consequences and migration gaps

- Owner rulings 2026-11-30:
  - baseline `5088db4c`, labelled `0.12.0+dev`;
  - deploy-time selection of the Kit-pinned engine;
  - `release/openocd.json` frozen as the historical Qualification source authority;
  - Admission in the artifact, with repackaging only and no recompile;
  - the diagnostic endpoint moves to the selected engine;
  - deployment and HIL are covered by U2 Gate 1.
- Until PR-U1 and PR-U2 merge and deploy, the current state is unchanged:
  - the Kit still carries the Generic engine;
  - Site Jobs still use the hand-installed Native engine;
  - a fresh PPU install cannot program a Site without a manual engine install.
- The Unified binary will not be byte-identical to the HIL-qualified Native binary. Physical HIL must therefore be repeated before anyone claims Unified-engine programming qualification.

## Decision 8 — Final Consolidation (owner Gate 1, 2026-11-30)

PLASMA is in development, so no backward compatibility with the Generic engine or the Legacy Native engine is kept (Replace-by-Default, Anti-Resurrection).

- **One engine, everywhere.** The Unified engine (`plasma-openocd`, `0.12.0+dev`, upstream `5088db4c`, Manifest v3) is the only build, installer schema, Site-selectable engine, software-qualification target and Catalog provider.
- **Removed:** the Generic v0.12.0 build, pins and reproducibility workflow; the Legacy Native candidate workflow and scripts; Manifest v1/v2 install and verify paths, the Generic receipt and `--require-unified`; v1 engine selection in `ppu_site_engine.py`.
- **Historical evidence is kept byte-identical.** This covers `release/openocd.json`, the `openocd-0.12.0-*` L2 packets, source lock v1, XL lock v1, and L3/Family Ready v1. These now serve only as frozen 0.12.0 evidence and as research identity, and no product code reads `release/openocd.json`. Current status is re-bound by new documents:
  - source lock v2 reviews the deltas in `stm32f1x.cfg`, `stm32f1x.c` and `tcl.c`;
  - a KL25 CFG lock covers KL25;
  - L3 configurations v2 and Family Ready v2 rest on the U2 physical HIL, through receipt v3 plus the engine selection.
- **Qualification boundary.** No exact ICPN is newly admitted and no level is promoted:
  - KL25 stays L1 CANDIDATE. Its Host-only parse uses the real SWD-capable `remote_bitbang` adapter under `noinit`, and the JTAG-only dummy adapter is kept as a negative control. The official CFG is unchanged.
  - Rollback to a pre-Unified Runtime restores that Runtime's own control plane and the previous selection-record bytes.
- **Deferred:** U5 (independent engine release); #1585 is separate.

## CI lifecycle amendment (PR #1626)

- Routine ARMv7 Engine CI uses one replica: exact pinned artifact cache, then sealed compile cache for the current build-input identity, then one cold build if both miss. Every artifact must match the pin. Fresh air-gapped ARMv7 qualification runs on Engine qualification input changes or a non-artifact-cache path; routine unchanged Kit packaging may reuse the exact verified pin. Main-only cache publication remains pin-verified; no cache reuse is represented as fresh independent reproducibility.
- No automatic PR or main event schedules a second replica, including upstream, toolchain and build-recipe changes. Only explicit `workflow_dispatch` with `reproducibility=true` forces two independent cold builds (both caches bypassed) and identical pinned outputs. Changed inputs still invalidate cache identity and require the corresponding actual qualification.
- `z2-ps-release.yml` is the sole automatic caller of the reusable Engine workflow; the Kit downloads its same-run pin-verified artifact instead of running another source build. Direct Engine dispatch remains available. Main-only cache publication remains unchanged; a distinct PR and main run may still both cold-build when no trusted shared cache exists.
- Catalog-only changes validate source-reviewed capabilities and ARMv7-pinned qualification evidence; ordinary family source locks do not trigger a product Engine build. The XL source lock consumed by the Engine qualifier remains an Engine qualification input.
- The separately SHA256-pinned x86 RPC tool does not qualify current PLASMA native drivers. Current driver integration and ownership-denial checks belong to ARMv7 Engine qualification; the prior x86 qualification artifact is historical only. No change to runtime deployment, IC support levels, hardware admission or the two owner approval gates.
- A routine artifact-cache miss may recover the exact previously qualified ARMv7 bytes from the accepted evidence run using read-only Actions access, verifying the run/head, report digest, and current artifact pin before use. An unavailable artifact falls back to the existing sealed compile/cold-build policy; a mismatched downloaded artifact is rejected. Manual independent reproducibility bypasses both cached and downloaded artifacts. AI research remains a consumer, never a compiler.

## ICPN / route qualification separation

- Catalog research validates exact manufacturer evidence, provider rules and the shared ARMv7 capability/route receipt table. It does not launch QEMU or an Engine build. The existing Engine workflow remains the sole binary producer. The independent route workflow consumes the exact pinned artifact, not a new compile.
- Existing NoInit receipts retain only their original host-only scope. The baseline uses the successful merged #1661 run 47629271608 and exact unchanged route inputs. A route's test and direct dependencies are recorded once per route, not per ICPN. An unchanged route is reused; missing/changed input runs only the affected route. Until a new receipt is reviewed and committed, consumer validation fails closed. No automatic L2/L3 admission, HIL or runtime authority.

### Integrating existing unmerged family work

- #1657 (C0): preserve its host inventory checks; register `validate_stm32c0_openocd_noinit.py` as an independent route and adopt the actual receipt from run 47521386106 (head `3f4d9ae57acd3ec413c594991c8c92314fe0dd0c`, artifact 15933027093), only after matching the pinned artifact, direct inputs and original result. Do not restore the removed ARMv7 job in the consumer.
- #1662 (H7): preserve its host staging checks; register its NoInit entrypoint and adopt the actual report from run 47648501715 (head `ceb97e6f5f35ca0a9766ada62bc81cdd20423532`, artifact 15987018325), subject to the same input and scope verification. Keep host-only inventory inputs outside the NoInit dependency closure where they are not consumed by the route. Neither branch is changed by this CI PR. A conflict in the former embedded job is resolved by retaining the new independent producer and migrating the family registration, not resurrecting the job. A new or changed test must be registered; unregistered NoInit entrypoints fail closed.
