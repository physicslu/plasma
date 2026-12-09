# NXP S12G: 159 exact L1 programming candidates

This is the next bounded NXP Catalog-only family batch after S12XE (#1670). It admits 159 Exact ICPNs not present anywhere in the canonical manifest at base `a65654e1490e848eaea66c4da2c695a479e9f08f`. It proposes no L0 additions, Engine changes, executable backend, L2/L3 qualification or hardware activity.

## Source chain

- NXP [S12G Package/Quality](https://www.nxp.com/products/S12G?tab=Package_Quality_Tab): exact Active commercial ordering codes, unique 12NC, packages, link to each material statement. Retained HTML SHA-256 `7b251fec1ed6cf2f11de17836bd692632a734013c545b281af5f74e7af51db9c`.
- NXP [S12G Family Reference Manual](https://www.nxp.com/docs/en/data-sheet/MC9S12GRMV1.pdf): Table 1-1 family P-Flash and Part/Mask identification, retained PDF SHA-256 `30cae329074b424a0acf5583be7dbb1a92d439c9f6341d8d660ad32568b0fa33`.
- PEmicro [PROG12Z / BDM published algorithm table](https://www.pemicro.com/downloads/flash_algorithm/FlashAlgorithms_Internal_FREESCALE_12P.cfm): exact same-base `.12p` algorithm name, listed version, and linear P-Flash geometry, bound in the admission registry. HTML SHA-256 `41aa6416fffaacefdfda2dd190b4dbc85922fe890e1af86d83017d3b9301e45e`. No algorithm binary was executed or shipped. The route is independent, not OpenOCD; scope is ordinary on-chip P-Flash, not EEPROM, external Flash or protected regions.

The [canonical CSV](nxp-s12g-159-commercial-l1-v1.csv) binds each exact identifier to its unique 12NC, material, base and Flash size. Catalog manifest binds row count, Git blob and SHA-256. Counts by base: G128 19; G192 11; G240 14; G48 15; G64 16; G96 15; GA128 6; GA192 6; GA240 7; GA48 2; GA64 1; GN16 12; GN32 17; GN48 13; GNA16 3; GNA32 2.

## Acceptance

NXP exclusive levels on base: 101/426/0/0; projected: 101/585/0/0. All 159 must appear in the general Selector as L1, and zero in Job Picker. The immutable cohort fails closed on membership, identity evidence, geometry or mapping drift. Source-locked historical ST inputs and Engine artifacts are not changed; active F2/F4/G0 Catalog digest bindings reflect only the additive manifest, with corresponding hosted route verification required.
