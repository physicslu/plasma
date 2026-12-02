# STM32G0 Exact ICPN L1 → L2 software qualification (2026-12-02)

**Scope:** Four owner-approved batches, 406 production-admitted exact STM32G0 ICPNs. This is a Host-only, source-reviewed qualification against the pinned Unified `plasma-openocd` Engine. It does not attest a physical PPU, DUT, voltage, installed Runtime, or L3 readiness.

## Baseline and result

The Production Manifest `data/device-catalog/production/icpn-v1-manifest.json` pins 406 STM32G0 rows from `stm32g0-commercial-icpn.csv`. The Canonical Catalog and `ProgrammingQualificationRegistry` represented all 406 as L1 before this delta. Existing `stm32g0-device-basic-v1.json` was reused; manufacturer discovery was not repeated. Accepted F0 #1600/#1602 packets, profile format, source-lock format, and qualification loader form the implementation baseline.

| Series | Before L1 | Before L2 | After L1 | After L2 |
|---|---:|---:|---:|---:|
| STM32G030 | 12 | 0 | 0 | 12 |
| STM32G031 | 75 | 0 | 0 | 75 |
| STM32G041 | 15 | 0 | 0 | 15 |
| STM32G050 | 8 | 0 | 0 | 8 |
| STM32G051 | 39 | 0 | 0 | 39 |
| STM32G061 | 15 | 0 | 0 | 15 |
| STM32G070 | 6 | 0 | 0 | 6 |
| STM32G071 | 65 | 0 | 0 | 65 |
| STM32G081 | 16 | 0 | 0 | 16 |
| STM32G0B0 | 7 | 0 | 0 | 7 |
| STM32G0B1 | 114 | 0 | 77 | 37 |
| STM32G0C1 | 34 | 0 | 21 | 13 |
| **Total** | **406** | **0** | **98** | **308** |

The 308 promoted Exact ICPNs are enumerated in `release/openocd-qualification/plasma-openocd-5088-stm32g0-20261202-v1.json` under `records`. Its `blocked_candidates` lists the 98 retained L1 Exact ICPNs and their individual blocker. Eight Programming Profiles cover eight silicon/electrical classes and six Memory Geometry Profiles cover the six sizes; each exact row binds to one of each. No per-ICPN Profile was created.

## Sources and review

The qualification packet records official document URL, exact PDF revision and SHA-256, applicability, reviewed sections, series-specific PA13/PA14 SWD pins, silicon REV_IDs, and per-ICPN ordering reference. The document set is [RM0444 Rev 6](https://www.st.com/resource/en/reference_manual/rm0444-stm32g0x1-advanced-armbased-32bit-mcus-stmicroelectronics.pdf), [RM0454 Rev 5](https://www.st.com/resource/en/reference_manual/rm0454-stm32g0x0-advanced-armbased-32bit-mcus-stmicroelectronics.pdf), one current datasheet and one current errata per Series (26 PDFs total). The PDFs were downloaded from ST and their bytes, printed revision and SHA-256 checked during this qualification; PDF bytes are not committed. Exact order codes remain anchored to the existing manufacturer-backed Canonical Catalog. The lock also pins `tcl/target/stm32g0x.cfg`, `src/flash/nor/stm32l4x.c` and its header at upstream commit `5088db4c9154ca833c6d558381074b33672e127a`, plus the repository's x86_64 Engine ID and artifact SHA-256.

The target CFG selects SWD, Cortex-M0+ and the `stm32l4x` bank at `0x08000000`; a successful `noinit` parse only demonstrates configuration syntax. The driver reads `DBGMCU_IDCODE` at `0x40015800`, FLASH_SIZE at `0x1FFF75E0`, and OPTR; it supports 2 KiB page erase and 64-bit double-word program. Main Flash read uses the default target memory path; verify compares readback. An invalid Flash-size read causes a **family-maximum fallback**, so an exact-capacity precondition must reject that outcome. The Profile also requires RDP Level 0, unprotected pages, matching SWD supply, and erase before program. The current errata describe a failure when writing an all-zero double-word over a location previously programmed with all ones; the erased state is distinct. Mass erase, option-byte changes, OTP programming, security mutation, and readout unlock are outside the supported operation set.

RM0444 fixes the Bank organization of STM32G0B1/G0C1 128 KiB to single Bank and 512 KiB to dual Bank, regardless of DUAL_BANK. The pinned driver instead splits solely on OPTR.DUAL_BANK for all `0x467` parts. Therefore 39 G0B1 128 KiB, 38 G0B1 512 KiB and 21 G0C1 512 KiB candidates remain L1; the approved scope excludes an Engine or Driver change. For 256 KiB G0B1/G0C1, RM0444 and the driver agree that DUAL_BANK selects single versus dual. Dual Bank has 64 pages per Bank. The source-reviewed software method requires `nSWAP_BANK=1` for erase address mapping, because the driver chooses BKER from the logical address half and does not account for swapped Banks. RM0454 permits STM32G0B0 512 KiB single or dual Bank under DUAL_BANK, matching the driver's branch; the dual layout has 128 pages per Bank. A Profile constraint is not an installed Runtime check and does not authorize a Job.

## Verification boundary

The checked software outcome consists of source/document hash validation, pinned Engine artifact and CFG hash, `remote_bitbang` + `noinit` parse, an expected dummy/JTAG transport rejection, profile/geometry/Exact ICPN validation, negative admission checks, and isolated engineering SQLite Import → Stage → Publish → Rollback. No connected-target Probe, Erase, Program, Read, Verify, HIL, or deployment was run. Existing L2/L3 records and L3 evidence must remain unchanged.
