import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, Timer

def routes(*values):
    return sum(v << (4*i) for i, v in enumerate(values))

async def tick(d):
    await RisingEdge(d.clk)
    await Timer(1, units="ns")

@cocotb.test()
async def routing_and_safety(d):
    cocotb.start_soon(Clock(d.clk, 10, units="ns").start())
    for name in ("rst_n", "permit", "fault", "site_busy", "commit",
                 "route_shadow", "gpio_out", "gpio_dir", "gpio_od",
                 "engine_out", "engine_oe", "pad_in"):
        getattr(d, name).value = 0
    await tick(d)
    d.rst_n.value = 1
    d.permit.value = 1
    d.gpio_dir.value = 0xfff
    d.gpio_out.value = 0xfff
    d.engine_oe.value = 0xfff
    d.engine_out.value = 0xfff
    await tick(d)
    assert int(d.pad_oe.value) == 0
    # SWD, UART, I2C, GPIO, unused. UART RX must never drive.
    cfg = routes(2, 3, 4, 5, 12, 13, 1, 1)
    d.route_shadow.value = cfg
    d.commit.value = 1
    await tick(d)
    d.commit.value = 0
    assert int(d.pad_oe.value) == 0
    d.route_shadow.value = 0
    await tick(d)
    assert int(d.pad_oe.value) == 0
    await tick(d)
    assert int(d.commit_ok.value) == 1
    assert int(d.route_active.value) == cfg
    assert int(d.pad_oe.value) == 0xc7
    d.pad_in.value = 0x28
    d.engine_out.value = 0
    d.gpio_od.value = 0x40
    await tick(d)
    await tick(d)
    assert int(d.pad_oe.value) == 0xb7
    assert int(d.pad_out.value) == 0x80
    assert int(d.gpio_in.value) == 0x28
    assert (int(d.engine_in.value) >> 3) & 1 == 1
    assert (int(d.engine_in.value) >> 10) & 1 == 0
    assert (int(d.engine_in.value) >> 11) & 1 == 1
    # duplicate and reserved selectors cannot alter active map.
    for invalid in (routes(2, 2), routes(14)):
        d.route_shadow.value = invalid
        d.commit.value = 1
        await tick(d)
        assert int(d.commit_error.value) == 1
        assert int(d.route_active.value) == cfg
        d.commit.value = 0
        await tick(d)
    d.site_busy.value = 1
    d.route_shadow.value = routes(1)
    d.commit.value = 1
    await tick(d)
    assert int(d.commit_error.value) == 1
    assert int(d.route_active.value) == cfg
    d.commit.value = 0
    d.site_busy.value = 0
    d.fault.value = 1
    await Timer(1, units="ns")
    assert int(d.pad_oe.value) == 0
    await tick(d)
    d.fault.value = 0
    await tick(d)
    assert int(d.pad_oe.value) == 0
    assert int(d.route_active.value) == 0
