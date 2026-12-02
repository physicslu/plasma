# Programming Interface Specification v1

Status: Phase 0 design baseline; implementation and installed capability NOT_VERIFIED. See [Site Interface](ppu-site-interface-v1.md). Use AMD Native IP first for UART, SPI and I2C; retain the existing independent SWD-v5 engine and native OpenOCD route.

| Protocol | Reference IP / guide | Initial implementation |
| --- | --- | --- |
| SWD | PLASMA independent SWD-v5 | Existing unchanged; extension separate |
| UART | AXI UART 16550 v2.0 / PG143 | Four independent Site instances |
| SPI | AXI Quad SPI v3.2 / PG153 | Four independent master instances, Standard SPI, non-XIP |
| I2C | AXI IIC v2.1 / PG090 | Four independent master instances |
| JTAG / CAN / USB | Future | No implementation claim |

Versions are reference guide versions, actual Vivado VLNV/build and platform support TBD. Four instances per new protocol are the target, not a commitment to all in one bitstream. Same-Site concurrency requires the relevant instances simultaneously resident.

## UART

| Parameter | Reference IP capability | Setting boundary |
| --- | --- | --- |
| Baud | integer divisor, reference clock / (16 * divisor) | Runtime, actual clock and error checked |
| Frame | 5/6/7/8 data bits; one start; LSB first | Runtime data bits |
| Stop | 1; 1.5 for 5-bit; 2 for 6–8-bit | Runtime |
| Parity | none, odd, even; stick parity hardware | Runtime; mark/space only if driver proven |
| FIFO | 16-byte TX and RX; RX thresholds 1/4/8/14 | Depth fixed, control runtime |
| Error / break | framing, parity, overrun, break | Report via driver |
| Flow control | none baseline; RTS/CTS optional | Driver/pad capability required |
| Reference clock | internal or configured external clock | Build-time |

115200 and 1 Mbps are candidate operating points, not promised rates; clock divisor error, DUT tolerance and Linux TTY support (including non-standard baud and stop/parity combinations) must be checked. At 1 Mbps 8N1 a 16-byte FIFO can fill in 160 us; four-Site RX stress and interrupt service evidence required. No assumed DMA or deeper native FIFO.

## SPI

| Parameter | Baseline / capability | Setting boundary |
| --- | --- | --- |
| Mode | 0–3, CPOL/CPHA | Runtime |
| Role / protocol | Master, Standard SPI | Build configuration |
| SCK | ext_spi_clk / configured frequency ratio | Fixed per image; value TBD |
| Word | 8-bit baseline (native alternative widths not promised) | Build-time |
| Bit order | MSB/LSB where supported | Runtime; driver evidence |
| CS | active low; manual/automatic native control | Build count, runtime selection |
| FIFO | native 16 or 256 elements | Build-time; choice TBD |
| CS setup/hold/inactive, inter-word delay | Device-dependent; no general programmable timing promise | Measure or reject |
| Timeout, optional nIRQ | Host deadline; GPIO if allocated | Runtime |

No custom programmable divider in Phase 1. Fixed SCK must meet the exact device's max, any min, tolerance, CS and timing/timeout constraints. Slower is not universally safe. Unsupported timing combinations must not be silently accepted. Dual/Quad, XIP, SPI slave and DMA are out of initial scope.

## I2C

| Parameter | Reference capability | Setting boundary |
| --- | --- | --- |
| Bus speed | Standard 100 kHz, Fast 400 kHz, Fast-mode Plus up to 1 MHz | Build default; timing-register hardware capability does not imply runtime Linux API |
| Address | 7-bit baseline; 10-bit if configured and supported | Transaction / build capability |
| START/STOP, repeated START, ACK/NACK | Native protocol | Transaction |
| SCL stretch low | Honor actual SCL release, native synchronization/throttling | Hardware behavior; not normal tLOW |
| Timing | TSUSTA, TSUSTO, THDSTA, TSUDAT, TBUF, THIGH, TLOW, THDDAT | Hardware registers; owner driver integration needed |
| FIFO | 16-byte TX/RX | Fixed |
| SDA/SCL filter | Configurable core parameters | Build-time |
| Stretch / transfer timeout | Bounded host/driver deadline; separate from tLOW | Runtime policy, value TBD |

Bus lines open-drain with suitable pull-ups and bidirectional translation; no push-pull high. Bus stuck low, NACK, arbitration loss and recovery must be observable and bounded. No assumption of automatic bus recovery, 3.4 MHz High-speed or 5 MHz Ultra-fast support. No direct register writes behind an active kernel driver.

## Manufacturer sources (consulted 2026-11-29)

- [PG143 LCR](https://docs.amd.com/r/en-US/pg143-axi-uart16550/Line-Control-Register), [core overview](https://docs.amd.com/r/en-US/pg143-axi-uart16550/Core-Overview).
- [PG153 Standard SPI](https://docs.amd.com/r/en-US/pg153-axi-quad-spi/Standard-SPI-Mode), [frequency ratio](https://docs.amd.com/r/en-US/pg153-axi-quad-spi/Setting-the-Frequency-Ratio-Parameter), [features](https://docs.amd.com/r/en-US/pg153-axi-quad-spi/Features).
- [PG090 IIC parameters](https://docs.amd.com/r/en-US/pg090-axi-iic/IIC-Parameters), [register map](https://docs.amd.com/r/en-US/pg090-axi-iic/Register-Space), [electrical characteristics](https://docs.amd.com/r/en-US/pg090-axi-iic/IIC-Protocol-and-Electrical-Characteristics).

Exact IP configuration, Linux driver behavior, and measured capability are later verification evidence, not inferred from the guides.

## Clock configuration boundary (normative, Phase 1)

Protocol Reference Clock and AXI clock are FPGA image build-time engineering configuration, not end-user or Programming Profile inputs. Users may select only protocol operating parameters supported by the qualified image and driver (UART baud, SPI SCK, I2C bus speed); they must not change PL clocks or request unsupported speeds. Standard SPI Phase 1 SCK is fixed per image; reject a profile whose required speed/timing is incompatible rather than silently round or rewrite the clock. Future runtime speed selection requires an explicitly supported divider/driver contract. Reference-clock selection and exceptions follow the [FPGA clock design rule](fpga-ip-integration-spec-v1.md#clock-design-rule-phase-1). The 50 MHz SPI reference and nominal 781250 Hz SCK are engineering configuration, not a measured device capability.
