# LPC11Ux: 22 new exact bounded SWD/IAP L2 rows

This is the next independent family delta under the #1705 source-only policy.
Exact source scope: 4 × LPC11U1x (Rev B only), 6 × LPC11U2x (Rev B), and 12 ×
LPC11U3x (Rev A). LPC11U24FHI33/301Y belongs to a separately reviewed
older cohort and remains L1. No L3, hardware capability or execution permission
is added.

- [NXP Package/Quality](https://www.nxp.com/products/LPC11U00?tab=Package_Quality_Tab)
  establishes the Active exact material codes. The [U1x data sheet](https://www.nxp.com/docs/en/data-sheet/LPC11U1X.pdf),
  [U2x data sheet](https://www.nxp.com/docs/en/data-sheet/LPC11U2X.pdf) and
  [U3x data sheet](https://www.nxp.com/docs/en/data-sheet/LPC11U3X.pdf)
  independently bind package, SWD and supply pins, geometry and SRAM.
  SWDIO is PIO0_15, not LPC111x PIO1_3. The TFBGA48, HVQFN32/33,
  LQFP48 and LQFP64 alternatives use their own pin/ball mapping.
- [NXP UM10462 Rev.4.1 Ch.20](https://www.keil.com/dd/docs/datashts/nxp/lpc11uxx/um10462.pdf)
  and [NXP Programming Specification Table 37](https://community.nxp.com/pwmxy87654/attachments/pwmxy87654/lpc/38999/1/PS_LPC1_2_4000_v230_preliminary_140324_red.pdf#page=137)
  corroborate the exact silicon IAP IDs. The LPC11U35FBD64/401 package has
  two documentary IDs at the same 64 KiB geometry. The shared pinned
  [target](https://github.com/openocd-org/openocd/blob/5088db4c9154ca833c6d558381074b33672e127a/tcl/target/lpc11xx.cfg)
  and [LPC2000 driver](https://github.com/openocd-org/openocd/blob/5088db4c9154ca833c6d558381074b33672e127a/src/flash/nor/lpc2000.c)
  use SWD and IAP CMD54, not the DPIDR as silicon identity. Existing #1705
  NoInit evidence describes parser behavior only, not operation or silicon.
- One ordinary P-Flash bank (16, 24, 32, 40, 48, 64, or 96 KiB) uses
  4 KiB sectors, including 24 regular sectors on the 96 KiB parts. No
  128 KiB profile is inferred. Use normal CMD50/CMD52 erase, CMD50/CMD51
  program (256-byte alignment, full 256/512-byte driver chunks), and compare
  normalized programmed bytes through ordinary mapped P-Flash. CMD53 blank
  check is not image verification. Do not rewrite un-erased ECC groups, use
  protected devices, change protection configuration, or address the separate
  boot ROM, EEPROM or USB ISP.
- Nominal 12 MHz clock, bounded 3.0–3.6 V inside the documented working
  range, Flash timing characteristics through 85 °C, reset-halted, and no
  other active SRAM allocation. A 1 KiB configured work area supports the
  692-byte normal programming allocation in the documented SRAM0; retain
  the final 32 bytes from RM §20.8.9. The [U1x errata](https://www.nxp.com/docs/en/errata/ES_LPC11U1X.pdf#page=7)
  exclude Rev A IRC.1 (accuracy deviation) from this nominal clock scope,
  not the whole exact ordering code. U2x/U3x USB-ROM errata do not authorize
  USB programming and are not LPC111x XL ROM.1.

The [source packet](nxp-lpc11ux-22-l2-source-only-v1.json) carries separate
exact dispositions and fingerprints. All data stays Catalog-only.
