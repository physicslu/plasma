# Pin Router ABI 2.0 — AXI safety contract (IP-2D)

Status: implemented on host (RTL `pl/rtl/site/site_pin_axi.sv`, C core
`software/native/pin_router/plasma_pin_router.{h,c}`). It closes IP-2C-H blocker
B1. Physical PERMIT/FAULT wiring and ARM Linux evidence belong to IP-2C-P.

## Why ABI 2.0

ABI 1.0 answered AXI `SLVERR` whenever a well-formed write was refused for a
*dynamic* reason: PERMIT low, FAULT, Site busy, native lease, or commit in
flight. On ARMv7 Linux, an `SLVERR` on a `/dev/mem` store is an imprecise
external abort or SIGBUS, not a return code. A legal write in a legal sequence
could therefore crash the PS owner because of a safety-input race it cannot
prevent.

ABI 2.0 separates the two error classes:

| Class | Cause | AXI | Effect |
| --- | --- | --- | --- |
| **Access error** | Static property of offset/value: undecoded or read-only offset, `WSTRB != 0xF`, nonzero reserved bits, COMMIT value ≠ 1, NATIVE_LOCK acquire on an Image without a native protocol | `SLVERR` | No state change; SEQ is not consumed. A correct driver never issues one. |
| **Functional / safety rejection** | Dynamic state: !SAFE, Site busy, native lease, commit in flight, lease without a good route | `OKAY` | No state change; `RESULT` records the refusal and its reason |
| **Accepted** | — | `OKAY` | Write applied; `RESULT.ACCEPTED=1` |

Identity is unchanged except VERSION: MAGIC `0x504D5558`, VERSION
`0x00020000`, CAP at 0x008, all offsets, selector encoding, the 48-bit SHADOW
packing, site count, pad count, pin assignment and safety polarity. The
SWD-v5 register ABI is not touched.

## Register access matrix

Reasons are `R_SAFETY=0x01`, `R_SITE_BUSY=0x02`, `R_NATIVE_LOCK=0x04`,
`R_INFLIGHT=0x08` (commit in flight or route FSM busy), `R_STATE=0x10` (no
successful committed route).

| Offset | Name | Access | Value check (else SLVERR) | Rejected (OKAY) when | Reset |
| --- | --- | --- | --- | --- | --- |
| 0x000 | MAGIC | RO | — | — | 504D5558 |
| 0x004 | VERSION | RO | — | — | 00020000 |
| 0x008 | CAP | RO | — | — | per build |
| 0x010 | GPIO_DIR | RW | [31:12]=0 | SAFETY, SITE_BUSY, NATIVE_LOCK, INFLIGHT | 0 |
| 0x014 | GPIO_OUT | RW | [31:12]=0 | same | 0 |
| 0x018 | GPIO_IN | RO | — | — | sampled |
| 0x01C | GPIO_OD | RW | [31:12]=0 | same | 0 |
| 0x02C | PAD_OE | RO | — | — | 0 |
| 0x030–0x038 | IRQ mask/rise/fall | RW | [31:12]=0 | never | 0 |
| 0x03C | IRQ_STATUS | RW1C | [31:12]=0 | never | 0 |
| 0x048 | COMMIT | WO | value = 1 | SAFETY, SITE_BUSY, NATIVE_LOCK, INFLIGHT | — |
| 0x04C | STATUS | RO | — | — | `SAFE` only if safe |
| 0x050 | NATIVE_LOCK | RW | [31:1]=0; acquire needs a native protocol | acquire: SAFETY, INFLIGHT, STATE; release: never | 0 |
| 0x054 | RESULT | RO | — | — | 0 |
| 0x100 | SHADOW_LO | RW | — | SITE_BUSY, NATIVE_LOCK, INFLIGHT | 0 |
| 0x104 | SHADOW_HI | RW | [31:16]=0 | same | 0 |
| 0x140/0x144 | ACTIVE | RO | — | — | 0 |

Staging SHADOW needs no PERMIT: SHADOW drives nothing until a COMMIT, and
COMMIT is safety-gated. Lease release and the IRQ registers are never
refused, so cleanup always works without PERMIT.

### STATUS (0x04C)

| Bits | Field | Meaning |
| --- | --- | --- |
| 0 | BUSY | COMMIT in flight |
| 1 | DONE | Last *accepted* COMMIT completed successfully |
| 2 | ERROR | Last accepted COMMIT failed, or safety was lost while it was in flight |
| 3 | SAFE | Synchronised effective safety = pad-guard `permit && !fault` |
| 4 | SITE_BUSY | SWD engine (or another Site user) owns the Site |
| 5 | ROUTE_VALID | Route FSM holds a configured, idle route |
| 15:8 | COMMIT_TAG | `RESULT.SEQ` of the accepted COMMIT that DONE/ERROR belong to |
| 23:16 | SAFETY_GEN | Count (mod 256) of SAFE→unsafe transitions since reset |

### RESULT (0x054)

| Bits | Field |
| --- | --- |
| 7:0 | SEQ — increments once per OKAY write (accepted or rejected) |
| 8 | ACCEPTED |
| 20:16 | REASON (nonzero exactly when !ACCEPTED) |
| 31:24 | OFFSET >> 2 of that write |
| others | reserved, 0 |

## Lifetimes and priority

- **Rejection changes nothing.** It does not change GPIO, SHADOW, lease, DONE/ERROR or COMMIT_TAG; only SEQ/RESULT move.
- **DONE/ERROR/COMMIT_TAG** change only on an accepted COMMIT (cleared/re-tagged), on its completion, or on safety loss (DONE cleared; ERROR set if a commit was in flight).
- **Safety loss has priority** over every write in the same cycle. It clears GPIO DIR/OUT/OD and the native lease, the mux clears ACTIVE/configured, and SAFETY_GEN increments. **Nothing is restored** when safety returns; a fresh owner COMMIT is required.
- **The asynchronous pad guard** (`site_pad_guard`, raw `rst_n && permit_i && !fault_i` in each IOBUF T) remains the primary barrier. STATUS.SAFE is its synchronised view, two clocks behind the raw inputs.
- **Concurrency:** one outstanding AXI transaction per direction. RESULT describes the most recent OKAY write by anyone. A driver checks that `SEQ == own_seq+1` and `OFFSET` match; anything else means a foreign writer or a lost receipt.

## Driver contract (C core)

| Outcome | Cause | C result | Poison |
| --- | --- | --- | --- |
| Transport | `write32`/`read32` failure | `IO_UNCERTAIN` | yes |
| Unknown | Missing or foreign receipt, reserved bits, ACCEPTED/REASON inconsistent | `IO_UNCERTAIN` | yes |
| Safety | REASON SAFETY, or !SAFE / SAFETY_GEN moved across a COMMIT | `SAFETY` (−15) | no |
| Functional | SITE_BUSY / NATIVE_LOCK / INFLIGHT → `BUSY`; STATE → `LEASE_STATE` | as listed | no |

- **Precheck is observability only (TOCTOU).** The receipt decides the outcome.
- **COMMIT** is issued only for the SHADOW this context fully staged and read back (`staged` guard; partial staging leads to READBACK with no COMMIT). Completion counts only if `COMMIT_TAG == own SEQ`, SAFE is set, SAFETY_GEN is unchanged since the precheck, and ACTIVE equals SHADOW. `commit_status` records the STATUS of the last successful commit.
- **Cleanup** releases the lease, sets GPIO_DIR=0 and SHADOW=0, then COMMITs only if ACTIVE is nonzero. A SAFETY refusal is not an error here, because the hardware has already cleared. The final readback decides the result.
- **SWD lifecycle** (`plasma_swd_site_route`): MODE_OFF first, then cleanup. If SAFETY_GEN differs from the engaged route's `commit_status`, release returns stage `SAFETY_LOST` with `IO_UNCERTAIN`. The PS owner then reports `SAFETY_LOST_DURING_SESSION MODE_OFF ROUTE_CLEARED` **without** the `SAFE_OFF_MODE_OFF_VERIFIED` marker, so the adapter raises TransportUnknown and the Job is UNKNOWN, never PASS.

## Compatibility

- **ABI 1.x Images fail closed.** The C core refuses major ≠ 2 (`NOT_ADMITTED`), and Root's `fpga_image_guard` identity word requires `0x00020000` (`PL_IDENTITY_MISMATCH` for a v1 router).
- The Universal Image identity namespace is `plasma-multi-v3` since IP-2E (external PERMIT/FAULT pins removed, guard inputs internal constants), so neither a v1 nor a v2 (with external pins) bitstream shares an IMAGE_ID with the current one. ABI 2.0 is unchanged. Integrity comes only from build-receipt SHA256; there is no static SHA or version allowlist and no filename dispatch.
- Legacy fixed-pin Images have no Pin Router (`site_router() → None`) and are unaffected.
- **Residual:** the SWD-v5 core still returns SLVERR on owner-sequenced mode/FIFO misuse (not external PERMIT/FAULT); its ABI is frozen and out of scope.
