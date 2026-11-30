"""Host-only AXI transaction tests; no physical MMIO."""
import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, Timer

async def tick(d):
    await RisingEdge(d.clk)
    await Timer(1, units="ns")

async def write(d, addr, data, strobe=15, data_first=False, expected=0):
    d.awaddr.value = addr
    d.wdata.value = data
    d.wstrb.value = strobe
    for valid, ready in (("wvalid","wready"),("awvalid","awready")) if data_first else (("awvalid","awready"),("wvalid","wready")):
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
        assert int(d.bresp.value) == expected
        assert int(d.bvalid.value) == 1
        await tick(d)
    d.bready.value = 1
    await tick(d)
    d.bready.value = 0

async def read(d, addr, expected=0):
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

@cocotb.test()
async def register_transactions(d):
    cocotb.start_soon(Clock(d.clk,10,units="ns").start())
    for name in ("rst_n","permit","fault","site_busy","awaddr","awvalid","wdata","wstrb","wvalid","bready","araddr","arvalid","rready","engine_out","engine_oe","pad_in"):
        getattr(d,name).value = 0
    await tick(d)
    d.rst_n.value = 1
    d.permit.value = 1
    await tick(d)
    assert await read(d,0) == 0x504d5558
    assert await read(d,4) == 0x10000
    await write(d,0x10,1,data_first=True)
    await write(d,0x14,1)
    await write(d,0x100,1)
    await write(d,0x48,1)
    assert await read(d,0x4c) == 2
    assert await read(d,0x140) == 1
    assert int(d.pad_oe.value) == 1
    assert int(d.pad_out.value) == 1
    await write(d,0x14,0,strobe=1,expected=2)
    assert await read(d,0x14) == 1
    await write(d,0x101,0,expected=2)
    await read(d,0x1000,expected=2)
    await write(d,0x100,0x22)
    await write(d,0x48,1)
    assert await read(d,0x4c) == 4
    assert await read(d,0x140) == 1
    d.site_busy.value = 1
    await write(d,0x14,0,expected=2)
    await write(d,0x48,1,expected=2)
    d.site_busy.value = 0
    await write(d,0x30,2)
    await write(d,0x34,2)
    await write(d,0x38,2)
    d.pad_in.value = 2
    for _ in range(4):
        await tick(d)
    assert await read(d,0x3c) == 2
    assert int(d.irq.value) == 1
    await write(d,0x3c,2)
    assert int(d.irq.value) == 0
    d.pad_in.value = 0
    for _ in range(4):
        await tick(d)
    assert int(d.irq.value) == 1
    d.fault.value = 1
    await Timer(1,units="ns")
    assert int(d.pad_oe.value) == 0
    await tick(d)
    d.fault.value = 0
    assert await read(d,0x140) == 0
    assert await read(d,0x10) == 0
