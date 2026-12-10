# LPC111x remaining 37: exact Source-only delta after #1705

Three independently reviewed LPC1100L records qualify for bounded ordinary
operations; the 34 LPC1100XL records remain L1. #1705's first 44 records and its
NoInit receipt remain byte-identical. This is neither hardware qualification
nor execution authorization.

| Exact order code | NXP 12NC | Program Flash | SRAM | Marking |
|---|---|---:|---:|---|
| LPC1110FD20,529 | 935297015529 | 4 KiB | 1 KiB | A |
| LPC1110FD20Y | 935297015518 | 4 KiB | 1 KiB | A |
| LPC1112FHI33/102,5 | 935297404551 | 16 KiB | 2 KiB | A/B/C |

- [NXP Package/Quality](https://www.nxp.com/products/LPC1100?tab=Package_Quality_Tab)
  binds the three Active 12NCs. [NXP Data Sheet](https://www.nxp.com/docs/en/data-sheet/LPC111X.pdf)
  identifies both precise LPC1100L order bases and Flash/SRAM.
  [UM10398 Rev.12.4](https://community.nxp.com/pwmxy87654/attachments/pwmxy87654/lpc/28119/2/UM10398.pdf)
  connects LPC1112FHI33/102 to LPC1112 HVQFN33, Chapter 9 Table 159,
  Fig.17 and Table 161: RESET 2, SWCLK 19, SWDIO 25, VDD 6/29, exposed
  VSS 33. The thermal pad is not a perimeter lead. LPC1110FD20 uses the
  exact SO20 mapping: SWCLK 3, SWDIO 10, RESET 17, VDD 15, VSS 16.
- The pinned [driver](https://github.com/openocd-org/openocd/blob/5088db4c9154ca833c6d558381074b33672e127a/src/flash/nor/lpc2000.c#L1221-L1309)
  probes by **IAP CMD54**, not a direct DEVICE_ID register read. RM Table
  387 pp.431–432 maps 0x0A07102B/0x1A07102B to LPC1110FD20 and
  0x2524D02B to LPC1112FHI33/102. Pinned probe yields 4 KiB or 16 KiB
  as appropriate. The DAP port ID is separate.
- The pinned [lpc11xx CFG](https://github.com/openocd-org/openocd/blob/5088db4c9154ca833c6d558381074b33672e127a/tcl/target/lpc11xx.cfg)
  and lpc1xxx define a 1 KiB work area at SRAM base. The pinned
  [allocator](https://github.com/openocd-org/openocd/blob/5088db4c9154ca833c6d558381074b33672e127a/src/target/target.c#L2018-L2087)
  uses the first sufficiently large aligned free interval. Starting with
  an unused work area, probe reserves and returns 260 B. Program uses
  180 B for the IAP frame (52 B metadata/code plus 128 B stack) and 512 B
  staging. Those 692 bytes end below offset 992 where the reserved ROM
  area starts on the 1 KiB SKU. RM §26.4.10 establishes the 128 B stack
  and top 32 B reservation. This is source arithmetic, not measured RAM.
- Reuse ordinary 4 KiB erase, 256 B-aligned full transfers to erased
  locations, reset-halted 12 MHz LPC1100L target, correct image checksum,
  interrupts inactive and unprotected Flash. Compare independent readback
  of programmed bytes; distinguish IAP CMD53 blank check from verify.
  No protection changes, unlock, mass erase, or partial-write semantics.
- [LPC1110 separate errata Rev.2](https://www.nxp.com/docs/en/errata/ES_LPC1110_11_12_14.pdf)
  covers revision A; [LPC111x errata Rev.6.1](https://www.nxp.com/docs/en/errata/ES_LPC111X.pdf)
  covers FHI33 and distinguishes non-XL from XL. The profile retains its
  3.0–3.6 V and maximum 85 °C program conditions, with VDD.1 ramp from
  at most 200 mV in at most 500 ms and at least 12 µs at the prior low.
- The 34 XL entries are explicitly retained L1. The vendor's ROM.1
  documents false BUSY during required *normal* erase/program. The pinned
  driver does not implement the vendor completion check. General abnormal
  error propagation remains a separate reliability concern and is not
  treated as a blanket veto for the three non-XL parts.

See the [exact evidence packet](nxp-lpc111x-remaining-l2-source-only-v1.json)
for source hashes, individual geometry/identity and recorded dispositions.
