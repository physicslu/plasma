# STM32U0 L1 → L2 qualification — 2026-12-08

Owner Gate 1 approved A01–A08, U0-B1–B7, single Draft PR, ChatGPT Direct, existing Engine/Registry/Delta Planner, no Codex, Engine recompilation/change, Programming Runtime, FPGA, CBO, deployment, hardware or merge. Evidence insufficient stays L1. Trusted main `0179583fcdf3a0a2b263b6b6c370b6cdf2d0613c`.

## Inventory and source review

68 exact identities / 26 base devices; U031 20, U073 36, U083 12. The [candidate packet](../../data/ic-support/research/stm32u0-qualification-candidates-v1.json) binds the unchanged canonical family CSV and manufacturer basic profile. Seven series/capacity cohorts: 4, 7, 9, 7, 13, 16, 12. Three official datasheets Rev2, two errata (ES0603 Rev2 and ES0602 Rev3), and RM0503 Rev4 indexed sections. Datasheet ordering, SWDIO/PA13, SWCLK/PA14 and NRST/PF2 columns reviewed for the eight package topologies, including both separate U073 and U083 tables; all 26 base devices occur in the applicable errata table, revision A = 0x1000. All six raw document byte/cover revision receipts were observed in hosted CI; full power-domain/pin electrical and operation-specific review not yet complete.

- [DS14581 Rev2](https://www.st.com/resource/en/datasheet/stm32u031c6.pdf): p1, p31, p33, p73, p124; U031.
- [DS14548 Rev2](https://www.st.com/resource/en/datasheet/stm32u073c8.pdf): p1, p32, p35, p79, p135; U073.
- [DS14463 Rev2](https://www.st.com/resource/en/datasheet/stm32u083cc.pdf): p1, p32, p35, p79, p135; U083.
- [ES0603 Rev2](https://www.st.com/resource/en/errata_sheet/es0603-stm32u031x468-device-errata-stmicroelectronics.pdf): p1 Tables 1/2, p2 Table 3.
- [ES0602 Rev3](https://www.st.com/resource/en/errata_sheet/es0602-stm32u073xx-and-stm32u083xx-device-errata-stmicroelectronics.pdf): p1 Tables 1/2, p2 Table 3.
- [RM0503 Rev4](https://www.st.com/resource/en/reference_manual/rm0503-stm32u0-series-advanced-armbased-32bit-mcus-stmicroelectronics.pdf): indexed Rev4 p65, p71, p88, p90; original bytes and cover revision observed.

## Source-derived algorithm boundary

Pinned [stm32u0x.cfg](https://github.com/openocd-org/openocd/blob/5088db4c9154ca833c6d558381074b33672e127a/tcl/target/stm32u0x.cfg), [driver](https://github.com/openocd-org/openocd/blob/5088db4c9154ca833c6d558381074b33672e127a/src/flash/nor/stm32l4x.c), [header](https://github.com/openocd-org/openocd/blob/5088db4c9154ca833c6d558381074b33672e127a/src/flash/nor/stm32l4x.h), [loader](https://github.com/openocd-org/openocd/blob/5088db4c9154ca833c6d558381074b33672e127a/contrib/loaders/flash/stm32/stm32l4x.c). Two DEV_IDs 0x459/0x489, single bank 2 KiB erase / 8-byte write, five capacities, SRAM 12/40 KiB, 4 KiB work area, OTP bank declared but excluded. Datasheet Flash tables specify 125 us maximum normal doubleword and 40 ms page erase. These are source facts, not measured timing.

**Common CFGBSY gap:** RM0503 Rev4 pp71,88,90 requires FLASH_SR.CFGBSY bit18 clear before writing FLASH_CR. Pinned driver lines 1039–1077 and 2018 wait on bit16 only for U0; loader lines 39 and 64–70 use the same mask. Static status 0x00040000 passes current busy predicate but violates the manufacturer condition. No U0-specific guard in current adapter lines 356–381; reset/halt alone is not proof that bit18 is clear before every mutation. This is a static counterexample, not a measured silicon failure. Raw size fallback/override (driver lines 2083–2102; adapter guard XL-only) is another unresolved admission constraint. Do not modify Engine or Runtime under this Gate. Main Flash only; no RDP/WRP changes, OTP, mass-erase recovery or execution. All 68 currently retain L1 while evidence gaps remain.

## Acceptance and next steps

Reuse existing Delta Planner (U0 added), ARMv7 route planner (U0 registered, receipt recorded), existing Registry and promotion parity. No new Provider or programming/geometry schema until supported admission exists. Five negative controls and exact L1 registry assertion observed PASS in IC Support run 48000813466 before its missing-route-evidence failure. Six original PDF byte/revision receipts retained from job 147255175342; ARMv7 and x86_64 NoInit reports observed PASS in run 48000813585, jobs 147255255042 and 147255254943, respectively. ARMv7 artifact 16141900580 registered for existing provenance validation; both reports retained in the candidate packet. Temporary PDF acquisition and x86_64 diagnostic workflow modifications removed. Three technical blockers remain: CFGBSY, exact capacity and electrical. No new promotion. NoInit proves parsing only, not physical E/P/V. Gate 2 NOT READY. No execution or publication.
