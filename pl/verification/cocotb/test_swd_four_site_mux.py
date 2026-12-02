"""Four raw SWD cores through four routing cores; no real pads or native IP."""
import cocotb
from cocotb.triggers import RisingEdge, Timer
import test_swd_independent_axi as bus

@cocotb.test()
async def four_sites_overlap_and_route_ownership(d):
    bus.BASE[:] = [0x43C01000, 0x43C02000, 0x43C04000, 0x43C05000]
    d.permit.value = 0
    d.fault.value = 0
    d.route_commit.value = 0
    d.route_shadow.value = 0
    d.pad_in.value = (1 << 48) - 1
    await bus.start(d)
    assert int(d.pad_oe.value) == 0
    d.permit.value = 15
    d.route_shadow.value = sum(0x32 << (48*s) for s in range(4))
    d.route_commit.value = 15
    await RisingEdge(d.clk)
    await Timer(1, units="ns")
    d.route_commit.value = 0
    for _ in range(4):
        await RisingEdge(d.clk)
        await Timer(1, units="ns")
    assert int(d.route_active.value) == sum(0x32 << (48*s) for s in range(4))
    for s in range(4):
        await bus.expect(d,s,0,0x50001+s)
        assert await bus.write(d,s,0x38,1) == 0
        assert await bus.write(d,s,0x08,20+4*s) == 0
        assert await bus.write(d,s,0x28,1) == 0
    assert int(d.site_owned.value) == 15
    # Attempt to change only Site 3 while all four are owned.
    d.route_shadow.value = 0
    d.route_commit.value = 4
    await RisingEdge(d.clk)
    await Timer(1, units="ns")
    assert int(d.route_error.value) == 4
    d.route_commit.value = 0
    assert int(d.route_active.value) == sum(0x32 << (48*s) for s in range(4))
    for s in range(4):
        assert await bus.write(d,s,0x14,((s+1)<<16)|0x100) == 0
    overlap = False
    edges = [0]*4
    last = [0]*4
    for _ in range(6000):
        await RisingEdge(d.clk)
        await Timer(1, units="ns")
        overlap |= all(int(d.g_sites[s].u_site.busy.value) for s in range(4))
        for s in range(4):
            level = bus.field(d.pad_out,s,12)&1
            edges[s] += int(level and not last[s])
            last[s] = level
        if all(int(d.g_sites[s].u_site.resp_level_q.value) for s in range(4)):
            break
    else:
        raise AssertionError("four SWD line resets did not complete")
    assert overlap and min(edges) >= 60, edges
    for s in range(4):
        status, meta = await bus.read(d,s,0x18)
        assert status == 0 and meta >> 16 == s+1 and meta & 15 == 0
        assert await bus.write(d,s,0x20,s+1) == 0
        assert await bus.write(d,s,0x28,0) == 0
        assert await bus.write(d,s,0x38,0) == 0
    assert int(d.site_owned.value) == 0
    assert int(d.pad_oe.value) == 0
    # Fault clears only one route and does not revive on fault release.
    d.fault.value = 2
    await RisingEdge(d.clk)
    await Timer(1, units="ns")
    d.fault.value = 0
    assert int(d.route_active.value) == sum(0x32 << (48*s) for s in (0,2,3))
