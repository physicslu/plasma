"""Host-only AXI transaction tests of site_pin_axi (Pin Router ABI 2.0).

Raw AXI4-Lite stimulus, no C driver: the Register Access Matrix (which
writes are ACCESS errors -> SLVERR, which are functional rejections -> AXI
OKAY + RESULT receipt with no state change) and the AXI-phase races
(R02 between AW and W, R03 after acceptance, R17 under B backpressure).
No physical MMIO.
"""
import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, Timer

OKAY, SLVERR = 0, 2
STATUS, RESULT = 0x4C, 0x54
SAFE, SITE_BUSY_BIT, ROUTE_VALID = 0x8, 0x10, 0x20
R_SAFETY, R_SITE_BUSY, R_LOCK, R_INFLIGHT, R_STATE = 1, 2, 4, 8, 16
STATE_REGS = (0x10, 0x14, 0x1C, 0x30, 0x34, 0x38, 0x3C, 0x50, 0x100, 0x104, 0x140, 0x144)


async def tick(d):
    await RisingEdge(d.clk)
    await Timer(1, units="ns")


async def write(d, addr, data, strobe=15, data_first=False, expected=OKAY):
    """Sequential AW/W phases with BVALID/BRESP stability under backpressure."""
    d.awaddr.value = addr
    d.wdata.value = data
    d.wstrb.value = strobe
    for valid, ready in (("wvalid", "wready"), ("awvalid", "awready")) if data_first else \
            (("awvalid", "awready"), ("wvalid", "wready")):
        assert int(getattr(d, ready).value)
        getattr(d, valid).value = 1
        await tick(d)
        getattr(d, valid).value = 0
        await tick(d)
    for _ in range(12):
        if int(d.bvalid.value):
            break
        await tick(d)
    assert int(d.bvalid.value) == 1
    for _ in range(3):
        assert int(d.bresp.value) == expected, (hex(addr), int(d.bresp.value))
        assert int(d.bvalid.value) == 1
        await tick(d)
    d.bready.value = 1
    await tick(d)
    d.bready.value = 0


async def fast_write(d, addr, data, strobe=15):
    """AW and W together, BREADY high: the shortest legal transaction."""
    await FallingEdge(d.clk)
    d.awaddr.value, d.wdata.value, d.wstrb.value = addr, data, strobe
    d.awvalid.value = d.wvalid.value = d.bready.value = 1
    aw = w = False
    for _ in range(20):
        await Timer(1, units="ns")
        aw = aw or (int(d.awvalid.value) and int(d.awready.value))
        w = w or (int(d.wvalid.value) and int(d.wready.value))
        b, resp = int(d.bvalid.value), int(d.bresp.value)
        await FallingEdge(d.clk)
        if aw:
            d.awvalid.value = 0
        if w:
            d.wvalid.value = 0
        if b:
            d.bready.value = 0
            return resp
    raise AssertionError("write timeout")


async def read(d, addr, expected=OKAY):
    d.araddr.value = addr
    d.arvalid.value = 1
    await Timer(1, units="ns")
    assert int(d.arready.value)
    await tick(d)
    d.arvalid.value = 0
    assert int(d.rvalid.value)
    value = int(d.rdata.value)
    for _ in range(3):
        assert int(d.rvalid.value)
        assert int(d.rdata.value) == value
        assert int(d.rresp.value) == expected
        await tick(d)
    d.rready.value = 1
    await tick(d)
    d.rready.value = 0
    return value


async def start(d):
    cocotb.start_soon(Clock(d.clk, 10, units="ns").start())
    for name in ("rst_n", "permit", "fault", "site_busy", "awaddr", "awvalid", "wdata", "wstrb",
                 "wvalid", "bready", "araddr", "arvalid", "rready", "engine_out", "engine_oe",
                 "pad_in", "clock_pending"):
        getattr(d, name).value = 0
    await tick(d)
    d.rst_n.value = 1
    d.permit.value = 1
    await tick(d)


def receipt(value):
    return {"seq": value & 0xFF, "accepted": bool(value & 0x100),
            "reason": (value >> 16) & 0x1F, "offset": (value >> 24) << 2,
            "reserved": value & 0x00E0FE00}


async def snapshot(d):
    return {a: await read(d, a) for a in STATE_REGS}


async def check_receipt(d, before_seq, offset, accepted, reason=0):
    r = receipt(await read(d, RESULT))
    assert r == {"seq": (before_seq + 1) & 0xFF, "accepted": accepted, "reason": reason,
                 "offset": offset, "reserved": 0}, (hex(offset), r)
    return r["seq"]


async def commit_route(d, route):
    await write(d, 0x100, route & 0xFFFFFFFF)
    await write(d, 0x104, route >> 32)
    await write(d, 0x48, 1)
    for _ in range(8):
        if not (await read(d, STATUS)) & 1:
            break


@cocotb.test()
async def register_transactions(d):
    """Baseline datapath, ACCESS errors stay SLVERR, IRQ and safety clear."""
    await start(d)
    assert await read(d, 0) == 0x504D5558
    assert await read(d, 4) == 0x00020000                    # T01 ABI 2.0
    assert await read(d, RESULT) == 0                        # reset receipt
    status = await read(d, STATUS)
    assert status == SAFE, hex(status)                       # T03 reset state
    await write(d, 0x10, 1, data_first=True)
    await write(d, 0x14, 1)
    await write(d, 0x100, 1)
    await write(d, 0x48, 1)
    status = await read(d, STATUS)
    assert status & 0x3F == (0x2 | SAFE | ROUTE_VALID), hex(status)
    assert (status >> 8) & 0xFF == 4                         # COMMIT was the 4th write
    assert await read(d, 0x140) == 1
    assert int(d.pad_oe.value) == 1 and int(d.pad_out.value) == 1
    # T15/T14: ACCESS errors keep SLVERR and do not consume a receipt.
    seq = receipt(await read(d, RESULT))["seq"]
    await write(d, 0x14, 0, strobe=1, expected=SLVERR)       # WSTRB != F
    await write(d, 0x101, 0, expected=SLVERR)                # undecoded
    await write(d, 0x140, 0, expected=SLVERR)                # read-only ACTIVE
    await write(d, RESULT, 0, expected=SLVERR)               # read-only RESULT
    await write(d, STATUS, 0, expected=SLVERR)               # read-only STATUS
    await write(d, 0x14, 0x1000, expected=SLVERR)            # reserved bits
    await write(d, 0x48, 2, expected=SLVERR)                 # COMMIT != 1
    await write(d, 0x50, 2, expected=SLVERR)                 # lease reserved bits
    await write(d, 0x104, 0x10000, expected=SLVERR)          # SHADOW_HI reserved
    await read(d, 0x1000, expected=SLVERR)
    assert receipt(await read(d, RESULT))["seq"] == seq
    assert await read(d, 0x14) == 1
    # Illegal (duplicate) route: COMMIT accepted, completes with ERROR.
    await write(d, 0x100, 0x22)
    await write(d, 0x48, 1)
    status = await read(d, STATUS)
    assert status & 0x7 == 0x4 and await read(d, 0x140) == 1
    await write(d, 0x30, 2)
    await write(d, 0x34, 2)
    await write(d, 0x38, 2)
    d.pad_in.value = 2
    for _ in range(4):
        await tick(d)
    assert await read(d, 0x3c) == 2
    assert int(d.irq.value) == 1
    await write(d, 0x3c, 2)
    assert int(d.irq.value) == 0
    d.pad_in.value = 0
    for _ in range(4):
        await tick(d)
    assert int(d.irq.value) == 1
    gen = (await read(d, STATUS)) >> 16 & 0xFF
    d.fault.value = 1
    await Timer(1, units="ns")
    assert int(d.pad_oe.value) == 0
    await tick(d)
    d.fault.value = 0
    assert await read(d, 0x140) == 0
    assert await read(d, 0x10) == 0
    status = await read(d, STATUS)
    assert (status >> 16) & 0xFF == gen + 1 and not status & 0x2 and status & SAFE


@cocotb.test()
async def register_access_matrix(d):
    """D01 matrix: every state-dependent write -> AXI OKAY, receipt with the
    exact reason, and no register change (T05-T13, T16)."""
    await start(d)
    await commit_route(d, 0x1 | (4 << 4))    # pad0 GPIO, pad1 UART TX
    await write(d, 0x14, 0x1)
    await write(d, 0x10, 0x1)                # GPIO output driven
    assert int(d.pad_oe.value) & 1
    cases = (  # (offset, value)
        (0x10, 0x3), (0x14, 0x3), (0x1C, 0x3), (0x48, 1), (0x50, 1), (0x100, 0x5), (0x104, 0x1))
    gating = {0x10: R_SAFETY | R_SITE_BUSY | R_LOCK | R_INFLIGHT,
              0x14: R_SAFETY | R_SITE_BUSY | R_LOCK | R_INFLIGHT,
              0x1C: R_SAFETY | R_SITE_BUSY | R_LOCK | R_INFLIGHT,
              0x48: R_SAFETY | R_SITE_BUSY | R_LOCK | R_INFLIGHT,
              0x50: R_SAFETY | R_INFLIGHT | R_STATE,
              0x100: R_SITE_BUSY | R_LOCK | R_INFLIGHT,
              0x104: R_SITE_BUSY | R_LOCK | R_INFLIGHT}

    # Native lease held (T08): GPIO/COMMIT/SHADOW refused, lease re-acquire OK.
    await write(d, 0x50, 1)
    assert int(d.native_lock.value) == 1
    before = await snapshot(d)
    for off, val in cases:
        if off == 0x50:
            continue
        seq = receipt(await read(d, RESULT))["seq"]
        await write(d, off, val)                                  # AXI OKAY
        await check_receipt(d, seq, off, False, gating[off] & R_LOCK)
    assert await snapshot(d) == before
    await write(d, 0x50, 0)

    # Site busy (T07): SWD engine owns the Site.
    d.site_busy.value = 1
    await tick(d)
    assert (await read(d, STATUS)) & SITE_BUSY_BIT
    before = await snapshot(d)
    for off, val in cases:
        seq = receipt(await read(d, RESULT))["seq"]
        await write(d, off, val)
        accepted = not (gating[off] & R_SITE_BUSY)
        await check_receipt(d, seq, off, accepted, 0 if accepted else R_SITE_BUSY)
        if accepted:          # lease acquire is not site_busy-gated (unchanged)
            assert off == 0x50
            await write(d, 0x50, 0)
            before = await snapshot(d)
    assert await snapshot(d) == before
    d.site_busy.value = 0
    await tick(d)

    # PERMIT low (T05) and FAULT high (T06): safety-gated writes refused.
    for pin, level in (("permit", 0), ("fault", 1)):
        await commit_route(d, 0x1 | (4 << 4))
        getattr(d, pin).value = level
        await tick(d)
        assert int(d.pad_oe.value) == 0
        status = await read(d, STATUS)
        assert not status & SAFE and not status & 0x2
        before = await snapshot(d)
        for off, val in cases:
            seq = receipt(await read(d, RESULT))["seq"]
            await write(d, off, val)
            reason = gating[off] & (R_SAFETY | R_STATE)
            if off == 0x50:
                reason = R_SAFETY | R_STATE      # DONE was cleared by the loss
            await check_receipt(d, seq, off, reason == 0, reason)
            if reason == 0:
                assert off in (0x100, 0x104)     # staging needs no PERMIT
                before = await snapshot(d)
        assert await snapshot(d) == before
        assert int(d.pad_oe.value) == 0 and int(d.native_lock.value) == 0
        getattr(d, pin).value = 1 - level
        await tick(d)
        await tick(d)
        assert int(d.pad_oe.value) == 0          # T22 no automatic restore
        assert await read(d, 0x140) == 0

    # Lease without a DONE commit (T13): STATE.
    seq = receipt(await read(d, RESULT))["seq"]
    await write(d, 0x50, 1)
    await check_receipt(d, seq, 0x50, False, R_STATE)
    assert int(d.native_lock.value) == 0
    # Release is always accepted.
    seq = receipt(await read(d, RESULT))["seq"]
    await write(d, 0x50, 0)
    await check_receipt(d, seq, 0x50, True)


@cocotb.test()
async def inflight_rejection_preserves_commit_result(dut):
    """T09/T10/T11/T19/T20: writes landing while the commit FSM is in flight
    are rejected with OKAY, never touch DONE/ERROR or the COMMIT_TAG."""
    d = dut
    await start(d)
    await write(d, 0x100, 0x1)
    await write(d, 0x104, 0x0)
    for off, val in ((0x48, 1), (0x100, 0x5), (0x104, 0x1), (0x10, 0x1), (0x50, 1)):
        assert await fast_write(d, 0x48, 1) == OKAY
        assert await fast_write(d, off, val) == OKAY
        r = receipt(await read(d, RESULT))
        assert not r["accepted"] and r["reason"] & R_INFLIGHT and r["offset"] == off, (hex(off), r)
        status = await read(d, STATUS)
        assert status & 0x7 == 0x2, hex(status)          # first COMMIT completed DONE
        assert (status >> 8) & 0xFF == (r["seq"] - 1) & 0xFF   # tag = the COMMIT
        assert await read(d, 0x140) == 1 and await read(d, 0x100) == 1
        assert await read(d, 0x10) == 0 and int(d.native_lock.value) == 0


@cocotb.test()
async def axi_phase_safety_races(dut):
    """R02 safety drops between AW and W; R03 drops after both are held but
    before the write executes; R17 drops while BVALID is back-pressured.
    The decision is taken atomically at execution; BRESP never changes."""
    d = dut
    await start(d)
    await commit_route(d, 0x1)
    # R02: AW accepted, PERMIT drops, then W.
    seq = receipt(await read(d, RESULT))["seq"]
    d.awaddr.value, d.awvalid.value = 0x10, 1
    await tick(d)
    d.awvalid.value = 0
    d.permit.value = 0
    await tick(d)
    d.wdata.value, d.wstrb.value, d.wvalid.value = 0x1, 0xF, 1
    await tick(d)
    d.wvalid.value = 0
    await tick(d)
    assert int(d.bvalid.value) and int(d.bresp.value) == OKAY
    d.bready.value = 1
    await tick(d)
    d.bready.value = 0
    await check_receipt(d, seq, 0x10, False, R_SAFETY)
    assert await read(d, 0x10) == 0 and int(d.pad_oe.value) == 0
    d.permit.value = 1
    await tick(d)
    await tick(d)
    await commit_route(d, 0x1)
    # R03: AW and W both accepted on the same edge; FAULT rises before the
    # edge on which the buffered write executes.
    seq = receipt(await read(d, RESULT))["seq"]
    d.awaddr.value, d.wdata.value, d.wstrb.value = 0x10, 0x1, 0xF
    d.awvalid.value = d.wvalid.value = 1
    await tick(d)                                        # handshake edge
    d.awvalid.value = d.wvalid.value = 0
    assert not int(d.bvalid.value)                       # not executed yet
    d.fault.value = 1
    await tick(d)                                        # execution edge
    assert int(d.bvalid.value) and int(d.bresp.value) == OKAY
    d.bready.value = 1
    await tick(d)
    d.bready.value = 0
    await check_receipt(d, seq, 0x10, False, R_SAFETY)
    assert await read(d, 0x10) == 0 and int(d.pad_oe.value) == 0
    d.fault.value = 0
    await tick(d)
    await tick(d)
    await commit_route(d, 0x1)
    # R17: GPIO_DIR accepted, then FAULT while BVALID is held (BREADY low).
    seq = receipt(await read(d, RESULT))["seq"]
    d.awaddr.value, d.wdata.value, d.wstrb.value = 0x10, 0x1, 0xF
    d.awvalid.value = d.wvalid.value = 1
    await tick(d)
    d.awvalid.value = d.wvalid.value = 0
    for _ in range(2):
        await tick(d)
    assert int(d.bvalid.value) and int(d.bresp.value) == OKAY
    assert int(d.pad_oe.value) == 1                      # accepted and driving
    d.fault.value = 1
    await Timer(1, units="ns")
    assert int(d.pad_oe.value) == 0                      # guard first
    for _ in range(3):
        await tick(d)
        assert int(d.bvalid.value) and int(d.bresp.value) == OKAY
    d.bready.value = 1
    await tick(d)
    d.bready.value = 0
    await check_receipt(d, seq, 0x10, True)              # it WAS accepted
    status = await read(d, STATUS)
    assert not status & SAFE and not status & 0x2
    assert await read(d, 0x10) == 0                      # safety cleared it
    d.fault.value = 0
    for _ in range(3):
        await tick(d)
    assert await read(d, 0x10) == 0 and int(d.pad_oe.value) == 0


@cocotb.test()
async def spi_clock_route_exclusion(d):
    """Clock update blocks route/lease admission with existing OKAY/RESULT."""
    await start(d)
    assert int(d.clock_site_idle.value) == 1
    await commit_route(d, 0)
    assert int(d.clock_site_idle.value) == 1
    d.clock_pending.value = 1
    await tick(d)
    for offset, value in ((0x100, 0xBA98), (0x104, 1), (0x48, 1),
                          (0x50, 1), (0x10, 1)):
        seq = receipt(await read(d, RESULT))["seq"]
        await write(d, offset, value)
        await check_receipt(d, seq, offset, False, R_INFLIGHT)
    assert not int(d.native_lock.value) and await read(d, 0x140) == 0
    d.clock_pending.value = 0
    await tick(d)
    await write(d, 0x100, 0xBA98)
    assert not int(d.clock_site_idle.value)
    await commit_route(d, 0xBA98)
    await write(d, 0x50, 1)
    assert int(d.native_lock.value) and not int(d.clock_site_idle.value)
    await write(d, 0x50, 0)
    await commit_route(d, 0)
    assert int(d.clock_site_idle.value)
    d.site_busy.value = 1
    await tick(d)
    assert not int(d.clock_site_idle.value)
    d.site_busy.value = 0
    d.fault.value = 1
    await tick(d)
    assert not int(d.clock_site_idle.value)


@cocotb.test()
async def programmable_spi_oe_status_is_sampled_not_actuated(d):
    """Physical pad guard must react immediately; status is a sampled level."""
    await start(d)
    # Route pad0 to SPI SCK (endpoint6, selector8).
    await commit_route(d, 8)
    d.engine_oe.value = 1 << 6
    await Timer(1, units="ns")
    assert int(d.pad_oe.value) & 1
    for _ in range(3):
        await tick(d)
    assert await read(d, 0x2c) & 1
    d.fault.value = 1
    await Timer(1, units="ns")
    assert int(d.pad_oe.value) == 0
    for _ in range(3):
        await tick(d)
    assert await read(d, 0x2c) == 0


@cocotb.test()
async def spi_oe_sample_before_dynamic_route(d):
    """Arbitrary pad mapping and per-endpoint SPI OE; physical path stays direct."""
    await start(d)
    # SCK pad9, MOSI pad3, CS pad7, MISO pad4 (input only).
    route = (8 << 36) | (9 << 12) | (11 << 28) | (10 << 16)
    await commit_route(d, route)
    d.engine_oe.value = (1 << 6) | (1 << 8) | (1 << 9)
    await Timer(1, units="ns")
    assert int(d.pad_oe.value) == (1 << 9) | (1 << 7)
    for _ in range(3):
        await tick(d)
    assert await read(d, 0x2c) == (1 << 9) | (1 << 7)
    d.engine_oe.value = 1 << 7
    await Timer(1, units="ns")
    assert int(d.pad_oe.value) == 1 << 3
    for _ in range(3):
        await tick(d)
    assert await read(d, 0x2c) == 1 << 3
    d.fault.value = 1
    await Timer(1, units="ns")
    assert int(d.pad_oe.value) == 0
    assert await read(d, 0x2c) == 0
