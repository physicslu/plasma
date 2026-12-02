# STM32F0 remaining L1 → L2 software qualification — 2026-12-02

Scope: F0-B2 through F0-B5, exact ICPNs from the merged PR #1600 inventory at main `6d0838bde31c95ba7379dab1a98d4d17eecf158f`. This is Host-only software qualification. No runtime admission, Engine, Driver, FPGA, UI, live Catalog, deployment, hardware, HIL, or L3 change.

## Reconciliation

The immutable PR #1600 packet retains its 106 exact F0 L2 records. The new [remaining packet](../../release/openocd-qualification/plasma-openocd-5088-stm32f0-remaining-v1.json) reconciles all 157 previously retained L1 exact ICPNs: 156 SUPPORTED records pinned to Catalog identity, Device ID, Flash geometry, Programming Profile, package SWD pins, original Catalog source reference, and official document set; one explicit L1 blocker. The new source lock binds the packet and all profiles to the unchanged Unified Engine source and x86_64 artifact.

| Batch | Series | Before L1 | Before L2 | After L1 | After L2 | Programming Profiles | Geometry Profiles |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| F0-B2 | F042 29, F048 4 | 33 | 0 | 0 | 33 | 2 new | 2 reused |
| F0-B3 | F071 25, F072 31, F078 10 | 66 | 0 | 0 | 66 | 3 new | 1 reused, 1 new |
| F0-B4 | F091 32, F098 10 | 42 | 0 | 0 | 42 | 2 new | 2 reused |
| F0-B5 | F038 9, F058 7 | 16 | 0 | 1 | 15 | 2 new | 2 reused |
| Total exact | 9 series | 157 | 0 | 1 | 156 | 9 new | 5 reused, 1 new |

The geometry column counts distinct profiles within each Batch, so those cells do not sum to the distinct total. Of the 156 promoted records, 135 reuse one of five PR #1600 Geometry Profiles and 21 use the new 64 KiB/2 KiB Geometry Profile. All 156 use one of nine new series-specific Programming Profiles; none reuse a prior programming profile because those scopes or electrical conditions differ. The F0 cohort changes from L1 157 / L2 106 / L3 0 to L1 1 / L2 262 / L3 0. The full Catalog changes from L0 204 / L1 5301 / L2 303 / L3 77 to L0 204 / L1 5145 / L2 459 / L3 77. Existing L2 and L3 projections remain intact.

## Official source review and electrical boundaries

[RM0091 Rev 10](https://www.st.com/resource/en/reference_manual/rm0091-stm32f0x1stm32f0x2stm32f0x8-advanced-armbased-32bit-mcus-stmicroelectronics.pdf) §3.2.1 gives 1 KiB pages for F03x/F04x/F05x and 2 KiB pages for F07x/F09x. Its DEV_ID table 138 gives F03x `0x444`, F04x `0x445`, F05x `0x440`, F07x `0x448`, F09x `0x442`. Each series datasheet gives exact capacity, operating voltage, and package PA13/SWDIO and PA14/SWCLK mapping; the series errata were checked for programming and RDP restrictions. Document revisions, official URLs, PDF SHA-256 values, reviewed sections, class mapping, and pin routes are in the packet.

Datasheets reviewed: [F042](https://www.st.com/resource/en/datasheet/stm32f042c4.pdf), [F048](https://www.st.com/resource/en/datasheet/stm32f048c6.pdf), [F071](https://www.st.com/resource/en/datasheet/stm32f071cb.pdf), [F072](https://www.st.com/resource/en/datasheet/stm32f072cb.pdf), [F078](https://www.st.com/resource/en/datasheet/stm32f078cb.pdf), [F091](https://www.st.com/resource/en/datasheet/stm32f091vc.pdf), [F098](https://www.st.com/resource/en/datasheet/stm32f098vc.pdf), [F038](https://www.st.com/resource/en/datasheet/stm32f038k6.pdf), [F058](https://www.st.com/resource/en/datasheet/stm32f058r8.pdf). Each has a matching series errata source pinned in the packet.

The 1.8 V ±8% F038/F048/F058/F078/F098 variants use distinct Programming Profiles with VDD 1.656–1.944 V and require NPOR held low until VDD is stable. F048/F078/F098 SWD pins are on VDDIO2; F038/F058 SWD pins are on VDD. The 2.0–3.6 V F042/F071/F072/F091 devices have conservatively qualified 2.4–3.6 V programming profiles; their SWD pins are on VDDIO2. VDDIO2 is limited to its 1.65–3.6 V datasheet range, and the SWD probe logic level must match the actual SWD supply. The software projection records these distinctions. Physical voltage, NPOR, and SWD I/O behavior are NOT_RUN and are not L3 claims.

## Unified Engine and limits

PR #1600's source review was reused because the source commit and the SHA-256 of `stm32f0x.cfg` and `stm32f1x.c` still match the source lock. The exact x86_64 Unified Engine tarball from build run `46376368452` has SHA-256 `e58c4942eb2b89c267a815f9d70792f7684225a1e020dbbb3a3413e582b9faff`; its binary has SHA-256 `c0f4a639df1b1ee477eaaa88d6c46913adee0988d73130cf482dac08e67827c2`. A SWD `remote_bitbang` adapter pointing to a nonexistent socket, `noinit`, and `flash banks` parsed the F0 target and reported `stm32f0x.flash (stm32f1x)` at `0x08000000`. No target connection was attempted.

Only probe, page erase, halfword program, read, and verify are in the Host-only SUPPORTED scope. Exact DEV_ID and nonfallback Flash-size register reads remain required before geometry admission. Mass/full-bank erase, RDP unlocking, option bytes, and security mutations remain blocked. Installed runtime and physical programming are NOT_VERIFIED.

## Qualification result and remaining blockers

156 in-scope exact ICPNs meet the Host-only SUPPORTED conditions above and promote to L2. `STM32F058T8Y6TR` remains L1: [ES0263 Rev 4](https://www.st.com/resource/en/errata_sheet/es0263-stm32f058c8r8-device-errata-stmicroelectronics.pdf) explicitly applies to F058C8/R8 and no T8-applicable ST errata evidence was identified. Resolve its silicon errata applicability or obtain a T8-specific ST source before promotion. Physical runtime, package wiring, voltage/NPOR observation, and real Flash/Verify are still required for any later L3 decision and are outside this Gate 1. This packet does not grant runtime execution or publish a live Catalog.
