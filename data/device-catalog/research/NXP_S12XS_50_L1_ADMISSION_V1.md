# NXP S12XS: 50 exact L1 programming candidates

Bounded ADR-0002 admission on standalone main `c26b325bebf705c17476c6cb1d9c4128d8c03a62`. Each of 50 Active Exact ICPNs has a distinct NXP 12NC and is new to the Canonical Registry. Packaging: 20 LQFP64, 17 HQFP80, 13 LQFP112.

- [NXP S12XS Package/Quality](https://www.nxp.com/products/S12XS?tab=Package_Quality_Tab): exact ordering identities, material declarations, lifecycle and packaging. Reviewed HTML SHA-256 `d1ff36a2815857d261278eb92f257dcd53e41f45f1c425243cbb43ed4897dd4d`.
- [NXP MC9S12XS256RMV1 Rev. 1.13](https://www.nxp.com/docs/en/data-sheet/MC9S12XS256RMV1.pdf): Chapters 18–20 distinguish the 256/128/64 KiB internal P-Flash modules and Data Flash. Reviewed PDF SHA-256 `c300b2784e37e62420bba966ba2105a7c3192d224cd8a8860a5e6011eab5f740`.
- [PEmicro PROG12Z algorithm list](https://www.pemicro.com/downloads/flash_algorithm/FlashAlgorithms_Internal_FREESCALE_12P.cfm): independent BDM route using the matching normal Linear Pflash algorithms below. Reviewed HTML SHA-256 `41aa6416fffaacefdfda2dd190b4dbc85922fe890e1af86d83017d3b9301e45e`. Version markers are retained as published.

| Base device | Exact parts | P-Flash (KiB) | Published algorithm | Version |
| --- | ---: | ---: | --- | --- |
| 9S12XS64 | 10 | 64 | `Freescale_9S12XS64_1x16x32k_64k_Linear_Pflash.12p` | `1.03*` |
| 9S12XS128 | 21 | 128 | `Freescale_9S12XS128_1x16x64k_128k_Linear_Pflash.12p` | `1.08*` |
| 9S12XS256 | 19 | 256 | `Freescale_9S12XS256_1x16x128k_256k_Linear_Pflash.12p` | `1.07*` |

The [canonical CSV](nxp-s12xs-50-commercial-l1-v1.csv) is bound by row count, Git blob and SHA-256. Normal internal P-Flash only; excludes Data Flash, EEPROM, external Flash and protected regions. No vendor executable is shipped or used. No OpenOCD target mapping, PLASMA executable backend, L2/L3 or HIL. General Selector +50; Job Picker +0. If this PR alone merges, NXP L0/L1/L2/L3 changes from 101/426/0/0 to 101/476/0/0. Historical evidence stays unchanged.
