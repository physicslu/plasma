# STM32F7 L1-to-L2 Qualification — Gate 1

Owner approved 2026-12-04. Baseline a409c55e5d3e4cdf6555423d2518d1298c866c3c. ChatGPT Direct, Host-only, reuse pinned F2/F4 driver and provider pattern; no new framework, Engine recompilation, Codex, merge, deployment or hardware. All 173 candidates: B1 53, B2 54, B3 66. Source packet: `data/ic-support/research/stm32f7-qualification-candidates-v1.json`. 82 ST open-pin-data XML identities uniquely match all exact commercial records, tree pinned at 45c04599e2e0a788c5ed9b6218dc5a28a36041f7; only entries with observed content may be treated as read. Initial source extraction is incremental, not admission.

| Batch | DEV_ID | Reviewed revision evidence | Sector geometry |
|---|---|---|---|
| B1 | 0x452 | ES0360 Rev 5 Table 2: 0x1000 | RM0431 16/64/128 KiB |
| B2 | 0x449 | ES0290 Rev 7 Table 2: 0x1001 | RM0385 Rev 9 32/128/256 KiB |
| B3 | 0x451 | ES0334 Rev 9 Table 2: 0x1000/0x1001 | RM0410 Rev 5 Tables 3–6; single 32/128/256 KiB; dual 16/64/128 KiB |

Official PDFs viewed, raw-byte integrity not attested. F730/F750 64 KiB boundaries differ. Read actual STM32F7 CFG and stm32f2x driver at 5088db4c; driver fallback/override capacity must not be authority. nDBANK, SNB encoding, WRP pairs, cache/TCM work area and exact package SWD mapping still require review. No L2 promotion until the qualification Provider and regressions complete. Gate 2 NOT READY.

Sources:
- https://www.st.com/resource/en/errata_sheet/es0360-stm32f72xxx-and-stm32f73xxx-device-limitations-stmicroelectronics.pdf
- https://www.st.com/resource/en/errata_sheet/es0290-stm32f74xxx-and-stm32f75xxx-device-limitations-stmicroelectronics.pdf
- https://www.st.com/resource/en/errata_sheet/es0334-stm32f76xxx-and-stm32f77xxx-device-errata-stmicroelectronics.pdf
- https://www.st.com/resource/en/reference_manual/dm00124865-stm32f7-series-reference-manual-stmicroelectronics.pdf
- https://www.st.com/resource/en/reference_manual/rm0410-stm32f76xxx-and-stm32f77xxx-advanced-armbased-32bit-mcus-stmicroelectronics.pdf
- https://github.com/STMicroelectronics/STM32_open_pin_data/tree/45c04599e2e0a788c5ed9b6218dc5a28a36041f7/mcu
