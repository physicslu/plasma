# NXP MPC5604C: 16 exact L1 programming candidates

ADR-0002 Catalog-only admission on independent main `c26b325bebf705c17476c6cb1d9c4128d8c03a62`: 16 distinct Active original orderable parts and NXP 12NCs, LQFP64 ×5 and LQFP100 ×11. Every row binds the [NXP Package/Quality table](https://www.nxp.com/products/MPC560xB?tab=Package_Quality_Tab) and exact material declaration. OEM HTML SHA-256: `6ed00958066b1b9ae6f23e85b4498a172dacacd01301df909a701476601cb0a0`.

- [NXP MPC5604B/C datasheet](https://www.nxp.com/docs/en/data-sheet/MPC5604BC.pdf#page=99), Figure 45, documents density code 4 for 512 KiB, C for Gateway (not B for Body), and package codes LH and LL. [NXP Selector Guide](https://www.nxp.com/docs/en/fact-sheet/MPC560XBFAMFS.pdf#page=2) lists the C derivative with both 64 and 100 LQFP packages, 512 KiB on-chip Code Flash and separate Data Flash. Datasheet SHA-256: `56a1b3cee6b6cf941789baf69eb53ec5e148a84dc16ae2921e8aa15ec2d0ef8e`.
- [PEmicro QORIVVAP algorithm listing](https://www.pemicro.com/downloads/flash_algorithm/FlashAlgorithms_Internal_FREESCALE_QORIVVAP.cfm) lists PROGPPCNEXUS / Qorivva JTAG `NXP_MPC5604C_1x32x128k_CFlash.pcp` v1.13, 512 KiB ordinary internal Code Flash for the C derivative. Archived provider HTML SHA-256: `599829de9798cf468f9e457e7a5a9e47e0b4c1dd6b5f5e6dcc935d8891bc28b2`. No OpenOCD mapping, PLASMA Job, L2, hardware qualification, or claim about Data Flash/EEPROM/OTP or protected sectors.

[Canonical CSV](nxp-mpc5604c-16-commercial-l1-v1.csv) is bound by row count, Git blob and SHA-256. General IC Selector +16, Job Picker +0. Formal NXP L0/L1/L2/L3 would change from 101/426/0/0 to 101/442/0/0 if this Draft alone were merged.

Main-sync basis: `0179583fcdf3a0a2b263b6b6c370b6cdf2d0613c` (#1672). Family-scoped qualification keeps the accepted main OpenOCD packets, locks and receipts byte-for-byte unchanged; this Catalog admission adds no OpenOCD route.
