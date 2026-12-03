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
