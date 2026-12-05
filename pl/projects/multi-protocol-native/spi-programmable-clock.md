# IP-4A.1 — AMD SPI programmable clock engineering candidate

Owner-approved direction: retain AMD AXI Quad SPI 3.2, fixed 100 MHz system
clock, Site-local divider register, common PS batch configuration. This first
delta is an isolated divider candidate, **not a deployed or integrated ABI**.

## D01: clock contract

PG153 [Feature Summary](https://docs.amd.com/r/en-US/pg153-axi-quad-spi/Feature-Summary)
table footnote 1 describes Standard SPI reference clock as no lower than its
AXI clock. The previous 50 MHz / 100 MHz configuration has not been physically
qualified. Do not infer correctness from timing or register-only tests.
PG153 [SPI Options](https://docs.amd.com/r/en-US/pg153-axi-quad-spi/SPI-Options)
uses a build-time ratio; Standard master, AXI4-Lite, 8-bit, one CS, FIFO 256,
ratio 2 is the candidate. PG059 [Clock Conversion](https://docs.amd.com/r/en-US/axi_interconnect/Clock-Conversion)
requires asynchronous conversion for variable clock ratios. Equal local AXI
and ext_spi_clk, Async_Clk=0 within the SPI IP, explicit asynchronous AXI
Clock Converter upstream, and a clock buffer are the candidate architecture.
No claim that every frequency or runtime change is supported before actual
AMD IP simulation and implementation.

At 100 MHz, local clock = 100 MHz/(2N), SCK = 25 MHz/N. N=1..250,
reset N=32 (781250 Hz), 100 kHz..25 MHz. PS uses ceil(25000000/requested_hz)
and rejects unsupported rates rather than exceed the requested maximum.
10 MHz -> 8.333 MHz nominal, 20 MHz -> 12.5 MHz. Actual frequency is not measured.

## D02/D03: divider candidate

The synchronous control core accepts a full 32-bit request, stores a
16-bit divisor, rejects zero, out-of-range and non-quiescent requests, and
commits on the old falling edge, preserving complete half-periods. If
quiescence is lost before commit it cancels. Reset establishes N=32.
The present `quiescent` input is an integration contract, NOT a proof of
native SPI idle. No connection to any product MMIO window yet.

Before integration: verify an explicit AXI4-Lite register interface in the
100 MHz domain; derive quiescence from existing Site ownership plus completed
AXI responses and inhibited, empty, deselected native controller. Serialize
the update against new SPI AXI requests and lease/route acquisition. Do not
reset a live converter or discard an outstanding response. A reset must obey
PG059 overlapping-reset requirements. Do not use dynamic clock changes while
a Site owns the route. Preserve SPI register map and Root/MMIO ownership,
distinguish the new image identity/capability from the previous fixed image.

## Acceptance (not yet executed)
- Host RTL: exact half-period, reset, invalid/busy requests, cancellation.
- Actual AMD XSim: single Site, SPI mode 0–3 and known JEDEC peer, N=250,32,25,5,1,
  rate changes with CS inactive, FIFO boundary and AXI response checks.
- Explicit generated-clock constraints for worst-case fastest clock; actual
  clock routing, reset/IRQ/route CDC and timing review. Do not suppress CDC or
  dedicated clock route errors to achieve a build.
- Four Site builds on XC7Z010 and XC7Z020; report LUT/FF/BRAM/BUFG, setup/hold
  and DRC; no deployment. Z7-LITE PS DDR/MIO preset remains unverified.
- PS transport/profile and Root admission integration, existing regression,
  exact-HEAD CI and Gate 2 preflight. No replacement SPI master, no Codex,
  no hardware or deployment, no merge without Gate 2.


## Integrated implementation evidence (2026-12-05)

Supersedes the initial isolated-candidate status above. At source
`99adf4c43ad61dc011faad2a813b20fbbbfa3c27`, the four-Site product BD has the Site-local divider at
0x43600000 + (Site-1)*0x10000, upstream asynchronous AXI converter,
equal local AXI/SPI reference, and route/lease/AXI idle interlock.
The original SPI aperture is unchanged. PS MMIO session and Root v4
resource admission have synthetic host regression coverage. A production
SPI Provider consuming an admitted Programming Profile has not yet been
identified in the repository; do not advertise that execution path as ready.

Actual AMD V1-V3 simulation: run 47466235204, 12753 checks, zero errors.
Routed Vivado: XC7Z020 run 47463996202 WNS +0.034 ns / WHS +0.050 ns,
XC7Z010 run 47466255941 WNS +0.334 ns / WHS +0.009 ns. LUT use is
16666/53200 and 16593/17600 respectively. Exact source host CI 19/19.
All three ZIP digests independently checked against GitHub metadata.
Both CDC reports classify 54 + 57 endpoints per SPI Site as safely timed,
with zero reported unsafe/unknown endpoints on those eight rows; dynamic
rates still rely on the asynchronous converter and explicit interlocks.
Both report four UART XIN CDC-11 critical endpoints, 48 input and 48 output
ports without external delay, and no unconstrained internal endpoints.
Both DRC reports contain 17 warnings (8 PLIO-6, 8 REQP-1617, 1 RTSTAT-10);
no DRC errors. No waiver or electrical qualification is implied.
Z7-LITE PS preset remains unverified. XC7Z010 LUT use 94.28%.
The current host-build delta additionally invokes the existing Root Bundle
verifier on actual programmable PYNQ-Z2 output; that new execution is
pending. No hardware access, deployment, or merge.
