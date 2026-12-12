# NXP MCX A185/A186 exact L1 source review

This batch adds a separately evidenced official programming route for eight existing Canonical NXP L0 identities. It does not admit new order codes or alter the previous 111 MCX A decisions. L1 is research-only, not PLASMA or OpenOCD qualification, job selection, or permission to execute.

| Exact order | NXP material number | Package | Nominal on-chip Flash |
| --- | --- | --- | --- |
| [MCXA185VLH](https://www.nxp.com/part/MCXA185VLH) | 935465654557 | LQFP64 | 512 KiB |
| [MCXA185VLL](https://www.nxp.com/part/MCXA185VLL) | 935465595557 | LQFP100 | 512 KiB |
| [MCXA185VLQ](https://www.nxp.com/part/MCXA185VLQ) | 935465577557 | LQFP144 | 512 KiB |
| [MCXA185VPN](https://www.nxp.com/part/MCXA185VPN) | 935465797557 | WFBGA169 | 512 KiB |
| [MCXA186VLH](https://www.nxp.com/part/MCXA186VLH) | 935465651557 | LQFP64 | 1024 KiB |
| [MCXA186VLL](https://www.nxp.com/part/MCXA186VLL) | 935465596557 | LQFP100 | 1024 KiB |
| [MCXA186VLQ](https://www.nxp.com/part/MCXA186VLQ) | 935465582557 | LQFP144 | 1024 KiB |
| [MCXA186VPN](https://www.nxp.com/part/MCXA186VPN) | 935465796557 | WFBGA169 | 1024 KiB |

- [NXP Package/Quality](https://www.nxp.com/products/MCX-A18?tab=Package_Quality_Tab) maps each exact order to its material and package; [ordering table](https://www.nxp.com/docs/en/data-sheet/MCXAP144M240F61.pdf#page=5) confirms on-chip Flash. These are nominal device capacities, not claimed safe application ranges.
- [NXP MCXAP144M240F61RM Rev. 2, 2025-11-17](https://www.nxp.com/docs/en/reference-manual/MCXAP144M240F61RM.pdf) names all eight exact orders on p. 1. Section 20.5 documents ROM entry into the on-chip IFR0 extended bootloader and non-secure image loading to internal Flash; §20.5.2 lists LPUART ISP; §§20.5.8.3/20.5.8.5 specify region erase and Flash write. Original 2,174-page PDF SHA-256: `41014b90b7aeda8015b703c4ec3c860b8c3cf47982af0cb3f6c33bc50b33888f`.
- [NXP Secure Provisioning Tool 26.03 release notes](https://mcuxpresso.nxp.com/secure/26.03/release_notes.html#version-26-03-march-2026) separately name A185/186. This is supporting context, not a claim that the earlier generic MCX A workflow covers A18. The admitted route is NXP LPUART ISP for ordinary internal application Flash. No protected or configuration Flash, security changes, external Flash, or runtime capability is admitted.
