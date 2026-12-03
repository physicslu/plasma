# STM32F4 L1 to L2 software programming qualification (2026-12-02)

## Scope and baseline

This is host-only source qualification of main internal Flash for the 387 exact STM32F4 ICPNs in the canonical commercial inventory. It uses the existing three-stage research, deterministic validation and admission architecture. The baseline is merged PRs #1600, #1602 and #1606. No physical programming, installed runtime, PPU or Site readiness, HIL, deployment, option-byte change or L3 promotion is claimed. A noinit CFG PASS only establishes OpenOCD configuration parsing and bank declaration.

| Batch | Series | L1 before | L2 after |
| --- | --- | ---: | ---: |
| F4-B1 | F401 43, F410 20, F411 22, F446 34 | 119 | 119 |
| F4-B2 | F405 16, F407 21, F415 8, F417 13, F412 37 | 95 | 95 |
| F4-B3 | F413 27, F423 12 | 39 | 39 |
| F4-B4 | F427 23, F429 30, F437 21, F439 18, F469 28, F479 14 | 134 | 134 |

The qualification packet records each exact ICPN, package, physical SWD pin numbers, DEV_ID, capacity, class, three applicable manufacturer documents and its shared profiles. Its source lock records official URL, document revision, PDF SHA-256, reviewed sections, exact applicability and pinned Provider source SHA-256. The packet and profiles are SHA-256 locked. The official manufacturer sources comprise 8 reference manuals, 10 errata sheets and 14 distinct datasheets covering all 17 series. Each source hash was checked against the downloaded ST PDF; revision text was inspected in each PDF.

## Pinned Provider and operation model

Unified plasma-openocd source commit `5088db4c9154ca833c6d558381074b33672e127a`, x86_64 Engine ID `0.12.0+dev-5088db4c9154-10104501d1712952`, artifact SHA-256 `ab10b1306fab516a5c227fb0e48682778e4370909078823c7bb69a66947e95de`; CFG `tcl/target/stm32f4x.cfg`, driver `src/flash/nor/stm32f2x.c`, block loader `contrib/loaders/flash/stm32/stm32f2x.inc`. The CFG also declares OTP and optional external QSPI, but this qualification covers only main Flash at `0x08000000`. OTP, QSPI, option bytes, RDP changes, bank-mode changes and protection changes are excluded.

The driver probes DEV_ID at `0xE0042000` and 16-bit Flash size at `0x1FFF7A22`. Qualification requires exact expected DEV_ID and a valid, nonzero, non-`0xFFFF` size matching the canonical ICPN capacity; its fallback maximum and user bank-size override are not acceptable evidence. Erase uses sector SNB encoding and program uses the 16-bit block loader or halfword fallback, with an 8-bit tail. Read and verify use OpenOCD target readback. The approved 2.4–3.6 V operating band covers the manufacturer's minimum supply for 16-bit programming; the MCU's theoretical higher parallelism is not the Provider's selected program width. RDP0, unprotected target sectors and PCROP disabled are admission conditions. No operation attempts to unlock protected Flash or change option bytes.

### Focused findings

- **F412 1024 KiB:** The pinned driver's invalid-size fallback maximum for DEV_ID `0x441` is 512 KiB. A valid 1024 KiB register value is used by the driver and yields the 12-sector 1024 KiB geometry. A zero/`0xFFFF`/unreadable value or a user override cannot qualify a 1024 KiB exact ICPN. [RM0402 Rev 7](https://www.st.com/resource/en/reference_manual/rm0402-stm32f412-advanced-armbased-32bit-mcus-stmicroelectronics.pdf), [F412 datasheet Rev 9](https://www.st.com/resource/en/datasheet/stm32f412zg.pdf).
- **F42x/F43x/F469/F479:** 512 KiB is single bank with DB1M clear; 1024 KiB supports single bank with DB1M clear (12 logical sectors) or dual bank with DB1M set (16 sectors); 2048 KiB is dual bank (24 sectors). In dual mode, bank 2's hardware sector encoding starts at `0x10`, independently from its logical index. The `BFB2` boot selection is not an address swap for main Flash. Protection bits are assessed for the selected organization. [RM0090 Rev 22](https://www.st.com/resource/en/reference_manual/rm0090-stm32f405-415-stm32f407-417-stm32f427-437-and-stm32f429-439-advanced-armbased-32bit-mcus-stmicroelectronics.pdf), [RM0386 Rev 6](https://www.st.com/resource/en/reference_manual/rm0386-stm32f469xx-and-stm32f479xx-advanced-armbased-32bit-mcus-stmicroelectronics.pdf).
- **F413/F423 1536 KiB:** One bank has 16 physical sectors. Sectors 14 and 15 have independent addresses, size and SNB encoding but share protection bit 14 as the driver implements. [RM0430 Rev 9](https://www.st.com/resource/en/reference_manual/rm0430-stm32f413423-advanced-armbased-32bit-mcus-stmicroelectronics.pdf).
- **Electrical width:** Block writes and halfword fallback use `FLASH_PSIZE_16`; byte tails use `FLASH_PSIZE_8`. The qualification band is 2.4–3.6 V and never claims 32-bit/64-bit programming. [RM0090 Rev 22](https://www.st.com/resource/en/reference_manual/rm0090-stm32f405-415-stm32f407-417-stm32f427-437-and-stm32f429-439-advanced-armbased-32bit-mcus-stmicroelectronics.pdf), [RM0402 Rev 7](https://www.st.com/resource/en/reference_manual/rm0402-stm32f412-advanced-armbased-32bit-mcus-stmicroelectronics.pdf).

For F42x/F43x/F469/F479, the reviewed main-Flash organizations and protection ranges are:

| Capacity | DB1M | Bank ranges | FLASH_CR.SNB | WRP protection bits |
| --- | --- | --- | --- | --- |
| 512 KiB | 0 | Bank 1 `0x08000000–0x0807FFFF` | `0x00–0x07` | `0–7` |
| 1024 KiB single | 0 | Bank 1 `0x08000000–0x080FFFFF` | `0x00–0x0B` | `0–11` |
| 1024 KiB dual | 1 | Bank 1 `0x08000000–0x0807FFFF`; Bank 2 `0x08080000–0x080FFFFF` | Bank 1 `0x00–0x07`; Bank 2 `0x10–0x17` | Bank 1 `0–7`; Bank 2 `12–19` |
| 2048 KiB | fixed dual | Bank 1 `0x08000000–0x080FFFFF`; Bank 2 `0x08100000–0x081FFFFF` | Bank 1 `0x00–0x0B`; Bank 2 `0x10–0x1B` | Bank 1 `0–11`; Bank 2 `12–23` |

The packet also records reviewed REV_ID values by device class from applicable ST errata. They identify the reviewed silicon revisions; they do not substitute for the exact DEV_ID, Flash-size register, package or main-Flash geometry checks.

## Data model and admission

Ten shared programming profiles group by DEV_ID, class, electrical requirements and bank support. Eight sector geometry profiles group by capacity (64, 128, 256, 384, 512, 1024, 1536 and 2048 KiB). Each sector stores start address, byte size, bank, logical index, hardware SNB encoding, FLASH_CR SNB bits and protection bit. The 1024 KiB profile contains single and dual variants; class admission excludes the dual variant outside the F42x/F43x/F469/F479 families. Unequal sectors are never represented as fixed pages. SQLite validation accepts the new sector shape while retaining the existing page shape.

The source loader fails closed on packet, pin, inventory, Provider, profile, document, device ID and geometry drift. An L2 exact ICPN requires a valid size-register read, matching device ID and approved bank organization at runtime; the source qualification itself does not make a Job executable. Remaining F4 L1 Provider blockers: zero in the reviewed canonical inventory. Unknown or changed exact identities remain L1 or unqualified.

## Reconciliation

Global Catalog before: L0 204, L1 4837, L2 767, L3 77. After: L0 204, L1 4450, L2 1154, L3 77. Existing L2/L3 remain intact. The SQLite test imports the baseline into an isolated database, stages 387 changes, checks malformed sector boundaries, publishes, verifies prior L2/L3, then rolls back. No live Catalog publication is performed.
