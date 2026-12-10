# NXP MPC5747C: 15 exact L1 programming candidates

ADR-0002 Catalog-only admission on independent main `bc2ad7cc78849578ffda40d7255fc6cc0494cabe`: 15 Active original orderable parts and distinct NXP 12NCs, HLQFP176 ×10, LBGA324 ×3, LBGA256 ×2. Per-part original links appear in the [Canonical CSV](nxp-mpc5747c-15-commercial-l1-v1.csv), bound by row count, Git blob and SHA-256. [NXP identity source](https://www.nxp.com/products/MPC574xB-C-G?tab=Package_Quality_Tab) SHA-256: `fb09abdb190065d181ca0e7f6a9126debc2370fb6eadbf64941af4c2227fc1f4`.

- [NXP MPC5748G family datasheet](https://www.nxp.com/docs/en/data-sheet/MPC5748G.pdf#page=7), Table 2 MPC5747 column, lists normal Code Flash blocks 0–13 at 0x01000000–0x0137FFFF inclusive, 14 × 256 KiB = 3584 KiB. The nominal 4 MB is **not** an ordinary Code Flash size. Separate Table 3 Data Flash excluded, as are OTP and protected regions. Datasheet SHA-256: `d95f949afca18b9bc7048ac66009128419d0a0d8499389c64972bdefe0b3c6e9`.
- [PEmicro QORIVVAP algorithm listing](https://www.pemicro.com/downloads/flash_algorithm/FlashAlgorithms_Internal_FREESCALE_QORIVVAP.cfm) explicitly names MPC5747C PROGPPCNEXUS / Qorivva JTAG `NXP_MPC5747C_4MB_CFlash.pcp` v1.00. The 4MB filename is not a geometry claim. Archived provider HTML SHA-256: `599829de9798cf468f9e457e7a5a9e47e0b4c1dd6b5f5e6dcc935d8891bc28b2`. No OpenOCD mapping, PLASMA Job, L2 or hardware qualification.

General Selector +15; Job Picker +0. Formal NXP L0/L1/L2/L3 would move from 101/1212/0/0 to 101/1227/0/0 if this Draft alone merged.

This admission does not alter current OpenOCD engine packets, source locks or route receipts under the #1672 family qualification model.
