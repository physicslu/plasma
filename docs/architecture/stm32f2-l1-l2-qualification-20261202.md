# STM32F2 source qualification research (2026-12-02)

Gate 1 owner-approved: ChatGPT Direct, host-only; baseline `62f535471b12aada4f3ce0f1239a4d1c91cb1ca7`. Historical research baseline: all 105 were L1. The continuation below records source-locked candidate evidence on Draft PR #1617; qualification provider admission and exact-HEAD CI remain pending.

## Observed source evidence

- [DS6329 Rev 18](https://www.st.com/resource/en/datasheet/stm32f205rg.pdf): Table 8, p.53; ordering section p.167. Original byte receipt recorded in the continuation below.
- [DS6697 / DocID17050 Rev 13](https://www.st.com/resource/en/datasheet/stm32f217ig.pdf): Table 7, pp.53–54; ordering section p.167. Original byte receipt recorded in the continuation below.
- [PM0059 Rev 5](https://www.st.com/resource/en/programming_manual/pm0059-stm32f205215-stm32f207217-flash-programming-manual-stmicroelectronics.pdf): Table 2 p.7, Table 4 p.12, section 2.5.4. Original byte receipt recorded in the continuation below.
- [ES0005 Rev 12](https://www.st.com/resource/en/errata_sheet/es0005-stm32f205207xx-and-stm32f215217xx-device-limitations-stmicroelectronics.pdf): Table 1/2 p.1; 2.1.5 JTAG limitation. Original byte receipt recorded in the continuation below.
- [PM0056 Rev 7](https://www.st.com/resource/en/programming_manual/pm0056-stm32f10xxx20xxx21xxxl1xxxx-cortexm3-programming-manual-stmicroelectronics.pdf): cover; Cortex-M3 scope. Original byte receipt recorded in the continuation below.
- [RM0033 Rev 10](https://www.st.com/resource/en/reference_manual/rm0033-stm32f205xx-stm32f2x5xx-and-stm32f207xx-stm32f21xxx-advanced-armbased-32bit-mcus-stmicroelectronics.pdf): p.1307: DEV_ID 0x411 and REV_ID. Original byte receipt recorded in the continuation below.

Historical acquisition failure resolved by the Hosted CI receipts below; RM0033 downloaded cover confirms Rev 10.

## Inventory

Canonical `data/device-catalog/research/stm32f2-commercial-icpn.csv` Git blob `528072232c498d1599c89c84b487f27718423e08`: F205 47, F207 33, F215 12, F217 13; 105 unique, 38 base devices. ES0005 Rev 12 Table 2 includes those base devices. The exact commercial identity authority stays in the canonical catalogue.

| Package | PA13 SWDIO | PA14 SWCLK |
| --- | --- | --- |
| LQFP/64 | 46 | 49 |
| LQFP/100 | 72 | 76 |
| LQFP/144 | 105 | 109 |
| LQFP/176 | 124 | 137 |
| UFBGA/176 | A15 | A14 |
| WLCSP/66 | B2 | A1 |

## Pinned Provider delta

Unified OpenOCD `5088db4c9154ca833c6d558381074b33672e127a`, target `tcl/target/stm32f2x.cfg` Git blob `09625bf3e113334b303776cc8b575ee54d4fac0a`. The same `stm32f2x.c` driver and halfword block loader were reviewed in #1610; F2 DEV_ID 0x411, maximum 1024 KiB, no extra bank options, SWD expected DPIDR 0x2ba01477, default adapter speed 1000 kHz, RAM work area 64 KiB. Require exact capacity at 0x1FFF7A22; reject invalid read or fallback override as qualification authority. Main Flash only, no OTP/option writes, mass erase, RDP changes or physical programming. PM0059 table 4 lists PSIZE by voltage; confirm conservative operating range and retention/erase conditions against actual locked docs before admitting. Do not copy F4 PCROP assumptions to F2.

| KiB | Exact ICPNs | Candidate single-bank sectors |
| ---: | ---: | ---: |
| 128 | 5 | 5 |
| 256 | 20 | 6 |
| 512 | 31 | 8 |
| 768 | 11 | 10 |
| 1024 | 38 | 12 |

Candidate layout: four 16 KiB, one 64 KiB, remaining 128 KiB sectors truncated at exact size. 768 KiB is the only new layout. Reuse #1610 sector representation and product projection, but retain separate F2 source provenance; 1 MiB F4 dual-bank variant is not applicable.

## Exact review queue

| ICPN | Base device | Package | KiB | SWDIO | SWCLK | Admission |
| --- | --- | --- | ---: | --- | --- | --- |
| STM32F205RBT6 | STM32F205RB | LQFP/64 | 128 | 46 | 49 | L1 |
| STM32F205RBT6TR | STM32F205RB | LQFP/64 | 128 | 46 | 49 | L1 |
| STM32F205RBT7 | STM32F205RB | LQFP/64 | 128 | 46 | 49 | L1 |
| STM32F205RCT6 | STM32F205RC | LQFP/64 | 256 | 46 | 49 | L1 |
| STM32F205RCT6TR | STM32F205RC | LQFP/64 | 256 | 46 | 49 | L1 |
| STM32F205RCT7 | STM32F205RC | LQFP/64 | 256 | 46 | 49 | L1 |
| STM32F205RCT7TR | STM32F205RC | LQFP/64 | 256 | 46 | 49 | L1 |
| STM32F205RET6 | STM32F205RE | LQFP/64 | 512 | 46 | 49 | L1 |
| STM32F205RET6TR | STM32F205RE | LQFP/64 | 512 | 46 | 49 | L1 |
| STM32F205RET7 | STM32F205RE | LQFP/64 | 512 | 46 | 49 | L1 |
| STM32F205RET7TR | STM32F205RE | LQFP/64 | 512 | 46 | 49 | L1 |
| STM32F205REY6TR | STM32F205RE | WLCSP/66 | 512 | B2 | A1 | L1 |
| STM32F205RFT6 | STM32F205RF | LQFP/64 | 768 | 46 | 49 | L1 |
| STM32F205RFT6TR | STM32F205RF | LQFP/64 | 768 | 46 | 49 | L1 |
| STM32F205RGT6 | STM32F205RG | LQFP/64 | 1024 | 46 | 49 | L1 |
| STM32F205RGT6TR | STM32F205RG | LQFP/64 | 1024 | 46 | 49 | L1 |
| STM32F205RGT7 | STM32F205RG | LQFP/64 | 1024 | 46 | 49 | L1 |
| STM32F205RGY6TR | STM32F205RG | WLCSP/66 | 1024 | B2 | A1 | L1 |
| STM32F205VBT6 | STM32F205VB | LQFP/100 | 128 | 72 | 76 | L1 |
| STM32F205VBT6TR | STM32F205VB | LQFP/100 | 128 | 72 | 76 | L1 |
| STM32F205VCT6 | STM32F205VC | LQFP/100 | 256 | 72 | 76 | L1 |
| STM32F205VCT6TR | STM32F205VC | LQFP/100 | 256 | 72 | 76 | L1 |
| STM32F205VCT7 | STM32F205VC | LQFP/100 | 256 | 72 | 76 | L1 |
| STM32F205VCT7TR | STM32F205VC | LQFP/100 | 256 | 72 | 76 | L1 |
| STM32F205VET6 | STM32F205VE | LQFP/100 | 512 | 72 | 76 | L1 |
| STM32F205VET6TR | STM32F205VE | LQFP/100 | 512 | 72 | 76 | L1 |
| STM32F205VET7 | STM32F205VE | LQFP/100 | 512 | 72 | 76 | L1 |
| STM32F205VET7TR | STM32F205VE | LQFP/100 | 512 | 72 | 76 | L1 |
| STM32F205VFT6 | STM32F205VF | LQFP/100 | 768 | 72 | 76 | L1 |
| STM32F205VFT6TR | STM32F205VF | LQFP/100 | 768 | 72 | 76 | L1 |
| STM32F205VGT6 | STM32F205VG | LQFP/100 | 1024 | 72 | 76 | L1 |
| STM32F205VGT6TR | STM32F205VG | LQFP/100 | 1024 | 72 | 76 | L1 |
| STM32F205VGT7 | STM32F205VG | LQFP/100 | 1024 | 72 | 76 | L1 |
| STM32F205VGT7TR | STM32F205VG | LQFP/100 | 1024 | 72 | 76 | L1 |
| STM32F205ZCT6 | STM32F205ZC | LQFP/144 | 256 | 105 | 109 | L1 |
| STM32F205ZCT6TR | STM32F205ZC | LQFP/144 | 256 | 105 | 109 | L1 |
| STM32F205ZCT7 | STM32F205ZC | LQFP/144 | 256 | 105 | 109 | L1 |
| STM32F205ZCT7TR | STM32F205ZC | LQFP/144 | 256 | 105 | 109 | L1 |
| STM32F205ZET6 | STM32F205ZE | LQFP/144 | 512 | 105 | 109 | L1 |
| STM32F205ZET6TR | STM32F205ZE | LQFP/144 | 512 | 105 | 109 | L1 |
| STM32F205ZET7 | STM32F205ZE | LQFP/144 | 512 | 105 | 109 | L1 |
| STM32F205ZET7TR | STM32F205ZE | LQFP/144 | 512 | 105 | 109 | L1 |
| STM32F205ZFT6 | STM32F205ZF | LQFP/144 | 768 | 105 | 109 | L1 |
| STM32F205ZGT6 | STM32F205ZG | LQFP/144 | 1024 | 105 | 109 | L1 |
| STM32F205ZGT6TR | STM32F205ZG | LQFP/144 | 1024 | 105 | 109 | L1 |
| STM32F205ZGT7 | STM32F205ZG | LQFP/144 | 1024 | 105 | 109 | L1 |
| STM32F205ZGT7TR | STM32F205ZG | LQFP/144 | 1024 | 105 | 109 | L1 |
| STM32F207ICH6 | STM32F207IC | UFBGA/176 | 256 | A15 | A14 | L1 |
| STM32F207ICT6 | STM32F207IC | LQFP/176 | 256 | 124 | 137 | L1 |
| STM32F207IEH6 | STM32F207IE | UFBGA/176 | 512 | A15 | A14 | L1 |
| STM32F207IEH6TR | STM32F207IE | UFBGA/176 | 512 | A15 | A14 | L1 |
| STM32F207IET6 | STM32F207IE | LQFP/176 | 512 | 124 | 137 | L1 |
| STM32F207IFH6 | STM32F207IF | UFBGA/176 | 768 | A15 | A14 | L1 |
| STM32F207IFH6TR | STM32F207IF | UFBGA/176 | 768 | A15 | A14 | L1 |
| STM32F207IFT6 | STM32F207IF | LQFP/176 | 768 | 124 | 137 | L1 |
| STM32F207IGH6 | STM32F207IG | UFBGA/176 | 1024 | A15 | A14 | L1 |
| STM32F207IGH6TR | STM32F207IG | UFBGA/176 | 1024 | A15 | A14 | L1 |
| STM32F207IGH7 | STM32F207IG | UFBGA/176 | 1024 | A15 | A14 | L1 |
| STM32F207IGT6 | STM32F207IG | LQFP/176 | 1024 | 124 | 137 | L1 |
| STM32F207IGT6TR | STM32F207IG | LQFP/176 | 1024 | 124 | 137 | L1 |
| STM32F207IGT7 | STM32F207IG | LQFP/176 | 1024 | 124 | 137 | L1 |
| STM32F207VCT6 | STM32F207VC | LQFP/100 | 256 | 72 | 76 | L1 |
| STM32F207VCT6TR | STM32F207VC | LQFP/100 | 256 | 72 | 76 | L1 |
| STM32F207VCT7 | STM32F207VC | LQFP/100 | 256 | 72 | 76 | L1 |
| STM32F207VET6 | STM32F207VE | LQFP/100 | 512 | 72 | 76 | L1 |
| STM32F207VET6TR | STM32F207VE | LQFP/100 | 512 | 72 | 76 | L1 |
| STM32F207VFT6 | STM32F207VF | LQFP/100 | 768 | 72 | 76 | L1 |
| STM32F207VFT6TR | STM32F207VF | LQFP/100 | 768 | 72 | 76 | L1 |
| STM32F207VGT6 | STM32F207VG | LQFP/100 | 1024 | 72 | 76 | L1 |
| STM32F207VGT6TR | STM32F207VG | LQFP/100 | 1024 | 72 | 76 | L1 |
| STM32F207VGT7 | STM32F207VG | LQFP/100 | 1024 | 72 | 76 | L1 |
| STM32F207ZCT6 | STM32F207ZC | LQFP/144 | 256 | 105 | 109 | L1 |
| STM32F207ZCT7 | STM32F207ZC | LQFP/144 | 256 | 105 | 109 | L1 |
| STM32F207ZCT7TR | STM32F207ZC | LQFP/144 | 256 | 105 | 109 | L1 |
| STM32F207ZET6 | STM32F207ZE | LQFP/144 | 512 | 105 | 109 | L1 |
| STM32F207ZET6TR | STM32F207ZE | LQFP/144 | 512 | 105 | 109 | L1 |
| STM32F207ZFT6 | STM32F207ZF | LQFP/144 | 768 | 105 | 109 | L1 |
| STM32F207ZGT6 | STM32F207ZG | LQFP/144 | 1024 | 105 | 109 | L1 |
| STM32F207ZGT6TR | STM32F207ZG | LQFP/144 | 1024 | 105 | 109 | L1 |
| STM32F207ZGT7 | STM32F207ZG | LQFP/144 | 1024 | 105 | 109 | L1 |
| STM32F215RET6 | STM32F215RE | LQFP/64 | 512 | 46 | 49 | L1 |
| STM32F215RET6TR | STM32F215RE | LQFP/64 | 512 | 46 | 49 | L1 |
| STM32F215RGT6 | STM32F215RG | LQFP/64 | 1024 | 46 | 49 | L1 |
| STM32F215RGT6TR | STM32F215RG | LQFP/64 | 1024 | 46 | 49 | L1 |
| STM32F215VET6 | STM32F215VE | LQFP/100 | 512 | 72 | 76 | L1 |
| STM32F215VGT6 | STM32F215VG | LQFP/100 | 1024 | 72 | 76 | L1 |
| STM32F215VGT7 | STM32F215VG | LQFP/100 | 1024 | 72 | 76 | L1 |
| STM32F215ZET6 | STM32F215ZE | LQFP/144 | 512 | 105 | 109 | L1 |
| STM32F215ZET6TR | STM32F215ZE | LQFP/144 | 512 | 105 | 109 | L1 |
| STM32F215ZGT6 | STM32F215ZG | LQFP/144 | 1024 | 105 | 109 | L1 |
| STM32F215ZGT7 | STM32F215ZG | LQFP/144 | 1024 | 105 | 109 | L1 |
| STM32F215ZGT7TR | STM32F215ZG | LQFP/144 | 1024 | 105 | 109 | L1 |
| STM32F217IEH6 | STM32F217IE | UFBGA/176 | 512 | A15 | A14 | L1 |
| STM32F217IET6 | STM32F217IE | LQFP/176 | 512 | 124 | 137 | L1 |
| STM32F217IGH6 | STM32F217IG | UFBGA/176 | 1024 | A15 | A14 | L1 |
| STM32F217IGH6TR | STM32F217IG | UFBGA/176 | 1024 | A15 | A14 | L1 |
| STM32F217IGT6 | STM32F217IG | LQFP/176 | 1024 | 124 | 137 | L1 |
| STM32F217IGT7 | STM32F217IG | LQFP/176 | 1024 | 124 | 137 | L1 |
| STM32F217VET6 | STM32F217VE | LQFP/100 | 512 | 72 | 76 | L1 |
| STM32F217VET6TR | STM32F217VE | LQFP/100 | 512 | 72 | 76 | L1 |
| STM32F217VGT6 | STM32F217VG | LQFP/100 | 1024 | 72 | 76 | L1 |
| STM32F217VGT6TR | STM32F217VG | LQFP/100 | 1024 | 72 | 76 | L1 |
| STM32F217ZET6 | STM32F217ZE | LQFP/144 | 512 | 105 | 109 | L1 |
| STM32F217ZET7 | STM32F217ZE | LQFP/144 | 512 | 105 | 109 | L1 |
| STM32F217ZGT6 | STM32F217ZG | LQFP/144 | 1024 | 105 | 109 | L1 |

## Additional observed verification

- Exact HEAD `f87cd38a3edead5dcdaa47fdc6b589b4a187680f`: F2 noinit passed on x86_64 and ARMv7 in run 46907434188, including negative dummy transport; no Flash operation. The CFG Git blob matched the pinned source.
- PM0059 Rev 5 Table 4 shows x16 at 2.1–2.7 V, x32 at 2.7–3.6 V and x8 at 1.8–2.1 V (maximum listed parallelism). Qualification must establish the conservative halfword program and byte erase conditions against the locked documents; no external VPP.
- RM0033 Rev 10 (May 2025) is indexed at the updated official URL above. Raw bytes and revision subsequently verified in run 47002947095.

## Remaining gates within approved implementation

Acquire original PDFs, hash bytes, resolve RM0033 revision and REV_ID values, assess complete relevant errata/protection, exact ordering and capacity applicability; create F2 source lock and profiles/loader only when evidence supports them. Run existing offline pinned engine noinit acceptance on both architectures, then exact admission/SQLite/product parity regressions and full applicable CI. No deployment, hardware, runtime admission or L3.

## Continuation after PR #1612

PR #1612 merged as research-only baseline `e7b11d046de85e8c4f3765af1919543b5bf5ab52`. Owner authorized a separate Draft PR to complete F2 L2 admission, not to merge or operate hardware. Existing x86_64/ARMv7 noinit evidence is reused; no registry entry exists yet. Direct retry for ST DS6329 PDF returned curl exit 6 (DNS resolution failure); this is an executor network limitation, not an ST document validity finding. The existing bounded Hosted CI source probe is retargeted to the new branch to obtain original-byte hashes and cover evidence. No promotion is claimed until the source review and admission checks are complete. Remove the temporary probe before Gate 2.

### Hosted source acquisition diagnostic

On exact HEAD `592fb812c9c2461c3b8ed86b8771c2f66402a62f` (run 46937708380, job 143663573254), all six official PDF retrievals reached the PDF-text extraction call, which failed because `pdftotext` was absent. This is evidence of successful retrieval through the existing PDF signature and final-host checks, not a retained byte hash or reviewed revision. Separate byte receipts from cover parsing, install Poppler only if absent in the temporary hosted diagnostic, and keep the hash tied to the exact PDF inspected. All 105 remain L1 pending review and admission. Documentation, domain boundaries, and both architecture noinit jobs passed on that HEAD.

## Source-lock resolution (PR #1617)

Run 47002947095 job 143900263729, exact acquisition HEAD `24e6976e65c8b7471ee1b6c0f8e023f9925ce597`: all six PDF byte receipts and cover revisions passed; full digests recorded in `release/openocd-qualification/plasma-openocd-5088-stm32f2-20261203-v1.json` and `release/openocd-qualification/plasma-openocd-stm32f2-5088-source-lock-v1.json`. The transient network probe is removed from normal CI. The Source Lock binds the packet, one programming profile, five geometry profiles, pinned OpenOCD CFG/driver/loader, and all six document hashes.

| Source | Revision | Bytes | SHA-256 |
| --- | --- | ---: | --- |
| RM0033 | RM0033 Rev 10 | 17472784 | `2a8c7abda8eee02ef2c5228717375a5ddce8f2aa9546a3e6b2a1b66205b3282d` |
| PM0059 | DocID15687 Rev 5 | 385024 | `73cab37290a3d085d66c421f84af29b4d4d6bb629144fe05703b3717c7209637` |
| PM0056 | PM0056 Rev 7 | 2071547 | `5518dd7166f9aa0579a4d6924a780bcba0000a03107e671d7418f6769a52911a` |
| DS6329 | DS6329 Rev 18 | 2940142 | `774f5ff3acf8fdf57aaed4543da017f03576473abffe24b205a70d748752add5` |
| DS6697 | DocID17050 Rev 13 | 2827848 | `081e0a9e956467f5ad369a141a0406f830f20051841ac0398f1e929f0afd621f` |
| ES0005 | ES0005 Rev 12 | 551570 | `e74e11e81504eaed6df11c2bbeb7819ec7481cc451969732e9363ca7fbf4934a` |

Reviewed DEV_ID 0x411; REV_ID set 0x2001, 0x2003, 0x2007, 0x200F, 0x201F, 0x203F (RM0033 section 32.6.1 and ES0005 Tables 1–2). Older A/Z/B are outside this reviewed scope. PM0059 sections 2.5 and 2.8 establish sector numbering and halfword/byte operations; the two datasheet programming tables permit x16 at 2.1–3.6 V and x8 at 1.8–3.6 V. Adopt the conservative 2.4–3.6 V range, no VPP. ES0005 2.1.5 identifies SWD as the workaround for affected four-wire JTAG; 2.1.14 affects RDP2 outside this scope. Require RDP0 and unprotected sectors. The pinned loader source declares Cortex-M3 and uses Thumb halfword writes, status polling and error checks. Main Flash only, reset/halted target, no Stop/Standby, no user code or DMA, no OTP/option mutation. Actual power, revision/capacity checks and execution admission remain runtime responsibilities; no HIL or L3 claim.

105 exact candidates are represented by 1 programming profile and 5 single-bank geometries (sector counts 5/6/8/10/12). Reused schema, product projection, SQLite sector validation and pinned Engine; 768 KiB layout is new. Admission, integration and exact implementation HEAD CI are pending; this evidence-only commit does not promote the catalog. No deployment, live Catalog publication, physical programming, runtime or FPGA changes.

## Admission implementation

The F2 Qualification Provider now reads the exact 105-record packet and verifies its Source Lock, immutable engine identity, all six document SHA-256 values, profile hashes, canonical CSV/manifest identity, series and package applicability, exact capacity, DEV_ID/REV_ID contract and independent single-bank sector geometry. It supplies source-only L2 evidence through the existing Programming Qualification Registry. Expected branch reconciliation: L0/L1/L2/L3 = 204/4345/1259/77 (formerly 204/4450/1154/77); 105 exact promotions, unchanged L3. Regression coverage includes exact keys, product projection parity, source lock and identity tampering, isolated SQLite stage/publish/rollback, and prior L2/L3 preservation. Exact implementation HEAD CI is pending, not represented as PASS. No deployment, live Catalog publication, physical programming, runtime or FPGA changes.
