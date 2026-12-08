# NXP Kinetis K10: 64 exact L1 programming candidates

Bounded ADR-0002 Catalog admission on independent main `c26b325bebf705c17476c6cb1d9c4128d8c03a62`. All 64 orderable parts are Active, have distinct NXP 12NCs and are not yet in the Canonical Registry. The exact identity was joined to the base and package; ordering information confirms normal internal P-Flash capacity. Capacities across the cohort: 32–1024 KiB. Clock grades: 50 MHz 32, 72 MHz 17, 100 MHz 11, 120 MHz 4.

- NXP Package/Quality exact records: [50 MHz](https://www.nxp.com/products/K10_50?tab=Package_Quality_Tab), [72 MHz](https://www.nxp.com/products/K10_72?tab=Package_Quality_Tab), [100 MHz](https://www.nxp.com/products/K10_100?tab=Package_Quality_Tab), [120 MHz](https://www.nxp.com/products/K10_120?tab=Package_Quality_Tab). The [canonical CSV](nxp-k10-64-commercial-l1-v1.csv) includes each material declaration, ordering data sheet, associated hashes, and exact PEmicro URL.
- [PEmicro Kinetis K1x](https://www.pemicro.com/arm/device_support/NXP_Kinetis/K1x/index.cfm) explicitly lists each exact part under its corresponding base device. The base page lists the matching internal Flash algorithm for the independent Cyclone ARM SWD/JTAG route. The publisher does not give an algorithm version on these pages; the reviewed base HTML is locked by SHA-256. No algorithm executable is included or run.

| PEmicro base | Exact count | P-Flash (KiB) | Published algorithm |
| --- | ---: | ---: | --- |
| [K10DN128M5](https://www.pemicro.com/arm/device_support/NXP_Kinetis/K1x/K10DN128M5/index.cfm) | 7 | 128 | `freescale_k10dn128m5_1x32x32k_pflash.arp` |
| [K10DN32M5](https://www.pemicro.com/arm/device_support/NXP_Kinetis/K1x/K10DN32M5/index.cfm) | 5 | 32 | `freescale_k10dn32m5_1x32x8k_pflash.arp` |
| [K10DN512M10](https://www.pemicro.com/arm/device_support/NXP_Kinetis/K1x/K10DN512M10/index.cfm) | 7 | 512 | `freescale_k10dn512m10_1x32x128k_pflash.arp` |
| [K10DN64M5](https://www.pemicro.com/arm/device_support/NXP_Kinetis/K1x/K10DN64M5/index.cfm) | 5 | 64 | `freescale_k10dn64m5_1x32x16k_pflash.arp` |
| [K10DX128M10](https://www.pemicro.com/arm/device_support/NXP_Kinetis/K1x/K10DX128M10/index.cfm) | 2 | 128 | `freescale_k10dx128m10_pflash_dflash_eeprom.arp` |
| [K10DX128M5](https://www.pemicro.com/arm/device_support/NXP_Kinetis/K1x/K10DX128M5/index.cfm) | 5 | 128 | `freescale_k10dx128m5_pflash_dflash_eeprom.arp` |
| [K10DX128M7](https://www.pemicro.com/arm/device_support/NXP_Kinetis/K1x/K10DX128M7/index.cfm) | 7 | 128 | `freescale_k10dx128m7_pflash_dflash_eeprom.arp` |
| [K10DX256M10](https://www.pemicro.com/arm/device_support/NXP_Kinetis/K1x/K10DX256M10/index.cfm) | 2 | 256 | `freescale_k10dx256m10_pflash_dflash_eeprom.arp` |
| [K10DX256M7](https://www.pemicro.com/arm/device_support/NXP_Kinetis/K1x/K10DX256M7/index.cfm) | 6 | 256 | `freescale_k10dx256m7_pflash_dflash_eeprom.arp` |
| [K10DX32M5](https://www.pemicro.com/arm/device_support/NXP_Kinetis/K1x/K10DX32M5/index.cfm) | 5 | 32 | `freescale_k10dx32m5_pflash_dflash_eeprom.arp` |
| [K10DX64M5](https://www.pemicro.com/arm/device_support/NXP_Kinetis/K1x/K10DX64M5/index.cfm) | 5 | 64 | `freescale_k10dx64m5_pflash_dflash_eeprom.arp` |
| [K10DX64M7](https://www.pemicro.com/arm/device_support/NXP_Kinetis/K1x/K10DX64M7/index.cfm) | 4 | 64 | `freescale_k10dx64m7_pflash_dflash_eeprom.arp` |
| [K10FN1M0M12](https://www.pemicro.com/arm/device_support/NXP_Kinetis/K1x/K10FN1M0M12/index.cfm) | 2 | 1024 | `freescale_k10fn1m0m12_1x32x256k_pflash.arp` |
| [K10FX512M12](https://www.pemicro.com/arm/device_support/NXP_Kinetis/K1x/K10FX512M12/index.cfm) | 2 | 512 | `freescale_k10fx512m12_pflash_dflash_eeprom.arp` |

Evidence applies to ordinary internal P-Flash only. Data Flash, FlexNVM, EEPROM and protected areas are out of scope, including when named in a vendor algorithm title. The fixed OpenOCD driver remains a candidate; OEM SIM_SDID / FCFG geometry has not yet been independently matched for this exact cohort. No OpenOCD target binding, PLASMA executable backend, L2/L3 or HIL asserted. General Selector +64; Job Picker +0. If this PR alone merges, NXP exclusive L0/L1/L2/L3 moves from 101/426/0/0 to 101/490/0/0. Historical evidence is unchanged.
