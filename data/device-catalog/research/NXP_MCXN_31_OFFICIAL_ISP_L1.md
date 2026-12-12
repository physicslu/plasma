# NXP MCX N: 31 exact L1 ROM ISP candidates

Engineering class: existing NXP MCX Family, L1 route-evidence admission only. This batch changes no Canonical identity, programming algorithm, engine, hardware qualification, executable route, actual authorization, or L2/L3. It uses the existing official-route registry, not the unmerged #1145 PoC. MCX A (including #1756), E, and K32L2 are independent.

- [NXP SEC 26.09 processor list](https://mcuxpresso.nxp.com/secure/26.09/release_notes.html#supported-processors) explicitly supports the N23x, N24x, N52x, N53x, N54x and N94x groups. Archived HTML SHA-256 `56144fb88f4dbb8641b95b603e8b1edf9666b10742cad26891f62f2fe5949ed4`.
- [NXP SEC 26.09 device workflow](https://mcuxpresso.nxp.com/secure/26.09/06_processor_specific_workflow.html#mcx-n23x-n24x-n52x-n53x-n54x-n94x-device-workflow) demonstrates the ordinary internal-Flash image flow via ROM ISP and UART. Archived HTML SHA-256 `a1f2b53d9ae7829ef4995754d9980ff25352dc16c2de0acbf8595fe9e63a359a`.
- [AN14460 Rev. 2.0](https://www.nxp.com/docs/en/application-note/AN14460.pdf) independently documents the N-family ROM ISP internal-Flash method with the MCXN947 board example (not physical PLASMA evidence, and not the sole source for 31 applicability). Archived PDF SHA-256 `f0a4c0fac22eece77a0621d8b17790841a2612a13c8e54058ddf15b4c8c71224`.
- Part/12NC/package: OEM [N23x Package/Quality](https://www.nxp.com/products/MCX-N23X?tab=Package_Quality_Tab) and [N24/52/53/54/94 Package/Quality](https://www.nxp.com/products/MCX-N94-N54-N53-N52-N24?tab=Package_Quality_Tab). The order suffix after the package is not the separate processor-family T variant. Other packing codes, obsolete VNLT items and new identities are outside this batch.
- Applicability to each exact order uses the frozen Canonical NXP exact-page evidence and [existing 31-row datasheet/ordering lock](nxp-31-mcxn-operating-rails-official-source-v26.csv). Scope only ordinary internal application Flash in an eligible normal ISP lifecycle, no protected or configuration Flash, fuses, security changes, external Flash, or claim of an OpenOCD/PLASMA runtime.

| Exact order | Material number | Package | On-chip Flash KiB | Family | Exact datasheet ordering source |
| --- | --- | --- | --- | --- | --- |
| [MCXN235VDFT](https://www.nxp.com/part/MCXN235VDFT) | 935463513557 | VFBGA184 | 512 | MCXN23x | [MCXN23x](https://www.nxp.com/docs/en/data-sheet/MCXN23x.pdf) |
| [MCXN235VKLT](https://www.nxp.com/part/MCXN235VKLT) | 935464728557 | HLQFP100 | 512 | MCXN23x | [MCXN23x](https://www.nxp.com/docs/en/data-sheet/MCXN23x.pdf) |
| [MCXN235VPBT](https://www.nxp.com/part/MCXN235VPBT) | 935465027557 | HDQFP172 | 512 | MCXN23x | [MCXN23x](https://www.nxp.com/docs/en/data-sheet/MCXN23x.pdf) |
| [MCXN236VDFT](https://www.nxp.com/part/MCXN236VDFT) | 935463512557 | VFBGA184 | 1024 | MCXN23x | [MCXN23x](https://www.nxp.com/docs/en/data-sheet/MCXN23x.pdf) |
| [MCXN236VKLT](https://www.nxp.com/part/MCXN236VKLT) | 935464706557 | HLQFP100 | 1024 | MCXN23x | [MCXN23x](https://www.nxp.com/docs/en/data-sheet/MCXN23x.pdf) |
| [MCXN236VPBT](https://www.nxp.com/part/MCXN236VPBT) | 935465026557 | HDQFP172 | 1024 | MCXN23x | [MCXN23x](https://www.nxp.com/docs/en/data-sheet/MCXN23x.pdf) |
| [MCXN247VDFT](https://www.nxp.com/part/MCXN247VDFT) | 935466052557 | VFBGA184 | 2048 | MCXN24x | [MCXNP184M150F70](https://www.nxp.com/docs/en/data-sheet/MCXNP184M150F70.pdf) |
| [MCXN247VKLT](https://www.nxp.com/part/MCXN247VKLT) | 935466092557 | HLQFP100 | 2048 | MCXN24x | [MCXNP184M150F70](https://www.nxp.com/docs/en/data-sheet/MCXNP184M150F70.pdf) |
| [MCXN247VPBT](https://www.nxp.com/part/MCXN247VPBT) | 935466116557 | HDQFP172 | 2048 | MCXN24x | [MCXNP184M150F70](https://www.nxp.com/docs/en/data-sheet/MCXNP184M150F70.pdf) |
| [MCXN526VDFT](https://www.nxp.com/part/MCXN526VDFT) | 935466051557 | VFBGA184 | 1024 | MCXN52x | [MCXNP184M150F70](https://www.nxp.com/docs/en/data-sheet/MCXNP184M150F70.pdf) |
| [MCXN526VKLT](https://www.nxp.com/part/MCXN526VKLT) | 935466094557 | HLQFP100 | 1024 | MCXN52x | [MCXNP184M150F70](https://www.nxp.com/docs/en/data-sheet/MCXNP184M150F70.pdf) |
| [MCXN527VDFT](https://www.nxp.com/part/MCXN527VDFT) | 935466049557 | VFBGA184 | 2048 | MCXN52x | [MCXNP184M150F70](https://www.nxp.com/docs/en/data-sheet/MCXNP184M150F70.pdf) |
| [MCXN527VKLT](https://www.nxp.com/part/MCXN527VKLT) | 935466093557 | HLQFP100 | 2048 | MCXN52x | [MCXNP184M150F70](https://www.nxp.com/docs/en/data-sheet/MCXNP184M150F70.pdf) |
| [MCXN536VDFT](https://www.nxp.com/part/MCXN536VDFT) | 935466048557 | VFBGA184 | 1024 | MCXN53x | [MCXNP184M150F70](https://www.nxp.com/docs/en/data-sheet/MCXNP184M150F70.pdf) |
| [MCXN536VKLT](https://www.nxp.com/part/MCXN536VKLT) | 935466089557 | HLQFP100 | 1024 | MCXN53x | [MCXNP184M150F70](https://www.nxp.com/docs/en/data-sheet/MCXNP184M150F70.pdf) |
| [MCXN536VPBT](https://www.nxp.com/part/MCXN536VPBT) | 935466115557 | HDQFP172 | 1024 | MCXN53x | [MCXNP184M150F70](https://www.nxp.com/docs/en/data-sheet/MCXNP184M150F70.pdf) |
| [MCXN537VDFT](https://www.nxp.com/part/MCXN537VDFT) | 935466041557 | VFBGA184 | 2048 | MCXN53x | [MCXNP184M150F70](https://www.nxp.com/docs/en/data-sheet/MCXNP184M150F70.pdf) |
| [MCXN537VKLT](https://www.nxp.com/part/MCXN537VKLT) | 935466087557 | HLQFP100 | 2048 | MCXN53x | [MCXNP184M150F70](https://www.nxp.com/docs/en/data-sheet/MCXNP184M150F70.pdf) |
| [MCXN537VPBT](https://www.nxp.com/part/MCXN537VPBT) | 935466112557 | HDQFP172 | 2048 | MCXN53x | [MCXNP184M150F70](https://www.nxp.com/docs/en/data-sheet/MCXNP184M150F70.pdf) |
| [MCXN546VDFT](https://www.nxp.com/part/MCXN546VDFT) | 935461489557 | VFBGA184 | 1024 | MCXN54x | [MCXNP184M150F70](https://www.nxp.com/docs/en/data-sheet/MCXNP184M150F70.pdf) |
| [MCXN546VKLT](https://www.nxp.com/part/MCXN546VKLT) | 935464818557 | HLQFP100 | 1024 | MCXN54x | [MCXNP184M150F70](https://www.nxp.com/docs/en/data-sheet/MCXNP184M150F70.pdf) |
| [MCXN546VPBT](https://www.nxp.com/part/MCXN546VPBT) | 935464659557 | HDQFP172 | 1024 | MCXN54x | [MCXNP184M150F70](https://www.nxp.com/docs/en/data-sheet/MCXNP184M150F70.pdf) |
| [MCXN547VDFT](https://www.nxp.com/part/MCXN547VDFT) | 935461491557 | VFBGA184 | 2048 | MCXN54x | [MCXNP184M150F70](https://www.nxp.com/docs/en/data-sheet/MCXNP184M150F70.pdf) |
| [MCXN547VKLT](https://www.nxp.com/part/MCXN547VKLT) | 935464816557 | HLQFP100 | 2048 | MCXN54x | [MCXNP184M150F70](https://www.nxp.com/docs/en/data-sheet/MCXNP184M150F70.pdf) |
| [MCXN547VPBT](https://www.nxp.com/part/MCXN547VPBT) | 935464658557 | HDQFP172 | 2048 | MCXN54x | [MCXNP184M150F70](https://www.nxp.com/docs/en/data-sheet/MCXNP184M150F70.pdf) |
| [MCXN946VDFT](https://www.nxp.com/part/MCXN946VDFT) | 935461492557 | VFBGA184 | 1024 | MCXN94x | [MCXNP184M150F70](https://www.nxp.com/docs/en/data-sheet/MCXNP184M150F70.pdf) |
| [MCXN946VKLT](https://www.nxp.com/part/MCXN946VKLT) | 935464817557 | HLQFP100 | 1024 | MCXN94x | [MCXNP184M150F70](https://www.nxp.com/docs/en/data-sheet/MCXNP184M150F70.pdf) |
| [MCXN946VPBT](https://www.nxp.com/part/MCXN946VPBT) | 935464657557 | HDQFP172 | 1024 | MCXN94x | [MCXNP184M150F70](https://www.nxp.com/docs/en/data-sheet/MCXNP184M150F70.pdf) |
| [MCXN947VDFT](https://www.nxp.com/part/MCXN947VDFT) | 935461493557 | VFBGA184 | 2048 | MCXN94x | [MCXNP184M150F70](https://www.nxp.com/docs/en/data-sheet/MCXNP184M150F70.pdf) |
| [MCXN947VKLT](https://www.nxp.com/part/MCXN947VKLT) | 935464813557 | HLQFP100 | 2048 | MCXN94x | [MCXNP184M150F70](https://www.nxp.com/docs/en/data-sheet/MCXNP184M150F70.pdf) |
| [MCXN947VPBT](https://www.nxp.com/part/MCXN947VPBT) | 935464656557 | HDQFP172 | 2048 | MCXN94x | [MCXNP184M150F70](https://www.nxp.com/docs/en/data-sheet/MCXNP184M150F70.pdf) |
