# ICPN L1 to L2 qualification reconciliation — 2026-12-01

Scope: Host-only review at `main` `0c24012aebf49198f73b4873f129ef942546789c`, under ADR-0002 and ADR-0011. No Catalog, Provider, Profile, Source Lock, or L3 state was changed. No live Catalog publication, deployment, hardware operation, or HIL was run.

## Canonical before and after

Counts below were recomputed from the Production manifest and `ProgrammingQualificationRegistry` using `plasma_web.catalog_promotion_framework`; each row is a unique Exact ICPN. Before and after are identical because no candidate passed the `SUPPORTED` gate.

| Manufacturer | L0 | L1 | L2 | L3 |
| --- | ---: | ---: | ---: | ---: |
| Microchip | 0 | 1,015 | 0 | 0 |
| NXP | 101 | 140 | 0 | 0 |
| STMicroelectronics | 103 | 4,252 | 197 | 77 |
| **Total** | **204** | **5,407** | **197** | **77** |

New L2 Exact ICPNs: **0**. Programming Profiles reused for new promotions: **0**. New Programming Profiles: **0**. All existing L2/L3, PPU Ready, Family Ready, and Socket Ready records remain as they were.

## Candidate decisions

The STM32F102 canonical cohort has 13 L2 and no remaining L1. STM32F101 has 54 L2 and one L1; STM32F100 has 60 L2 and one L1. The two remaining Exact ICPNs have existing `stm32f1x.cfg`, `stm32f1x` driver, and F1 programming Profiles, but those shared resources do not establish exact-device applicability:

| Exact ICPN | L1 blocker | Evidence needed |
| --- | --- | --- |
| `STM32F101RBH6` | The official medium-density datasheet does not give a TFBGA64 SWD ball map for this exact package. The F100/F103 ball map is not transferable. | ST F101 RBH6 TFBGA64 package drawing and SWDIO/SWCLK, reset, boot, and power ball mapping. |
| `STM32F100VET6` | The reviewed ES0136 Rev 7 applies to internal-code-B sales types. Non-B silicon revision, device-ID applicability, Flash/protection behavior, and errata scope remain unproven. | ST non-B revision/errata and Flash/protection applicability evidence. |

The [STM32F1 final gap audit](stm32f1-final-gap-audit-20261129.md) already records these and the other F1 exclusions. The ten previously outstanding F103 VFQFPN36 Exact ICPNs have since reached L2 in the canonical registry; they were not re-promoted here. The two F103 customer-dedicated `R` rows and two F105 `V/W` internal-option rows still lack exact programming/protection evidence.

NXP has 111 L1 backend candidates, 28 mapped routes without provider qualification, and one reviewed KL25 candidate with incomplete qualification. The KL25 [Unified CFG source lock](../../release/openocd-qualification/nxp-kl25-unified-target-config-source-lock-v1.json) explicitly leaves `kinetis` probe, geometry, FCF sector safety, and erase/program/read/verify unqualified. Microchip's 1,015 L1 rows are backend candidates without a versioned `SUPPORTED` Provider packet. Neither group can inherit an STM32F1 Profile.

Outside the reviewed STM32F1 cohorts, no L1 group has an existing reviewed Programming Profile in `data/ic-support/profiles/programming/`; further ST families require new exact geometry, package route, manufacturer evidence, and Profile review. The next practical software-only cohort is a bounded STM32F0 or STM32G0 group after those inputs are assembled. The F101/F100 evidence requests and the KL25 FCF/geometry investigation can proceed independently.

## Source and verification

Current Provider: `plasma-openocd` `0.12.0+dev`, upstream `5088db4c9154ca833c6d558381074b33672e127a`. The pinned x86 engine ID is `0.12.0+dev-5088db4c9154-82b1547e404c5d51`; artifact SHA-256 is `e58c4942eb2b89c267a815f9d70792f7684225a1e020dbbb3a3413e582b9faff`. These values come from [engine artifact pins](../../release/plasma-openocd-engine-artifacts.json) and the byte-identical artifact from successful CI run `46443059762`; `openocd-runtime.py verify` passed against the downloaded artifact and sidecar.

- **PASS:** 72 focused qualification, catalog projection, NXP candidate, and isolated SQLite tests (267 subtests). The SQLite suite includes import parity, stage, publish, rollback, tamper, and negative admission cases.
- **PASS:** 36 Provider binding, route admission, and Unified Engine contract tests (8 subtests).
- **PASS:** Pinned x86 Unified Engine `noinit` parsed `stm32f1x.cfg` with a 128-KiB declared bank and `stm32f1x` driver; `noinit` parsed `kl25.cfg` with `kinetis` driver. The KL25 bank size remained 0 without probe, so this is parse evidence only.
- **NOT_RUN:** physical probe, erase, program, read, verify, HIL, deployment, and Live Catalog publication. No source or qualification changed, so no new PR CI run is claimed here.

No `SUPPORTED` row was added, so Catalog Level before/after reconciliation is exact and L3 promotion count remains zero. The remaining L1 rows stay unselectable for Jobs. Gate 2 is not requested for any qualification promotion.
