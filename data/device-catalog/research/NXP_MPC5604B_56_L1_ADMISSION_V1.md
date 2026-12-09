# NXP MPC5604B: 56 exact L1 programming candidates

Bounded ADR-0002 Catalog admission. On independent main `c26b325bebf705c17476c6cb1d9c4128d8c03a62`, all 56 Exact ICPNs and corresponding NXP 12NCs are distinct and not yet present in the Canonical catalog. Package counts: 13 LQFP64, 26 LQFP100, 17 LQFP144. The source-lock binds all exact identifiers, packages, 12NCs and applicability to MPC5604B.

- [NXP Package/Quality](https://www.nxp.com/products/MPC560xB?tab=Package_Quality_Tab) lists the exact Active orderable codes and each material statement. Reviewed HTML SHA-256: `6ed00958066b1b9ae6f23e85b4498a172dacacd01301df909a701476601cb0a0`.
- [NXP selector guide](https://www.nxp.com/docs/en/fact-sheet/MPC560XBFAMFS.pdf) lists 512 KiB Code Flash for the exact base and distinguishes 64 KiB Data Flash. Reviewed PDF SHA-256: `dcc32cf91e5045d3baaba3b08997fb07259adf38d61e3874930580f54b63a87d`.
- [PEmicro QORIVVAP official algorithm list](https://www.pemicro.com/downloads/flash_algorithm/FlashAlgorithms_Internal_FREESCALE_QORIVVAP.cfm) lists `NXP_MPC5604B_1x32x128k_CFlash.pcp` v1.13, 512 KiB Code Flash, for PROGPPCNEXUS / Qorivva JTAG. Reviewed HTML SHA-256: `599829de9798cf468f9e457e7a5a9e47e0b4c1dd6b5f5e6dcc935d8891bc28b2`. Normal Code Flash only; no Data Flash, EEPROM, external Flash or protected areas. No PEmicro executable artifact is included or used.

[Canonical CSV](nxp-mpc5604b-56-commercial-l1-v1.csv) is bound by source row count, Git blob and SHA-256 in the catalog manifest. This is independent PEmicro route evidence: no OpenOCD target mapping, no PLASMA executable backend, no L2/L3 or HIL. General Selector +56; Job Picker +0. NXP exclusive L0/L1/L2/L3 would move from 101/426/0/0 to 101/482/0/0 on merging this PR alone. Historical evidence remains unchanged.
