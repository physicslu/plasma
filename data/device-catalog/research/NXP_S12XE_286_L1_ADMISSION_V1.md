# NXP S12XE: 286 exact L1 programming candidates

Gate 1 scope: first ranked NXP family by source-reviewed exact quantity, one Catalog-only PR. No merge, deploy, engine rebuild, CBO, or target operation. No change to the pinned Engine source/artifacts or to prior programming/physical qualification. S12XE is an **independent PEmicro PROG12Z / BDM** candidate, not an OpenOCD mapping and not executable in PLASMA.

## Admission corpus and evidence

- NXP [S12XE Package/Quality](https://www.nxp.com/products/S12XE?tab=Package_Quality_Tab) Active exact ordering codes, unique 12NC, package/material links. Retained HTML SHA-256 `dc6ace6183c037805c1e974c5f6b788fc9ce77d267307bd54b5fba4c6e3a4a5c`.
- NXP [S12XE Family Reference Manual](https://www.nxp.com/docs/en/data-sheet/MC9S12XEP100RMV1.pdf) Tables 1-4/1-5 and P-Flash mapping, retained PDF SHA-256 `db6a225079be78de35a4d68b078eac5fe75eb21159e756f4ce61d9bc7ebcfde4`.
- PEmicro [PROG12Z S12 programming algorithm list](https://www.pemicro.com/downloads/flash_algorithm/FlashAlgorithms_Internal_FREESCALE_12P.cfm), retained HTML SHA-256 `41aa6416fffaacefdfda2dd190b4dbc85922fe890e1af86d83017d3b9301e45e`. The publisher's algorithm names and versions are bound to the 11 reviewed bases in `nxp_s12xe_route_evidence.py`; the digest binds the published listing, not a binary we ran. Scope is normal on-chip P-Flash only, not EEPROM, external Flash or protected regions.
- The [canonical CSV](nxp-s12xe-286-commercial-l1-v1.csv) binds each exact to 12NC, active manufacturer material, package, base and Program Flash size. New canonical source is manifest-bound by row count, Git blob and SHA-256. There is no placeholder CFG or executable provider implementation.
- Family counts: 9S12XET256 59, 9S12XEQ512 55, 9S12XEQ384 43, 9S12XEG128 38, 9S12XEP100 26, 9S12XEG384 24, 9S12XET512 16, 9S12XEP768 10, 9S12XEG256 8, 9S12XEA128 4, 9S12XES384 3.

## Acceptance

NXP on main before this change: exclusive L0/L1/L2/L3 101/140/0/0. The PR adds 286 new identities and projects 101/426/0/0; no existing S12XE rows were promoted. All 286 are selector-visible `PROGRAMMING_CANDIDATE`, with `job_selectable=false` and no execution authorization. The source-locked cohort must reject membership, mapping or identity changes.

The existing Catalog CI covers the SQLite selector projection and negative binding checks. Global catalog digest bindings in the active STM32F2/F4/G0 packets are refreshed for the additive Catalog manifest only; their family evidence and Engine records remain unchanged. Historical ST evidence receipts are not rewritten.

<!-- CIDA-C isolated hosted scope benchmark: documentation-only Family delta;
     accepted identity, route evidence and qualification bytes remain unchanged.
     This marker is not a new admission or a production source change. -->
