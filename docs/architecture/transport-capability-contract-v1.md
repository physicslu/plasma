# Transport Capability Contract v1 — design extension

Status: Phase 0 semantic contract, NOT an implemented schema or API. Extend existing [OPF](opf-architecture.md), [Programming Profile v2](opf-programming-profile-v2-provider-neutral.md) and [OPP Common map](opp-fpga-register-map-v1.md); do not add a parallel Provider registry, Profile format, scheduler, safety gate or universal OPF dependence on PPU/AMD. Existing strict schemas/wire formats remain unchanged.

## Authority and compatibility

Profile expresses device/procedure requirements; Provider owns its options schema and protocol behavior; verified installed Site/image/driver advertises supported capabilities. Manufacturer electrical facts stay referenced from existing baseline. A PPU derives effective Profile, capability snapshot and Plan from its verified Active Set/Job Binding; Controller preview is advisory until PPU re-derives. Stable one-based Site IDs, immutable Batch revision and image reservation, digest and receipt rules remain existing authorities.

Future implementation must represent, using the existing extension seams (exact field names/version TBD):

| Capability | Required facts |
| --- | --- |
| Identity | Board/HW revision, image id/hash, ABI, implementation/IP configuration, driver identity, Site |
| Transport | Protocol, role, supported modes, word/frame options, real rate or supported discrete rates and tolerance, FIFO, runtime/build mutability |
| Routing | Per-pin allowed function/direction/OE/open-drain, available concurrent engine instances and route conflicts |
| Timing | SPI CS/setup/hold/delay constraints; I2C timing/stretch/deadline; UART divisor error/flow control |
| Power/adapter | Available rails/ranges/limits, power-source ownership, management ID binding and verified electrical constraints |
| Outcome | Unsupported/unknown vs supported, evidence identity; no implicit default from reservation or IP name |

A fixed SPI example: image nominal SCK 1 MHz (illustration only), DUT max 2 MHz -> frequency upper-bound check passes, not overall compatibility. DUT max 400 kHz -> refuse. DUT min 1.5 MHz -> refuse. Include actual clock tolerance, mode/word/bit order and measured CS/transaction constraints; neither requested speed nor driver success proves actual speed.

For SWD + UART or I2C require simultaneously present independent resources, disjoint output routes, supported electrical states and valid leases. Unused PIO/CIO may be GPIO only if the implementation actually advertises routing and direction. Dual isolated I2C buses require two independently usable controllers; address uniqueness alone does not prove isolation or parallel operation. Management transactions must not bypass active operation ownership.

## Admission and outcomes

Reject unsupported or unknown required capabilities before drive/power/programming, through existing Plan/PPU admission and error mechanisms. Missing optional capability remains absent. Do not invent error enums or new wire fields in this document. Re-derive at PPU, compare pinned image and adapter/resource identity, check exact transport constraints and safety, then acquire existing ownership. Prevent profile edits or routing changes from mutating an admitted Batch. Preserve bounded timeout, cancellation, SAFE_OFF verification, recovery/seal and OUTCOME_UNKNOWN no-blind-resend. No fallback to an unrelated transport or a retired engine.

Example candidate only: NXP SPSDK/blhost over UART uses an admitted tty; SPI/I2C may need a supported host transport integration. Do not assume the vendor CLI natively consumes Linux spidev/i2c-dev or qualifies a specific MCU. Separate vendor protocol/Provider qualification from IP capability. [ADR-0002](../adr/0002-openocd-software-qualified-catalog-visibility.md) remains sole Catalog level authority: no L2 from IP presence, no L3 from mocks and no Catalog level grants execution authority.

Verification cases: valid fixed-clock request, too-fast/too-slow DUT, missing engine, unavailable driver option, conflicting output route, different image/adapter, active-Batch mutation, timeout and safe release. Exact schema changes and implementation are later work.
