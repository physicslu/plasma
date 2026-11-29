# STM32F103 VFQFPN36 exact 10 — L2 software qualification

**Baseline:** `467f16f6a337660eeb6424543ad9ec832aeb4d3f` (#1572). **Scope:** ten Production exact ICPNs; host-only documentary and pinned Provider review. The original UFQFPN36 exclusion packets remain historical and unchanged. No alias, hardware, installed Runtime, Socket, electrical design, or L3 claim is made.

## Canonical source and exact dispositions

The Production manifest selects `stm32f1-commercial-icpn-v2.csv` (280 rows, Git blob `5221891da96cee6927fea92cac33e2b7f73cea28`, SHA256 `2836d878ee5401c68d0471fb9d16dabbd03573346894f53092dbbb8a17c5a001`). The historical CSV remains Git blob `c3219788d61591a63aae8cd8df3d25ef15d5c8f3`. The new packet `openocd-0.12.0-stm32f103-vfqfpn36-10-v1.json` binds only these ten exact identities:

| Exact ICPNs | Geometry | Device ID | Profile |
| --- | --- | --- | --- |
| `STM32F103T4U6A` | 16 KiB, 16 × 1 KiB | `0x412` | `stm32f1-low-density-flash-v0` |
| `STM32F103T6U6A`, `STM32F103T6U7A` | 32 KiB, 32 × 1 KiB | `0x412` | `stm32f1-low-density-flash-v0` |
| `STM32F103T8U6`, `STM32F103T8U6TR`, `STM32F103T8U7`, `STM32F103T8U7TR` | 64 KiB, 64 × 1 KiB | `0x410` | `stm32f1-medium-density-flash-v0` |
| `STM32F103TBU6`, `STM32F103TBU6TR`, `STM32F103TBU7` | 128 KiB, 128 × 1 KiB | `0x410` | `stm32f1-medium-density-flash-v0` |

All ten are `SUPPORTED` at L2 for Probe, page Erase, Program, Read, and Verify via OpenOCD 0.12.0 commit `9ea7f3d647c8ecf6b0f1424002dfc3f4504a162c`, target `stm32f1x.cfg`, driver `stm32f1x`, and existing source lock `openocd-0.12.0-stm32f1-source-lock-v1`. Four new Base Device geometry profiles bind main Flash base `0x08000000`, one bank, 1 KiB pages, and halfword programming. Device ID and raw capacity must match the exact profile; a Flash size fallback is not qualification authority. Mass Erase, Option Bytes, OTP, and RDP/WP mutation have no qualification.

## Manufacturer review and package route

- [DS5936 Rev 7](https://www.st.com/resource/en/datasheet/stm32f103c6.pdf): T4/T6, Fig. 7 p25, Table 5, Fig. 38–39 pp75–77, Ordering Table 58. Suffix `A` is retained; grade 6 is −40 to 85 °C and grade 7 is −40 to 105 °C.
- [DS5319 Rev 20](https://www.st.com/resource/en/datasheet/stm32f103c8.pdf): T8/TB, Table 2, Fig. 8 p25, Table 5 pp27–33, Fig. 41–42 pp80–82, Ordering §7. `TR` is a packing variant only; each listed TR identity binds its corresponding reviewed non-TR order. No other TR code is inferred.
- [PM0075 Rev 2](https://www.st.com/resource/en/programming_manual/pm0075-stm32f10xxx-flash-memory-microcontrollers-stmicroelectronics.pdf) and RM0008 supply the Flash/programming context. [ES0348 Rev 10](https://www.st.com/resource/en/errata_sheet/es0348-stm32f101x46-stm32f102x46-stm32f103x46-device-errata-stmicroelectronics.pdf) explicitly lists T4/T6 suffix A. [ES096 Rev 15](https://www.st.com/resource/en/errata_sheet/es096-stm32f101x8b-stm32f102x8b-and-stm32f103x8b-mediumdensity-device-limitations-stmicroelectronics.pdf) explicitly lists T8; its Table 1 omits TB, so TB-specific errata applicability is **NOT_VERIFIED**. Both errata describe a Flash BSY indication delay after STRT; host-only qualification does not demonstrate a live erase sequence.

The two datasheets independently give the same 36-pin route: PA13/SWDIO 25; PA14/SWCLK 28; NRST 4; BOOT0 35; VDD 1/19/27; VSS 18/26/36; VDDA 6; VSSA 5. All applicable power rails, BOOT0, reset, SWD connection, operating voltage and protection state remain execution-time checks. This L2 route is documentary evidence only; it does not verify a physical Socket, Adapter, Pin Matrix, or electrical design.

Original bytes of the newly reviewed PDFs were not archived: `SOURCE_BYTES_NOT_ARCHIVED` / `NOT_ATTESTED`. The packet does not claim PDF byte SHA or byte length. Existing source locks are reused within their original scopes. The 77 L3 and 264 previously supported exact parts retain their historical qualification. The six unrelated L1 remain L1. The resulting STM32F1 coverage is 274/280 (97.86%); Global counts are L0 204, L1 5407, L2 197, L3 77, total 5885. This is a source projection; no live Catalog database was modified.
