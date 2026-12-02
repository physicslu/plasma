"""Compile-time routing matrix: test the actual parametrized AXI/mux RTL."""
import os
import cocotb
from cocotb.clock import Clock
from cocotb.triggers import Timer
from test_site_pin_axi import tick, write, read

@cocotb.test()
async def configuration_contract(d):
    mask = int(os.environ["PLASMA_TEST_PROTOCOL_MASK"])
    cocotb.start_soon(Clock(d.clk,10,units="ns").start())
    for name in ("rst_n","permit","fault","site_busy","awaddr","awvalid",
                 "wdata","wstrb","wvalid","bready","araddr","arvalid",
                 "rready","engine_out","engine_oe","pad_in"):
        getattr(d,name).value = 0
    await tick(d)
    d.rst_n.value = 1
    d.permit.value = 1
    d.engine_out.value = 0xfff
    d.engine_oe.value = 0xfff
    await tick(d)
    assert await read(d,0x008) == mask
    assert int(d.pad_oe.value) == 0
    await write(d,0x10,1)
    await write(d,0x14,1)
    await write(d,0x100,1)
    await write(d,0x48,1)
    assert await read(d,0x4c) & 7 == 2
    for endpoint in range(12):
        group = 0 if endpoint < 2 else 1 if endpoint < 6 else 2 if endpoint < 10 else 3
        enabled = bool(mask & (1 << group))
        selector = endpoint + 2
        # Preserve GPIO on pad0; exercise the protocol on pad1.
        before = await read(d,0x140)
        await write(d,0x100,1 | (selector << 4))
        await write(d,0x48,1)
        assert await read(d,0x4c) & 7 == (2 if enabled else 4)
        assert await read(d,0x140) == ((1 | (selector << 4)) if enabled else before)
        if enabled:
            output = endpoint not in (3,5,8,10,11)
            assert int(d.pad_oe.value) == (3 if output else 1)
            if endpoint >= 10:
                d.engine_out.value = 0
                await Timer(1,units="ns")
                assert int(d.pad_oe.value) == 3
                assert int(d.pad_out.value) == 1
                d.engine_out.value = 0xfff
        # Clear protocol route before the next attempt.
        await write(d,0x100,1)
        await write(d,0x48,1)
        assert int(d.pad_oe.value) == 1
    if mask & 14:
        await write(d,0x50,1)
        assert await read(d,0x50) == 1
        # ABI 2.0: refused while leased = AXI OKAY + NATIVE_LOCK receipt.
        for off, val in ((0x100,0),(0x48,1)):
            await write(d,off,val)
            result = await read(d,0x54)
            assert not result & 0x100 and (result >> 16) & 0x1F == 0x4
            assert (result >> 24) << 2 == off
        assert await read(d,0x100) == 1
        await write(d,0x50,0)
        assert await read(d,0x50) == 0
        await write(d,0x50,1)
    else:
        await write(d,0x50,1,expected=2)   # no native protocol: ACCESS error
    d.fault.value = 1
    await Timer(1,units="ns")
    assert int(d.pad_oe.value) == 0
    await tick(d)
    d.fault.value = 0
    assert await read(d,0x50) == 0
    assert await read(d,0x140) == 0
    assert int(d.pad_oe.value) == 0
