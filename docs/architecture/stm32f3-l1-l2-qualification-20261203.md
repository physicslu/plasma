# STM32F3 L1-to-L2 source qualification (Gate 1)

Status: source research and pinned noinit implementation only; no promotion yet. Owner approved all 192 exact ICPNs in F3-B1–B4 with ChatGPT Direct; no Codex, merge, deployment, hardware, HIL, runtime admission or live catalog publication.

Baseline main `af9d9180868134d8d5f9ef4f633ad1f0011bffc2`, canonical inventory `data/device-catalog/research/stm32f3-commercial-icpn.csv`, manifest CSV SHA-256 `64ec4c44758cdf5b7da61f6d14e83517aea1c9764dd1fec6ea2bbf818c1035bb`. 192 unique exact ICPNs / 69 base devices, all mapped to `tcl/target/stm32f3x.cfg`. Pinned OpenOCD commit `5088db4c9154ca833c6d558381074b33672e127a`, CFG Git blob `e616c20f89655a654d1ed44905c3f3a492d74c8d`, stm32f1x.c Git blob `f512a26e9c6607ec1e1485908723d6dfd570dedc`. Reuse existing F0/F1 page/profile schemas and F2 evidence acquisition and air-gapped noinit test.

## Candidate classes (driver source, not final admission)

| DEV_ID | Candidates | Maximum KiB | Page bytes |
| --- | ---: | ---: | ---: |
| 0x439 | 42 | 64 | 2048 |
| 0x438 | 36 | 64 | 2048 |
| 0x422 | 47 | 256 | 2048 |
| 0x446 | 39 | 512 | 2048 |
| 0x432 | 28 | 256 | 2048 |

F3-B1 73 standard-voltage small; F3-B2 67 standard-voltage medium including all F373; F3-B3 38 standard-voltage large; F3-B4 14 low-voltage F3x8. Geometry candidate capacities 16/32/64/128/256/384/512 KiB, page counts 8/16/32/64/128/192/256. Five layouts match F0/F1, two new; new F3-specific provenance required. Flash base 0x08000000, DBGMCU_IDCODE 0xE0042000, flash size 0x1FFFF7CC, halfword program, RDP0 0xAA. No fallback/override capacity authority, full-bank erase (driver auto-mass-erase), RDP/option/protection mutation. Require target halted, valid clock, exact capacity and unprotected pages. CFG has 12 KiB RAM work area, reset-init PLL 64 MHz and adapter 8 MHz; review exact usable SRAM, clock, voltage and Errata before qualification. Low-voltage NPOR and SWD supply must be verified per datasheet, not assumed from F0. All these are candidate boundaries, not runtime enforcement.

## Source acquisition

ST official F3 literature index: https://www.st.com/en/microcontrollers-microprocessors/stm32f3-series/documentation.html lists 5 reference manuals, 1 programming manual, 16 datasheets and 14 errata. Six direct manual URLs and 14 candidate datasheet aliases plus bounded official errata discovery are attempted by temporary existing hosted IC Support CI. The 14 aliases correspond to the 14 series/density cohorts present in this catalog; cover scope and per-package applicability still require review. PDF hash and size are emitted before text extraction; extraction checks the same bytes and emits observed cover and relevant page candidates. No final Source Lock until verified receipts and section review. PM0214 public rendering showed Rev 10, official listing may differ; use actual acquired bytes and cover. No source digest invented. Remove temporary probe before Gate 2. No new workflow.

## Exact candidate reconciliation

| Batch | ICPN | Base | Package | KiB | DEV_ID candidate | RM | L1 |
| --- | --- | --- | --- | ---: | --- | --- | --- |
| F3-B1 | STM32F301C6T6 | STM32F301C6 | LQFP/48 | 32 | 0x439 | RM0366 | retained |
| F3-B1 | STM32F301C6T6TR | STM32F301C6 | LQFP/48 | 32 | 0x439 | RM0366 | retained |
| F3-B1 | STM32F301C6T7 | STM32F301C6 | LQFP/48 | 32 | 0x439 | RM0366 | retained |
| F3-B1 | STM32F301C8T6 | STM32F301C8 | LQFP/48 | 64 | 0x439 | RM0366 | retained |
| F3-B1 | STM32F301C8T6TR | STM32F301C8 | LQFP/48 | 64 | 0x439 | RM0366 | retained |
| F3-B1 | STM32F301C8T7 | STM32F301C8 | LQFP/48 | 64 | 0x439 | RM0366 | retained |
| F3-B1 | STM32F301C8T7TR | STM32F301C8 | LQFP/48 | 64 | 0x439 | RM0366 | retained |
| F3-B1 | STM32F301C8Y6TR | STM32F301C8 | WLCSP/49 | 64 | 0x439 | RM0366 | retained |
| F3-B1 | STM32F301K6T6 | STM32F301K6 | LQFP/32 | 32 | 0x439 | RM0366 | retained |
| F3-B1 | STM32F301K6T6TR | STM32F301K6 | LQFP/32 | 32 | 0x439 | RM0366 | retained |
| F3-B1 | STM32F301K6T7 | STM32F301K6 | LQFP/32 | 32 | 0x439 | RM0366 | retained |
| F3-B1 | STM32F301K6U6 | STM32F301K6 | UFQFPN/32 | 32 | 0x439 | RM0366 | retained |
| F3-B1 | STM32F301K6U6TR | STM32F301K6 | UFQFPN/32 | 32 | 0x439 | RM0366 | retained |
| F3-B1 | STM32F301K6U7 | STM32F301K6 | UFQFPN/32 | 32 | 0x439 | RM0366 | retained |
| F3-B1 | STM32F301K6U7TR | STM32F301K6 | UFQFPN/32 | 32 | 0x439 | RM0366 | retained |
| F3-B1 | STM32F301K8T6 | STM32F301K8 | LQFP/32 | 64 | 0x439 | RM0366 | retained |
| F3-B1 | STM32F301K8T6TR | STM32F301K8 | LQFP/32 | 64 | 0x439 | RM0366 | retained |
| F3-B1 | STM32F301K8T7 | STM32F301K8 | LQFP/32 | 64 | 0x439 | RM0366 | retained |
| F3-B1 | STM32F301K8U6 | STM32F301K8 | UFQFPN/32 | 64 | 0x439 | RM0366 | retained |
| F3-B1 | STM32F301K8U6TR | STM32F301K8 | UFQFPN/32 | 64 | 0x439 | RM0366 | retained |
| F3-B1 | STM32F301K8U7 | STM32F301K8 | UFQFPN/32 | 64 | 0x439 | RM0366 | retained |
| F3-B1 | STM32F301K8U7TR | STM32F301K8 | UFQFPN/32 | 64 | 0x439 | RM0366 | retained |
| F3-B1 | STM32F301R6T6 | STM32F301R6 | LQFP/64 | 32 | 0x439 | RM0366 | retained |
| F3-B1 | STM32F301R8T6 | STM32F301R8 | LQFP/64 | 64 | 0x439 | RM0366 | retained |
| F3-B1 | STM32F302C6T6 | STM32F302C6 | LQFP/48 | 32 | 0x439 | RM0365 | retained |
| F3-B1 | STM32F302C8T6 | STM32F302C8 | LQFP/48 | 64 | 0x439 | RM0365 | retained |
| F3-B1 | STM32F302C8T7 | STM32F302C8 | LQFP/48 | 64 | 0x439 | RM0365 | retained |
| F3-B1 | STM32F302C8T7TR | STM32F302C8 | LQFP/48 | 64 | 0x439 | RM0365 | retained |
| F3-B1 | STM32F302C8Y6TR | STM32F302C8 | WLCSP/49 | 64 | 0x439 | RM0365 | retained |
| F3-B2 | STM32F302CBT6 | STM32F302CB | LQFP/48 | 128 | 0x422 | RM0365 | retained |
| F3-B2 | STM32F302CBT6TR | STM32F302CB | LQFP/48 | 128 | 0x422 | RM0365 | retained |
| F3-B2 | STM32F302CBT7 | STM32F302CB | LQFP/48 | 128 | 0x422 | RM0365 | retained |
| F3-B2 | STM32F302CCT6 | STM32F302CC | LQFP/48 | 256 | 0x422 | RM0365 | retained |
| F3-B2 | STM32F302CCT6TR | STM32F302CC | LQFP/48 | 256 | 0x422 | RM0365 | retained |
| F3-B2 | STM32F302CCT7 | STM32F302CC | LQFP/48 | 256 | 0x422 | RM0365 | retained |
| F3-B1 | STM32F302K6U6 | STM32F302K6 | UFQFPN/32 | 32 | 0x439 | RM0365 | retained |
| F3-B1 | STM32F302K8U6 | STM32F302K8 | UFQFPN/32 | 64 | 0x439 | RM0365 | retained |
| F3-B1 | STM32F302K8U6TR | STM32F302K8 | UFQFPN/32 | 64 | 0x439 | RM0365 | retained |
| F3-B1 | STM32F302K8U7 | STM32F302K8 | UFQFPN/32 | 64 | 0x439 | RM0365 | retained |
| F3-B1 | STM32F302R6T6 | STM32F302R6 | LQFP/64 | 32 | 0x439 | RM0365 | retained |
| F3-B1 | STM32F302R6T6TR | STM32F302R6 | LQFP/64 | 32 | 0x439 | RM0365 | retained |
| F3-B1 | STM32F302R8T6 | STM32F302R8 | LQFP/64 | 64 | 0x439 | RM0365 | retained |
| F3-B1 | STM32F302R8T6TR | STM32F302R8 | LQFP/64 | 64 | 0x439 | RM0365 | retained |
| F3-B1 | STM32F302R8T7 | STM32F302R8 | LQFP/64 | 64 | 0x439 | RM0365 | retained |
| F3-B2 | STM32F302RBT6 | STM32F302RB | LQFP/64 | 128 | 0x422 | RM0365 | retained |
| F3-B2 | STM32F302RBT6TR | STM32F302RB | LQFP/64 | 128 | 0x422 | RM0365 | retained |
| F3-B2 | STM32F302RBT7 | STM32F302RB | LQFP/64 | 128 | 0x422 | RM0365 | retained |
| F3-B2 | STM32F302RBT7TR | STM32F302RB | LQFP/64 | 128 | 0x422 | RM0365 | retained |
| F3-B2 | STM32F302RCT6 | STM32F302RC | LQFP/64 | 256 | 0x422 | RM0365 | retained |
| F3-B2 | STM32F302RCT6TR | STM32F302RC | LQFP/64 | 256 | 0x422 | RM0365 | retained |
| F3-B2 | STM32F302RCT7 | STM32F302RC | LQFP/64 | 256 | 0x422 | RM0365 | retained |
| F3-B2 | STM32F302RCT7TR | STM32F302RC | LQFP/64 | 256 | 0x422 | RM0365 | retained |
| F3-B3 | STM32F302RDT6 | STM32F302RD | LQFP/64 | 384 | 0x446 | RM0365 | retained |
| F3-B3 | STM32F302RDT6TR | STM32F302RD | LQFP/64 | 384 | 0x446 | RM0365 | retained |
| F3-B3 | STM32F302RDT7 | STM32F302RD | LQFP/64 | 384 | 0x446 | RM0365 | retained |
| F3-B3 | STM32F302RDT7TR | STM32F302RD | LQFP/64 | 384 | 0x446 | RM0365 | retained |
| F3-B3 | STM32F302RET6 | STM32F302RE | LQFP/64 | 512 | 0x446 | RM0365 | retained |
| F3-B3 | STM32F302RET6TR | STM32F302RE | LQFP/64 | 512 | 0x446 | RM0365 | retained |
| F3-B3 | STM32F302RET7 | STM32F302RE | LQFP/64 | 512 | 0x446 | RM0365 | retained |
| F3-B3 | STM32F302RET7TR | STM32F302RE | LQFP/64 | 512 | 0x446 | RM0365 | retained |
| F3-B2 | STM32F302VBT6 | STM32F302VB | LQFP/100 | 128 | 0x422 | RM0365 | retained |
| F3-B2 | STM32F302VBT6TR | STM32F302VB | LQFP/100 | 128 | 0x422 | RM0365 | retained |
| F3-B2 | STM32F302VCT6 | STM32F302VC | LQFP/100 | 256 | 0x422 | RM0365 | retained |
| F3-B2 | STM32F302VCT6TR | STM32F302VC | LQFP/100 | 256 | 0x422 | RM0365 | retained |
| F3-B2 | STM32F302VCT7 | STM32F302VC | LQFP/100 | 256 | 0x422 | RM0365 | retained |
| F3-B2 | STM32F302VCT7TR | STM32F302VC | LQFP/100 | 256 | 0x422 | RM0365 | retained |
| F3-B2 | STM32F302VCY6TR | STM32F302VC | WLCSP/100 | 256 | 0x422 | RM0365 | retained |
| F3-B3 | STM32F302VDH6 | STM32F302VD | UFBGA/100 | 384 | 0x446 | RM0365 | retained |
| F3-B3 | STM32F302VDT6 | STM32F302VD | LQFP/100 | 384 | 0x446 | RM0365 | retained |
| F3-B3 | STM32F302VDT6TR | STM32F302VD | LQFP/100 | 384 | 0x446 | RM0365 | retained |
| F3-B3 | STM32F302VEH6 | STM32F302VE | UFBGA/100 | 512 | 0x446 | RM0365 | retained |
| F3-B3 | STM32F302VET6 | STM32F302VE | LQFP/100 | 512 | 0x446 | RM0365 | retained |
| F3-B3 | STM32F302VET6TR | STM32F302VE | LQFP/100 | 512 | 0x446 | RM0365 | retained |
| F3-B3 | STM32F302ZDT6 | STM32F302ZD | LQFP/144 | 384 | 0x446 | RM0365 | retained |
| F3-B3 | STM32F302ZET6 | STM32F302ZE | LQFP/144 | 512 | 0x446 | RM0365 | retained |
| F3-B1 | STM32F303C6T6 | STM32F303C6 | LQFP/48 | 32 | 0x438 | RM0316 | retained |
| F3-B1 | STM32F303C8T6 | STM32F303C8 | LQFP/48 | 64 | 0x438 | RM0316 | retained |
| F3-B1 | STM32F303C8T7 | STM32F303C8 | LQFP/48 | 64 | 0x438 | RM0316 | retained |
| F3-B1 | STM32F303C8Y6TR | STM32F303C8 | WLCSP/49 | 64 | 0x438 | RM0316 | retained |
| F3-B2 | STM32F303CBT6 | STM32F303CB | LQFP/48 | 128 | 0x422 | RM0316 | retained |
| F3-B2 | STM32F303CBT6TR | STM32F303CB | LQFP/48 | 128 | 0x422 | RM0316 | retained |
| F3-B2 | STM32F303CBT7 | STM32F303CB | LQFP/48 | 128 | 0x422 | RM0316 | retained |
| F3-B2 | STM32F303CBT7TR | STM32F303CB | LQFP/48 | 128 | 0x422 | RM0316 | retained |
| F3-B2 | STM32F303CCT6 | STM32F303CC | LQFP/48 | 256 | 0x422 | RM0316 | retained |
| F3-B2 | STM32F303CCT6TR | STM32F303CC | LQFP/48 | 256 | 0x422 | RM0316 | retained |
| F3-B2 | STM32F303CCT7 | STM32F303CC | LQFP/48 | 256 | 0x422 | RM0316 | retained |
| F3-B1 | STM32F303K6T6 | STM32F303K6 | LQFP/32 | 32 | 0x438 | RM0316 | retained |
| F3-B1 | STM32F303K8T6 | STM32F303K8 | LQFP/32 | 64 | 0x438 | RM0316 | retained |
| F3-B1 | STM32F303R6T6 | STM32F303R6 | LQFP/64 | 32 | 0x438 | RM0316 | retained |
| F3-B1 | STM32F303R8T6 | STM32F303R8 | LQFP/64 | 64 | 0x438 | RM0316 | retained |
| F3-B1 | STM32F303R8T6TR | STM32F303R8 | LQFP/64 | 64 | 0x438 | RM0316 | retained |
| F3-B1 | STM32F303R8T7 | STM32F303R8 | LQFP/64 | 64 | 0x438 | RM0316 | retained |
| F3-B1 | STM32F303R8T7TR | STM32F303R8 | LQFP/64 | 64 | 0x438 | RM0316 | retained |
| F3-B2 | STM32F303RBT6 | STM32F303RB | LQFP/64 | 128 | 0x422 | RM0316 | retained |
| F3-B2 | STM32F303RBT6TR | STM32F303RB | LQFP/64 | 128 | 0x422 | RM0316 | retained |
| F3-B2 | STM32F303RBT7 | STM32F303RB | LQFP/64 | 128 | 0x422 | RM0316 | retained |
| F3-B2 | STM32F303RBT7TR | STM32F303RB | LQFP/64 | 128 | 0x422 | RM0316 | retained |
| F3-B2 | STM32F303RCT6 | STM32F303RC | LQFP/64 | 256 | 0x422 | RM0316 | retained |
| F3-B2 | STM32F303RCT6TR | STM32F303RC | LQFP/64 | 256 | 0x422 | RM0316 | retained |
| F3-B2 | STM32F303RCT7 | STM32F303RC | LQFP/64 | 256 | 0x422 | RM0316 | retained |
| F3-B2 | STM32F303RCT7TR | STM32F303RC | LQFP/64 | 256 | 0x422 | RM0316 | retained |
| F3-B3 | STM32F303RDT6 | STM32F303RD | LQFP/64 | 384 | 0x446 | RM0316 | retained |
| F3-B3 | STM32F303RDT6TR | STM32F303RD | LQFP/64 | 384 | 0x446 | RM0316 | retained |
| F3-B3 | STM32F303RDT7 | STM32F303RD | LQFP/64 | 384 | 0x446 | RM0316 | retained |
| F3-B3 | STM32F303RET6 | STM32F303RE | LQFP/64 | 512 | 0x446 | RM0316 | retained |
| F3-B3 | STM32F303RET6TR | STM32F303RE | LQFP/64 | 512 | 0x446 | RM0316 | retained |
| F3-B3 | STM32F303RET7 | STM32F303RE | LQFP/64 | 512 | 0x446 | RM0316 | retained |
| F3-B3 | STM32F303RET7TR | STM32F303RE | LQFP/64 | 512 | 0x446 | RM0316 | retained |
| F3-B2 | STM32F303VBT6 | STM32F303VB | LQFP/100 | 128 | 0x422 | RM0316 | retained |
| F3-B2 | STM32F303VBT6TR | STM32F303VB | LQFP/100 | 128 | 0x422 | RM0316 | retained |
| F3-B2 | STM32F303VBT7 | STM32F303VB | LQFP/100 | 128 | 0x422 | RM0316 | retained |
| F3-B2 | STM32F303VCT6 | STM32F303VC | LQFP/100 | 256 | 0x422 | RM0316 | retained |
| F3-B2 | STM32F303VCT6TR | STM32F303VC | LQFP/100 | 256 | 0x422 | RM0316 | retained |
| F3-B2 | STM32F303VCT7 | STM32F303VC | LQFP/100 | 256 | 0x422 | RM0316 | retained |
| F3-B2 | STM32F303VCT7TR | STM32F303VC | LQFP/100 | 256 | 0x422 | RM0316 | retained |
| F3-B2 | STM32F303VCY6TR | STM32F303VC | WLCSP/100 | 256 | 0x422 | RM0316 | retained |
| F3-B3 | STM32F303VDH6 | STM32F303VD | UFBGA/100 | 384 | 0x446 | RM0316 | retained |
| F3-B3 | STM32F303VDT6 | STM32F303VD | LQFP/100 | 384 | 0x446 | RM0316 | retained |
| F3-B3 | STM32F303VDT6TR | STM32F303VD | LQFP/100 | 384 | 0x446 | RM0316 | retained |
| F3-B3 | STM32F303VEH6 | STM32F303VE | UFBGA/100 | 512 | 0x446 | RM0316 | retained |
| F3-B3 | STM32F303VEH6TR | STM32F303VE | UFBGA/100 | 512 | 0x446 | RM0316 | retained |
| F3-B3 | STM32F303VEH7 | STM32F303VE | UFBGA/100 | 512 | 0x446 | RM0316 | retained |
| F3-B3 | STM32F303VEH7TR | STM32F303VE | UFBGA/100 | 512 | 0x446 | RM0316 | retained |
| F3-B3 | STM32F303VET6 | STM32F303VE | LQFP/100 | 512 | 0x446 | RM0316 | retained |
| F3-B3 | STM32F303VET6TR | STM32F303VE | LQFP/100 | 512 | 0x446 | RM0316 | retained |
| F3-B3 | STM32F303VET7 | STM32F303VE | LQFP/100 | 512 | 0x446 | RM0316 | retained |
| F3-B3 | STM32F303VEY6TR | STM32F303VE | WLCSP/100 | 512 | 0x446 | RM0316 | retained |
| F3-B3 | STM32F303ZDT6 | STM32F303ZD | LQFP/144 | 384 | 0x446 | RM0316 | retained |
| F3-B3 | STM32F303ZDT7 | STM32F303ZD | LQFP/144 | 384 | 0x446 | RM0316 | retained |
| F3-B3 | STM32F303ZET6 | STM32F303ZE | LQFP/144 | 512 | 0x446 | RM0316 | retained |
| F3-B3 | STM32F303ZET7 | STM32F303ZE | LQFP/144 | 512 | 0x446 | RM0316 | retained |
| F3-B4 | STM32F318C8T6 | STM32F318C8 | LQFP/48 | 64 | 0x439 | RM0366 | retained |
| F3-B4 | STM32F318C8Y6TR | STM32F318C8 | WLCSP/49 | 64 | 0x439 | RM0366 | retained |
| F3-B4 | STM32F318K8U6 | STM32F318K8 | UFQFPN/32 | 64 | 0x439 | RM0366 | retained |
| F3-B4 | STM32F318K8U7 | STM32F318K8 | UFQFPN/32 | 64 | 0x439 | RM0366 | retained |
| F3-B4 | STM32F328C8T6 | STM32F328C8 | LQFP/48 | 64 | 0x438 | RM0316 | retained |
| F3-B1 | STM32F334C4T6 | STM32F334C4 | LQFP/48 | 16 | 0x438 | RM0364 | retained |
| F3-B1 | STM32F334C6T6 | STM32F334C6 | LQFP/48 | 32 | 0x438 | RM0364 | retained |
| F3-B1 | STM32F334C6T6TR | STM32F334C6 | LQFP/48 | 32 | 0x438 | RM0364 | retained |
| F3-B1 | STM32F334C6T7 | STM32F334C6 | LQFP/48 | 32 | 0x438 | RM0364 | retained |
| F3-B1 | STM32F334C6T7TR | STM32F334C6 | LQFP/48 | 32 | 0x438 | RM0364 | retained |
| F3-B1 | STM32F334C8T6 | STM32F334C8 | LQFP/48 | 64 | 0x438 | RM0364 | retained |
| F3-B1 | STM32F334C8T6TR | STM32F334C8 | LQFP/48 | 64 | 0x438 | RM0364 | retained |
| F3-B1 | STM32F334C8T7 | STM32F334C8 | LQFP/48 | 64 | 0x438 | RM0364 | retained |
| F3-B1 | STM32F334C8T7TR | STM32F334C8 | LQFP/48 | 64 | 0x438 | RM0364 | retained |
| F3-B1 | STM32F334C8Y6TR | STM32F334C8 | WLCSP/49 | 64 | 0x438 | RM0364 | retained |
| F3-B1 | STM32F334C8Y7TR | STM32F334C8 | WLCSP/49 | 64 | 0x438 | RM0364 | retained |
| F3-B1 | STM32F334K4T6 | STM32F334K4 | LQFP/32 | 16 | 0x438 | RM0364 | retained |
| F3-B1 | STM32F334K6T6 | STM32F334K6 | LQFP/32 | 32 | 0x438 | RM0364 | retained |
| F3-B1 | STM32F334K6T7 | STM32F334K6 | LQFP/32 | 32 | 0x438 | RM0364 | retained |
| F3-B1 | STM32F334K8T6 | STM32F334K8 | LQFP/32 | 64 | 0x438 | RM0364 | retained |
| F3-B1 | STM32F334K8T6TR | STM32F334K8 | LQFP/32 | 64 | 0x438 | RM0364 | retained |
| F3-B1 | STM32F334K8T7 | STM32F334K8 | LQFP/32 | 64 | 0x438 | RM0364 | retained |
| F3-B1 | STM32F334K8U6 | STM32F334K8 | UFQFPN/32 | 64 | 0x438 | RM0364 | retained |
| F3-B1 | STM32F334K8U6TR | STM32F334K8 | UFQFPN/32 | 64 | 0x438 | RM0364 | retained |
| F3-B1 | STM32F334R6T6 | STM32F334R6 | LQFP/64 | 32 | 0x438 | RM0364 | retained |
| F3-B1 | STM32F334R8T6 | STM32F334R8 | LQFP/64 | 64 | 0x438 | RM0364 | retained |
| F3-B1 | STM32F334R8T6TR | STM32F334R8 | LQFP/64 | 64 | 0x438 | RM0364 | retained |
| F3-B1 | STM32F334R8T7 | STM32F334R8 | LQFP/64 | 64 | 0x438 | RM0364 | retained |
| F3-B1 | STM32F334R8T7TR | STM32F334R8 | LQFP/64 | 64 | 0x438 | RM0364 | retained |
| F3-B4 | STM32F358CCT6 | STM32F358CC | LQFP/48 | 256 | 0x422 | RM0316 | retained |
| F3-B4 | STM32F358RCT6 | STM32F358RC | LQFP/64 | 256 | 0x422 | RM0316 | retained |
| F3-B4 | STM32F358VCT6 | STM32F358VC | LQFP/100 | 256 | 0x422 | RM0316 | retained |
| F3-B2 | STM32F373C8T6 | STM32F373C8 | LQFP/48 | 64 | 0x432 | RM0313 | retained |
| F3-B2 | STM32F373C8T6TR | STM32F373C8 | LQFP/48 | 64 | 0x432 | RM0313 | retained |
| F3-B2 | STM32F373CBT6 | STM32F373CB | LQFP/48 | 128 | 0x432 | RM0313 | retained |
| F3-B2 | STM32F373CBT7 | STM32F373CB | LQFP/48 | 128 | 0x432 | RM0313 | retained |
| F3-B2 | STM32F373CCT6 | STM32F373CC | LQFP/48 | 256 | 0x432 | RM0313 | retained |
| F3-B2 | STM32F373CCT6TR | STM32F373CC | LQFP/48 | 256 | 0x432 | RM0313 | retained |
| F3-B2 | STM32F373CCT7 | STM32F373CC | LQFP/48 | 256 | 0x432 | RM0313 | retained |
| F3-B2 | STM32F373R8T6 | STM32F373R8 | LQFP/64 | 64 | 0x432 | RM0313 | retained |
| F3-B2 | STM32F373R8T6TR | STM32F373R8 | LQFP/64 | 64 | 0x432 | RM0313 | retained |
| F3-B2 | STM32F373RBT6 | STM32F373RB | LQFP/64 | 128 | 0x432 | RM0313 | retained |
| F3-B2 | STM32F373RBT7 | STM32F373RB | LQFP/64 | 128 | 0x432 | RM0313 | retained |
| F3-B2 | STM32F373RCT6 | STM32F373RC | LQFP/64 | 256 | 0x432 | RM0313 | retained |
| F3-B2 | STM32F373RCT6TR | STM32F373RC | LQFP/64 | 256 | 0x432 | RM0313 | retained |
| F3-B2 | STM32F373V8H6 | STM32F373V8 | UFBGA/100 | 64 | 0x432 | RM0313 | retained |
| F3-B2 | STM32F373V8T6 | STM32F373V8 | LQFP/100 | 64 | 0x432 | RM0313 | retained |
| F3-B2 | STM32F373VBH6 | STM32F373VB | UFBGA/100 | 128 | 0x432 | RM0313 | retained |
| F3-B2 | STM32F373VBT6 | STM32F373VB | LQFP/100 | 128 | 0x432 | RM0313 | retained |
| F3-B2 | STM32F373VBT7 | STM32F373VB | LQFP/100 | 128 | 0x432 | RM0313 | retained |
| F3-B2 | STM32F373VCH6 | STM32F373VC | UFBGA/100 | 256 | 0x432 | RM0313 | retained |
| F3-B2 | STM32F373VCH7 | STM32F373VC | UFBGA/100 | 256 | 0x432 | RM0313 | retained |
| F3-B2 | STM32F373VCT6 | STM32F373VC | LQFP/100 | 256 | 0x432 | RM0313 | retained |
| F3-B2 | STM32F373VCT6TR | STM32F373VC | LQFP/100 | 256 | 0x432 | RM0313 | retained |
| F3-B2 | STM32F373VCT7 | STM32F373VC | LQFP/100 | 256 | 0x432 | RM0313 | retained |
| F3-B4 | STM32F378CCT6 | STM32F378CC | LQFP/48 | 256 | 0x432 | RM0313 | retained |
| F3-B4 | STM32F378RCT6 | STM32F378RC | LQFP/64 | 256 | 0x432 | RM0313 | retained |
| F3-B4 | STM32F378RCY6TR | STM32F378RC | WLCSP/66 | 256 | 0x432 | RM0313 | retained |
| F3-B4 | STM32F378VCH6 | STM32F378VC | UFBGA/100 | 256 | 0x432 | RM0313 | retained |
| F3-B4 | STM32F378VCT6 | STM32F378VC | LQFP/100 | 256 | 0x432 | RM0313 | retained |
| F3-B4 | STM32F398VET6 | STM32F398VE | LQFP/100 | 512 | 0x446 | RM0316 | retained |

## Remaining acceptance

Complete source acquisition and review exact ordering, SWDIO/SWCLK pins, voltage/NPOR, SRAM/work area and errata/REV_ID for every candidate; compare reference manual main-Flash geometry and protection to pinned driver. Record explicit exclusions if unsupported. Then create source-locked programming and page profiles, integrate existing registry, run exact admission/product/SQLite/negative regressions and final CI. Both architectures noinit must report config-only PASS with no operations executed. Preserve previous L2/L3. No Gate 2 readiness before actual applicable checks pass.

## First hosted acquisition result

Exact HEAD `742453f3e959c6103ab03b30939f9c1b32ee21e9`, run 47030396542 job 143993535643: 34/34 original PDFs downloaded, SHA-256 and byte lengths emitted. Covers parsed 31/34; ES0237, ES0247 and ES0257 use a hyphen before Rev and were missed by the original pattern. All 14 distinct Errata URLs agree with the ST series/density documentation listings. This is not section applicability approval. Repeat only the fixed source set, verify same hash on re-acquisition and correct cover parser; emit bounded page/line candidates for manual review.

| Source | Cover revision observed | Bytes | SHA-256 |
| --- | --- | ---: | --- |
| rm0366 | RM0366 Rev 5 | 11352520 | `5ee49c8c5a61b1e993d840f886026ed5378993b5aee48dd3b935ece73d8d9d99` |
| rm0365 | RM0365 Rev 8 | 12909320 | `0304bf90c9dd9efc89e0072b0c41b5c408e5b09bf00c9901dbacc4887d2bda3b` |
| rm0316 | RM0316 Rev 10 | 13654055 | `0d4efd7c5fc50c56635a45e6bb20c7ad1709aac7d5adbb7a5c691f58bd93f124` |
| rm0364 | RM0364 Rev 4 | 13283104 | `c4b6095b6dd3979837a2eccce322e9c4b070241b946584e1b0e0a64008a4985f` |
| rm0313 | RM0313 Rev 7 | 12094655 | `ac19ca36a6d134701ba7ee587df82cea19d9aca38d9e4f4ce671c93915a67387` |
| pm0214 | PM0214 Rev 10 | 2732268 | `fb54012a46c674a26dee56bc8cdfa281315f78634f18998001144980b08d1b03` |
| ds_f301 | DS9895 Rev 8 | 2009039 | `9ae9edf84cf1c039e26a373c9211f84081a3a587e4006f457aed1c822e16f769` |
| ds_f302_low | DS9896 Rev 8 | 2037038 | `4a5d8aab2b0eafd345193dee19b630b19c3f3897642b211f4e8220b60d8ce240` |
| ds_f302_mid | DS9911 Rev 9 | 2177812 | `10a072d58aca58c4a34a9013d9c3a32b333dfeaa677222e4784cfd22275483af` |
| ds_f302_high | DocID026900 Rev 4 | 2381748 | `9adaf87c56f80b2f997aec465b921ab798d9b878752a5b190b32b6032f770f22` |
| ds_f303_low | DS9866 Rev 8 | 2613246 | `a2ef8412ae529745ef0a2ef0b77484e9b0156724e7cf10fc3f357101d0767f11` |
| ds_f303_mid | DS9118 Rev 14 | 2208566 | `46c415ce4e7e8ebdf8b2e7aff3e5c8735ee8f565064ab45d13604b94f5074528` |
| ds_f303_high | DocID026415 Rev 5 | 2390805 | `5009ea08fac5eb658a49a2a777342f76ddcb94a3277eef398f944872f647062c` |
| ds_f334 | DS9994 Rev 9 | 2662988 | `4727fd8b6c87c9e0780998ac347f98900e6f1573e534780b405584b38acafbf9` |
| ds_f373 | DocID022691 Rev 7 | 1865141 | `fd00ebf096b21764702ea8171724732890f01b884834bfa6f42ed2853a305866` |
| ds_f318 | DS10315 Rev 7 | 1838777 | `a196eb7f78058d3fc7217d80b8969ca399ab0bfc5837df466a6f456bb6aa5c6b` |
| ds_f328 | DocID026351 Rev 3 | 1600372 | `4cc67cea34d0e0855bc426938aca2d3dc1010effbf8aa998a47682bf8da89a3b` |
| ds_f358 | DocID025540 Rev 4 | 2190163 | `a43070cb13b2b19539d869ed225457e72a4218714cb484ea80d13e84e11e630e` |
| ds_f378 | DocID025608 Rev 4 | 1800593 | `ef866d6cd48344342840d8d703b77091d4895eefd257379dd9ff8cccb31dbdbb` |
| ds_f398 | DocID027227 Rev 2 | 1945193 | `c4b4910e869f8a359db2c40fd6f9efb13162ed0d54768e58accf5d6dcf05b66d` |
| errata_00 | DocID022714 Rev 6 | 429463 | `188a891b7d121e1996ab509444759faf730f5be8548c3ebea91acfbd504f9c0d` |
| errata_01 | ES0204 Rev 11 | 528162 | `4d118005fdf1d2d847cc82033463cfca80b2eae2bc42e352aea4cd00eb1492cf` |
| errata_02 | DocID025497 Rev 4 | 421582 | `9d5afff8af0af1b463b7eb53ee0c9aca7047e4e53b41868e833b3c9efdee1f9c` |
| errata_03 | ES0231 Rev 6 | 520350 | `7bd37aeee47a5c78db5b7bc8f473dea12842c5244081002ac4b662cbc1be0512` |
| errata_04 | ES0232 Rev 6 | 525591 | `0df0d2ffa697a6dd15aa8a0d03ace8f72a046ad291cbcb06d1078f690f98f012` |
| errata_05 | parser incomplete | 339886 | `d7b35d1bdbc28f2607ff640ebfaa4f4189bd459b80c0188cfc003b8de4120f31` |
| errata_06 | ES0246 Rev 8 | 458352 | `45f4c65267856101c30b8e7db8d6cc242bb511cc8ec76d9d18668487b52474f5` |
| errata_07 | parser incomplete | 340413 | `b4f76595c1d76626e8898a4096d94fd2d4ade87c98720dd8489c58574be32a59` |
| errata_08 | parser incomplete | 340053 | `0d363d086d6bab6d639ed2121965af8f1a85179d7cbe69658ea578045436129a` |
| errata_09 | ES0258 Rev 8 | 487887 | `d67b5cc928e38c283cad8620bf48682d4218320a06da9173dd58efdde35f5d7e` |
| errata_10 | ES0260 Rev 9 | 452232 | `f8b8f59141b471c6436945b51be1e3d2c13487d0aeb802afab93d55565a29d21` |
| errata_11 | ES0261 Rev 5 | 386329 | `cdee5ab39c850ad8f5758c8ea0d753cf6e9ccf337c65118adea0f0991a93ccad` |
| errata_12 | ES0284 Rev 5 | 379038 | `7968ea3e9fcc7a96b06962bd9c81af752873aa2d533eaf65f207bb11548b2417` |
| errata_13 | ES0297 Rev 5 | 409524 | `155e459a99dba0822f52ed550588288fbd7f52d152e71f4c723fe05e6251d414` |

x86_64 and ARMv7 pinned noinit jobs on this HEAD completed successfully; x86_64 receipt confirms CFG SHA-256 `55ea3f22a6b3d61f6dc2d773637972542e415751a5f6a9e0928d85d186708aef`, negative transport PASS, no operations executed. All 192 remain L1 pending actual technical review and admission.

## Second acquisition receipt and cohort review routing (2026-12-03)

Exact HEAD `42a6a5b815feb72521958121b69a7c57286fad22`, [IC Support run 47030733816 / job 143994658191](https://github.com/physicslu/plasma/actions/runs/47030733816/job/143994658191): 34/34 official PDFs match the first acquisition digests listed above and 34/34 cover revisions now parse. x86_64 and ARMv7 noinit jobs succeeded. The dispatch-only final source-lock job was skipped. These are acquisition receipts, not the final programming qualification source lock.

| Source | Observed cover | Final URL |
| --- | --- | --- |
| rm0366 | RM0366 Rev 5 | [official PDF](https://www.st.com/resource/en/reference_manual/rm0366-stm32f301x68-and-stm32f318x8-advanced-armbased-32bit-mcus-stmicroelectronics.pdf) |
| rm0365 | RM0365 Rev 8 | [official PDF](https://www.st.com/resource/en/reference_manual/rm0365-stm32f302xbcde-and-stm32f302x68-advanced-armbased-32bit-mcus-stmicroelectronics.pdf) |
| rm0316 | RM0316 Rev 10 | [official PDF](https://www.st.com/resource/en/reference_manual/rm0316-stm32f303xbcde-stm32f303x68-stm32f328x8-stm32f358xc-stm32f398xe-advanced-armbased-mcus-stmicroelectronics.pdf) |
| rm0364 | RM0364 Rev 4 | [official PDF](https://www.st.com/resource/en/reference_manual/rm0364-stm32f334xx-advanced-armbased-32bit-mcus-stmicroelectronics.pdf) |
| rm0313 | RM0313 Rev 7 | [official PDF](https://www.st.com/resource/en/reference_manual/rm0313-stm32f37xxx-advanced-armbased-32bit-mcus-stmicroelectronics.pdf) |
| pm0214 | PM0214 Rev 10 | [official PDF](https://www.st.com/resource/en/programming_manual/pm0214-stm32-cortexm4-mcus-and-mpus-programming-manual-stmicroelectronics.pdf) |
| ds_f301 | DS9895 Rev 8 | [official PDF](https://www.st.com/resource/en/datasheet/stm32f301c8.pdf) |
| ds_f302_low | DS9896 Rev 8 | [official PDF](https://www.st.com/resource/en/datasheet/stm32f302c8.pdf) |
| ds_f302_mid | DS9911 Rev 9 | [official PDF](https://www.st.com/resource/en/datasheet/stm32f302rc.pdf) |
| ds_f302_high | DocID026900 Rev 4 | [official PDF](https://www.st.com/resource/en/datasheet/stm32f302re.pdf) |
| ds_f303_low | DS9866 Rev 8 | [official PDF](https://www.st.com/resource/en/datasheet/stm32f303c8.pdf) |
| ds_f303_mid | DS9118 Rev 14 | [official PDF](https://www.st.com/resource/en/datasheet/stm32f303rc.pdf) |
| ds_f303_high | DocID026415 Rev 5 | [official PDF](https://www.st.com/resource/en/datasheet/stm32f303re.pdf) |
| ds_f334 | DS9994 Rev 9 | [official PDF](https://www.st.com/resource/en/datasheet/stm32f334c8.pdf) |
| ds_f373 | DocID022691 Rev 7 | [official PDF](https://www.st.com/resource/en/datasheet/stm32f373vc.pdf) |
| ds_f318 | DS10315 Rev 7 | [official PDF](https://www.st.com/resource/en/datasheet/stm32f318c8.pdf) |
| ds_f328 | DocID026351 Rev 3 | [official PDF](https://www.st.com/resource/en/datasheet/stm32f328c8.pdf) |
| ds_f358 | DocID025540 Rev 4 | [official PDF](https://www.st.com/resource/en/datasheet/stm32f358cc.pdf) |
| ds_f378 | DocID025608 Rev 4 | [official PDF](https://www.st.com/resource/en/datasheet/stm32f378cc.pdf) |
| ds_f398 | DocID027227 Rev 2 | [official PDF](https://www.st.com/resource/en/datasheet/stm32f398ve.pdf) |
| errata_00 | DocID022714 Rev 6 | [official PDF](https://www.st.com/resource/en/errata_sheet/es0189-stm32f373xx-device-limitations-stmicroelectronics.pdf) |
| errata_01 | ES0204 Rev 11 | [official PDF](https://www.st.com/resource/en/errata_sheet/es0204-stm32f303xbc-device-errata-stmicroelectronics.pdf) |
| errata_02 | DocID025497 Rev 4 | [official PDF](https://www.st.com/resource/en/errata_sheet/es0230-stm32f378xx-device-limitations-stmicroelectronics.pdf) |
| errata_03 | ES0231 Rev 6 | [official PDF](https://www.st.com/resource/en/errata_sheet/es0231-stm32f302xbc-device-limitations-stmicroelectronics.pdf) |
| errata_04 | ES0232 Rev 6 | [official PDF](https://www.st.com/resource/en/errata_sheet/es0232-stm32f358xc-device-limitations-stmicroelectronics.pdf) |
| errata_05 | ES0237 - Rev 8 | [official PDF](https://www.st.com/resource/en/errata_sheet/es0237-stm32f301x6x8-device-errata-stmicroelectronics.pdf) |
| errata_06 | ES0246 Rev 8 | [official PDF](https://www.st.com/resource/en/errata_sheet/es0246-stm32f303x6x8-rev-z-device-limitations-stmicroelectronics.pdf) |
| errata_07 | ES0247 - Rev 8 | [official PDF](https://www.st.com/resource/en/errata_sheet/es0247-stm32f302x6x8-device-errata-stmicroelectronics.pdf) |
| errata_08 | ES0257 - Rev 7 | [official PDF](https://www.st.com/resource/en/errata_sheet/es0257-stm32f318c8k8-device-errata-stmicroelectronics.pdf) |
| errata_09 | ES0258 Rev 8 | [official PDF](https://www.st.com/resource/en/errata_sheet/es0258-stm32f334x4x6x8-rev-z-device-limitations-stmicroelectronics.pdf) |
| errata_10 | ES0260 Rev 9 | [official PDF](https://www.st.com/resource/en/errata_sheet/es0260-stm32f328c8-rev-z-device-limitations-stmicroelectronics.pdf) |
| errata_11 | ES0261 Rev 5 | [official PDF](https://www.st.com/resource/en/errata_sheet/es0261-stm32f303xd-stm32f303xe-rev-y-device-limitations-stmicroelectronics.pdf) |
| errata_12 | ES0284 Rev 5 | [official PDF](https://www.st.com/resource/en/errata_sheet/es0284-stm32f302xd-and-stm32f302xe-rev-y-device-limitations-stmicroelectronics.pdf) |
| errata_13 | ES0297 Rev 5 | [official PDF](https://www.st.com/resource/en/errata_sheet/es0297-stm32f398ve-rev-y-device-limitations-stmicroelectronics.pdf) |

The following source routing covers all 192 exact candidates. PM0214 applies as a common Cortex-M4 programming reference. The mapping is based on observed document covers and canonical inventory; exact package, ordering, silicon-revision applicability and programming sections remain independently gated.

| Batch | Cohort | ICPNs | RM | Datasheet | Errata |
| --- | --- | ---: | --- | --- | --- |
| F3-B1 | STM32F301 | 24 | rm0366 | ds_f301 | errata_05 |
| F3-B1 | STM32F302x6/8 | 14 | rm0365 | ds_f302_low | errata_07 |
| F3-B1 | STM32F303x6/8 | 11 | rm0316 | ds_f303_low | errata_06 |
| F3-B1 | STM32F334 | 24 | rm0364 | ds_f334 | errata_09 |
| F3-B2 | STM32F302xB/C | 21 | rm0365 | ds_f302_mid | errata_03 |
| F3-B2 | STM32F303xB/C | 23 | rm0316 | ds_f303_mid | errata_01 |
| F3-B2 | STM32F373 | 23 | rm0313 | ds_f373 | errata_00 |
| F3-B3 | STM32F302xD/E | 16 | rm0365 | ds_f302_high | errata_12 |
| F3-B3 | STM32F303xD/E | 22 | rm0316 | ds_f303_high | errata_11 |
| F3-B4 | STM32F318 | 4 | rm0366 | ds_f318 | errata_08 |
| F3-B4 | STM32F328 | 1 | rm0316 | ds_f328 | errata_10 |
| F3-B4 | STM32F358 | 3 | rm0316 | ds_f358 | errata_04 |
| F3-B4 | STM32F378 | 5 | rm0313 | ds_f378 | errata_02 |
| F3-B4 | STM32F398 | 1 | rm0316 | ds_f398 | errata_13 |

### Review boundary and implementation reuse

- RM0365 pp.62/1050 and RM0316 pp.67/1102 support preliminary 2-KiB page / DEV_ID mapping. The current extraction does not establish all five manuals' complete geometry, programming and protection semantics. RM0366 p.80 and RM0316 p.102 establish external NPOR as a distinct low-voltage review concern. No inferred package pin mapping or silicon revision admission.
- Existing F0/F1 page-geometry schema and stm32f1x source are reusable; F2 exact packet, independent profile-hash checks and registry registration provide the provider pattern. Per-cohort source/pin/electrical/errata evidence must be F3-specific. No generic family promotion.
- Second acquisition yielded only four datasheet sources with same-line SWD pin matches and no bounded errata revision matches. Temporary branch-only probe now locates PA13/PA14 table columns separately from alternate-function text and errata revision/topic pages. This output is candidate evidence, not an automatic pass or an exact pin assignment.
- Require reviewed pin table column alignment, exact usable SRAM/work area, voltage/reset/clock, REV_ID restrictions, flash geometry/protection, and exact capacity per candidate before final lock and L2 provider registration. Keep all 192 L1 until review and regression pass. No changes to production catalog, runtime, engine, driver or FPGA. Remove temporary acquisition before Gate 2.

## Gate 1 source-review disposition (2026-12-04)

The 192 exact candidates are reviewed as 168 source-only L2 admissions and 24 retained L1 (STM32F334). F334 is not a failed physical device: its marked revision Z lacks an explicit numeric REV_ID mapping in the available manufacturer evidence. RM0364 Rev4 pp.1100–1101 documents DEV_ID 0x438 and the example revision 1/1.0 = 0x1000. ES0258 Rev8 Table 1 documents marked Z without the numeric code; UM1786 Rev8 p.1136 confirms the DEV_ID but not revision mapping. Do not equate the example or another series' revision value with Z. ES0258 sections 2.1.2–2.1.4 constrain SWD, CCM and concurrent CPU/DMA flash accesses. The 24 exact keys and blocker are retained in the review lock; the host regression explicitly checks no admission. A manufacturer mapping or separately authorized exact-DUT evidence is the remaining resolution; no new physical test authorized here.

Previous exact-head Catalog PASS: run 47093193760 / job 144207246206: L0=204, L1=4177, L2=1427, L3=77, selectable=1504. Previous Engine producer run 47093193901: 9/9 jobs PASS. Prior ARMv7 consumer jobs failed on stale compile archive SHA bb4fd0e8 versus accepted e82607d4. Main `cb3123e63b3a9a71b94fb46006a5e08800cee5a7` has immutable artifact restore; the F3 workflow uses that mechanism and retains F3-specific ARMv7 noinit and exact-ICPN negative tests. Engine pins are unchanged from main. No historical x86 evidence is substituted for ARMv7 acceptance. Supplemental UM1786 and ST F373 correction receipt acquisition remains pending. Power sequencing tracked independently in #1628. No physical, runtime, deployment or published-Catalog claim.

### Supplemental source integrity and diagnostic cleanup

- The 34 original PDF byte receipts are preserved; no change to their digests. The independently reviewed UM1786 Rev8 p.1136 and ST September 2026 F373 Table 2 correction are recorded as explicit, immutable repository review facts in the Source Lock and checked by the provider. The original supplemental PDF/HTML bytes were not available to hash in this session; **RAW_BYTES_NOT_ATTESTED**. Do not represent the Git-tracked facts as an original-document SHA-256 receipt.
- Removed all branch-scoped temporary PDF acquisition and extraction diagnostics from the regular IC Support workflow. Permanent exact admission/negative tests and ARMv7 F3 noinit acceptance remain. The existing main immutable-pin restore logic is retained unchanged; source acquisition is not a dependency of regular Catalog CI.
- Gate 2 preflight remains incomplete until latest exact-head CI and source-integrity disposition are observed. The preceding source-acquisition commit returned no Actions run/checks; raw supplemental retrieval remains unverified. No Codex, merge, deployment or hardware operation.

## F334 source-only completion (2026-12-04; supersedes the earlier 24-part blocker)

ST PCN [MDG/21/12405](https://www.mouser.com/PCN/STMicroelectronics_MDG_21_12405.pdf) public product list PDF p.4 covers all 24 exact F334 ICPNs, with F303 low and F328. ST reliability report MDG-MCD-RER1802 p.5 names common die 438 and pp.9–10 identify F334R8T7/T6 test vehicles with F438CCC1 Cut 1.1. Together with RM0316 Rev10 p.1102 (die 438, Rev Z 0x1001) and ES0258 Rev8 Table 1 (F334 marked Z), this is a manufacturer same-die corroboration, not inference from DEV_ID alone or a direct F334 numeric table. Admission is limited to 0x1001; RM0364 Rev4 0x1000 example is not accepted as Z. Other revisions remain outside the reviewed scope. The PCN reviewed facts are locked; original PDF bytes are not attested. DS9994 Rev9 pp.11–12,40,73 independently confirms 16/32/64 KiB capacities, 12 KiB data SRAM, exact five package routes, 2 KiB pages, and 16-bit programming (60 us maximum, 40 ms page erase maximum). ES0258 SWD, CCM and concurrent CPU/DMA Flash constraints remain mandatory. Existing pinned CFG and stm32f1x source reused; no Engine or runtime change. Add F334 programming and 16 KiB geometry profiles; all 192 exact source-only L2 candidates now implemented. Expected Catalog projection L0=204, L1=4153, L2=1451, L3=77, selectable=1528; these are expected until exact-head CI verifies them. No physical qualification, runtime enforcement, deployment or merge. Gate 2 remains pending exact-head checks.
