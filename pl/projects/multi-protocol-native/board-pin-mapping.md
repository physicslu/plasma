# Z7-LITE R11 board-to-DIB mapping

Owner-approved Phase 1 mapping; source reference [Microphase R11 GPIO tables](https://fpga-docs.microphase.cn/en/latest/DEV_BOARD/Z7-LITE/Z7-Lite_Reference_Manual.html). Applies to XC7Z010CLG400-1 candidate. Confirm physical PCB revision before manufacturing. JP1 and JP2 each have 40 contacts with 36 GPIO; contacts 11/12 are 5V/GND, 29/30 are 3V3/GND. Do not route supplies to FPGA pads. Do not use JP1 39/40 (T12/U12, board-shared).

| Logical | Site 1 JP1 contact / pad | Site 2 JP1 contact / pad | Site 3 JP2 contact / pad | Site 4 JP2 contact / pad |
| --- | --- | --- | --- | --- |
| PIO0 | 1 / N17 | 17 / W14 | 1 / L16 | 17 / H16 |
| PIO1 | 2 / P18 | 18 / Y14 | 2 / L17 | 18 / H17 |
| PIO2 | 3 / R16 | 19 / V16 | 3 / H15 | 19 / G19 |
| PIO3 | 4 / R17 | 20 / W16 | 4 / G15 | 20 / G20 |
| CIO0 | 5 / T16 | 21 / T17 | 5 / F16 | 21 / J18 |
| CIO1 | 6 / U17 | 22 / R18 | 6 / F17 | 22 / H18 |
| CIO2 | 7 / W18 | 23 / V12 | 7 / E18 | 23 / K16 |
| CIO3 | 8 / W19 | 24 / W13 | 8 / E19 | 24 / J16 |
| CIO4 | 9 / Y18 | 25 / T14 | 9 / B19 | 25 / C20 |
| CIO5 | 10 / Y19 | 26 / T15 | 10 / A20 | 26 / B20 |
| CIO6 | 13 / Y16 | 27 / T11 | 13 / D19 | 27 / G17 |
| CIO7 | 14 / Y17 | 28 / T10 | 14 / D20 | 28 / G18 |
| PERMIT | 15 / V17 | 31 / V15 | 15 / E17 | 31 / L19 |
| FAULT | 16 / V18 | 32 / W15 | 16 / D18 | 32 / L20 |

Generated XDC: 3.3V LVCMOS, PERMIT pulldown, FAULT pullup. External DIB default-safe drive/isolation required independently of weak FPGA pulls. PERMIT/FAULT are active-high inputs, not DUT pins and not a replacement for power control. 56 PL pins for four Sites, 14 independent spare GPIO after excluding two shared pins. First one or two Sites use the same prefix of this map; no protocol-dependent physical remapping. PYNQ-Z2 mapping is unchanged. IDC 20-pin logical contract remains separate: 12 digital, 4 power/reference, 4 GND; final numbered IDC contacts remain TBD. No electrical/HIL, board revision, PS7 DDR/MIO preset or timing signoff implied.
