# NXP S12P: 54 exact L1 programming candidates

Bounded ADR-0002 admission on standalone main `c26b325bebf705c17476c6cb1d9c4128d8c03a62`. All 54 Exact ICPNs have distinct NXP 12NCs, are Active, and did not exist in the Canonical Registry. Packages: 24 HVQFN48, 19 LQFP64, 11 HQFP80.

- [NXP S12P Package/Quality](https://www.nxp.com/products/S12P?tab=Package_Quality_Tab): exact orderable codes, package, lifecycle and linked material declarations. Reviewed HTML SHA-256 `89ef0ffec0bc3a7b3fab8ac92e823baf71c03b9205802500eef2e2ca36c320d2`.
- [NXP MC9S12P128RMV1 Rev. 1.14](https://www.nxp.com/docs/en/data-sheet/MC9S12P128RMV1.pdf#page=18): §1.2.1 Table 1 and §1.3.2 for on-chip P-Flash, §1.3.15 for BDM. Reviewed PDF SHA-256 `5e16b10c34c13adad11a82fad13dc40b509360c499120390ab62002127d31a69`.
- [PEmicro PROG12Z algorithm list](https://www.pemicro.com/downloads/flash_algorithm/FlashAlgorithms_Internal_FREESCALE_12P.cfm): the four matched Linear Pflash algorithms over BDM. Reviewed HTML SHA-256 `41aa6416fffaacefdfda2dd190b4dbc85922fe890e1af86d83017d3b9301e45e`. The version marker is quoted as published.

| Base device | Exact parts | P-Flash (KiB) | Published algorithm | Version |
| --- | ---: | ---: | --- | --- |
| 9S12P32 | 11 | 32 | `Freescale_9S12P32_1x16x16k_32k_Linear_Pflash.12p` | `1.06*` |
| 9S12P64 | 14 | 64 | `Freescale_9S12P64_1x16x32k_64k_Linear_Pflash.12p` | `1.06*` |
| 9S12P96 | 14 | 96 | `Freescale_9S12P96_1x16x48k_96k_Linear_Pflash.12p` | `1.05*` |
| 9S12P128 | 15 | 128 | `Freescale_9S12P128_1x16x64k_128k_Linear_Pflash.12p` | `1.06*` |

The [canonical CSV](nxp-s12p-54-commercial-l1-v1.csv) is bound by row count, Git blob and SHA-256. Only ordinary P-Flash is in scope: no Data Flash, EEPROM, external Flash or protected areas. No PEmicro binary is shipped or executed. This is independent L1 evidence, not an OpenOCD mapping, PLASMA Job, L2/L3 or HIL qualification. General Selector +54; Job Picker +0. NXP L0/L1/L2/L3 would change from 101/426/0/0 to 101/480/0/0 if this PR alone merges. Historical evidence is unchanged.
