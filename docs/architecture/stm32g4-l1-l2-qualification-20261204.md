# STM32G4 L1 → L2 source-only qualification — 2026-12-04

273 exact ICPNs: B1 66 (G431/G441), B2 50 (G491/G4A1), B3 80 (G473/G474/G483/G484 512 KiB), B4 77 (G473/G474 128/256 KiB). Reuse the pinned Unified Engine and stm32l4x driver. Three programming profiles, eight memory geometries. DEV_ID 0x468/0x469 limited to REV_ID 0x2001; 0x479 limited to 0x1000. Unreviewed silicon revisions excluded.

72 official XML blobs observed; G483PEI6 corrected to UFBGA121. G491RCY6TR uses exact RC product evidence and DS13122 Rev4 WLCSP64 pin table C3/C4, no substituted XML. RM0440 Rev8 indexed text, ES0431/ES0430 Rev10 indexed text (cached visual Rev9), ES0523 Rev7; raw PDF hashes not attested. RM0440 Rev9 full text not attested. No claim of full revision coverage.

Cat2/4 fixed 2 KiB pages; Cat3 DBANK 0 single 4 KiB, DBANK 1 dual 2 KiB with fixed bank 2 at 0x08040000 and gaps on reduced capacity. No bank swap or option changes; exact raw capacity and protection checks required before any future execution. SWD, stable 2.7–3.6 V conservative scope, exclusive SRAM1 16 KiB; cache/SRAM/ECC errata constraints in packet. Existing Product Projection and SQLite validate exact bank extent. Source-only; no runtime or HIL attestation.

Gate 1 implementation staged in Draft PR #1651; exact-head CI required before Gate 2. No Engine rebuild, merge, deploy or hardware.
