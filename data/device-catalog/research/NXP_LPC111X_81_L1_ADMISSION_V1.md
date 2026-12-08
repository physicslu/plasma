# NXP LPC111x: 81 exact L1 programming candidates

Bounded ADR-0002 Catalog admission, independent of S12G. All 81 distinct exact Active ordering codes and 12NCs are absent from main `c26b325bebf705c17476c6cb1d9c4128d8c03a62`. Counts: LPC1110 2, LPC1111 12, LPC1112 20, LPC1113 13, LPC1114 27, LPC1115 7.

The [81-row evidence packet](nxp-lpc111x-81-l1-source-review-v1.json) pairs each exact NXP material with its ordering base, internal Program Flash, NXP Part IDs and fixed-driver case. It records checksums of the reviewed NXP [LPC1100 Package/Quality](https://www.nxp.com/products/LPC1100?tab=Package_Quality_Tab), [LPC111X datasheet](https://www.nxp.com/docs/en/data-sheet/LPC111X.pdf) (§4.1), UM10398 Rev. 12.4 (tables 370/371, 387, 400), and OpenOCD source files. The [canonical CSV](nxp-lpc111x-81-commercial-l1-v1.csv) is bound by the Canonical Catalog manifest.

Programming method: pinned Unified OpenOCD `5088db4c9154ca833c6d558381074b33672e127a`, `lpc11xx.cfg` → `lpc1xxx.cfg` → SWD → `lpc2000 auto` Part ID probe → LPC1100 NXP ROM IAP. This cohort uses 4 KiB sectors within 4–64 KiB on-chip Program Flash. The driver and identification cases, not just the presence of a CFG, establish the candidate route.

Proposed effect versus this base: NXP exclusive L0/L1/L2/L3 101/426/0/0 → 101/507/0/0; General Selector +81; Job Picker +0. No new provider implementation, runtime behavior, Engine build, or hardware verification. L2 must separately verify execution on the authorized platform and hardware. Historical evidence is preserved; only current inputs with global manifest bindings require receipt refresh if not removed by the independent Catalog decoupling.
