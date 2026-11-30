# PPU Site Interface v1.0

Status: owner-approved logical baseline (2026-11-29); Phase 0 documentation only. Physical pin assignment and electrical qualification TBD. Extends [ADR-0009](../adr/0009-open-programming-platform.md) and [ADR-0006](../adr/0006-independent-swd-engine-and-future-gpio-bus.md); does not change the current Z2 SWD-v5 board wiring.

## Engine-to-DIB / adapter connector

One keyed 2x10 IDC, 2.54 mm connector per Site. Ribbon cable nominal 1.27 mm conductor pitch; exact part, gauge, length, current rating and orientation drawing TBD. The following are logical resources, NOT numbered connector contacts or FPGA package pads.

| Resource | Count | Function |
| --- | ---: | --- |
| PIO0..3 | 4 | Primary programming group |
| CIO0..3 | 4 | Control A / secondary protocol |
| CIO4..7 | 4 | Control B / GPIO or secondary protocol |
| VDD1 | 1 | Primary DUT supply |
| VDD2 | 1 | Reserved second DUT supply |
| VAUX_3V3 | 1 | Adapter management supply |
| VIO_REF | 1 | I/O reference; direction and limits TBD |
| GND | 4 | Common return and signal reference |
| Total | 20 | 12 digital, 4 power/reference, 4 ground |

HV VPP uses a separate interface. No HV on the 20-pin LV connector. No independent remote-sense contact is allocated. Final numbered pinout must be reviewed against return paths, crosstalk, connector orientation and board constraints before hardware fabrication. No compatibility with ARM 20-pin JTAG or other commercial 20-pin pinouts is implied.

## Digital routing

The three groups are logical; ownership and routing are per pin, not group-exclusive. Unused protocol pins may be GPIO if electrically admitted. Each pin has at most one active output owner; inputs may be observed only under the resource contract. Support input, output, high impedance, and open-drain (drive low or release, never push-pull high on I2C). Default and failed/reset/unconfigured state must be electrically safe; use hardware isolation/OE defaults, not a Linux-only assumption. Break-before-make: quiesce engines, disable drive, switch route, validate power and direction, then enable. No live route mutation that conflicts with an admitted active operation. Exact mux register map and pad implementation TBD.

Example logical allocation (not fixed wiring):

| Use | PIO0..3 | CIO0..3 | CIO4..7 | Free GPIO |
| --- | --- | --- | --- | ---: |
| SWD + UART | SWCLK, SWDIO, free, free | TX, RX, free, free | all free | 8 |
| SWD + I2C | SWCLK, SWDIO, free, free | SCL, SDA, free, free | all free | 8 |
| SWD + DUT I2C + adapter I2C + reset/boot | SWCLK, SWDIO, NRST, BOOT | SCL, SDA, free, free | ID_SCL, ID_SDA, free, free | 4 |
| SPI + UART + reset/ISP/nIRQ | SCK, MOSI, MISO, CS | TX, RX, free, free | NRST, ISP, nIRQ, free | 3 |

Counts exclude power and optional SWO/flow control. A group assignment does not prove the necessary independent engines are present; two independent simultaneous I2C buses require two independently usable controllers or a separate management interface. Shared buses need address/isolation validation; do not connect DUT and adapter buses by default.

## Electrical and management boundary

- VDD1 planning target 1.2–5.5 V, up to 300 mA per Site; not measured capability. VDD2 voltage/current, independent regulation or sequencing, VIO_REF direction, allowable voltage differences, AUX current, protection and rail discharge TBD. Never drive DUT rails from PL pins. DIB owns regulation, level shifting, fault protection and safe discharge per ADR-0009.
- Management EEPROM identifies adapter before DUT power-on; VAUX_3V3 powers management circuitry independently. No DUT back-power via pull-ups, ESD paths, translators or VIO_REF. EEPROM bus topology (dedicated management I2C vs leased CIO pins), address, schema/version, CRC, write policy and identity binding TBD. CRC detects corruption, not authenticity. Missing/invalid identity is not proof of compatibility.
- Power control, power-good/fault, reset ownership and level-shifter OE are internal management functions, not additional promised connector GPIO. Preserve SiteSafetyControl semantics. Never claim electrical SAFE_OFF from SWD mode-off alone.
- First implementation four Sites (48 DUT digital signals); future eight (96). Internal controls and independent management wiring are additional; board/package/bank availability, voltage standards, cable return path and low-voltage drop remain to be checked. Four Sites do not imply eight or a single-image fit.

See [protocol specification](programming-interface-spec-v1.md), [integration](fpga-ip-integration-spec-v1.md) and [verification](fpga-ip-verification-plan-v1.md). No RTL, PCB, hardware or deployment authorization in this document.

## Board-to-DIB mapping (Phase 1)

The owner-approved Z7-LITE R11 symmetric 56-PL-pin mapping is recorded in [board pin mapping](../../pl/projects/multi-protocol-native/board-pin-mapping.md). These are development-board contacts, NOT the standard IDC contacts. PERMIT/FAULT are separate DIB-to-FPGA safety inputs, not additional IDC pins. The final numbered IDC 1–20 assignment and DIB electrical sign-off remain separate, pending hardware design. Existing PYNQ-Z2 SWD pair locations unchanged.
