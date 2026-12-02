"""site_pin_axi RTL driven by the production Pin Router C core (no physical MMIO).

Same C source as the Z2 HIL path (software/native/pin_router), bound through
plasma_interfaces.pin_router; this file only supplies an AXI4-Lite BFM.
Every C call runs in a cocotb.external thread; each word callback blocks on a
cocotb.function AXI transaction with WSTRB=0xF (ARMv7 full-word model).
"""
import os
import sys
from pathlib import Path

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, Timer

_PI = Path(__file__).resolve().parents[3] / "software/python/plasma_interfaces"
import types as _types
if "plasma_interfaces" not in sys.modules:  # Z2 kit layout: no package __init__ side effects
    _pkg = _types.ModuleType("plasma_interfaces")
    _pkg.__path__ = [str(_PI)]
    sys.modules["plasma_interfaces"] = _pkg

from plasma_interfaces.pin_router import PinRouter, PinRouterError, load_library

SLVERR = 2


class Bus:
    def __init__(self, dut):
        self.d = dut
        self.log = []  # (op, address, value, resp)
        self._read_sync = cocotb.function(self._axi_read)
        self._write_sync = cocotb.function(self._axi_write)

    async def _axi_write(self, address, value):
        d = self.d
        await FallingEdge(d.clk)
        d.awaddr.value, d.awvalid.value = address, 1
        d.wdata.value, d.wstrb.value, d.wvalid.value = value, 0xF, 1
        d.bready.value = 1
        for _ in range(200):
            await Timer(1, units="ns")
            aw = int(d.awvalid.value) and int(d.awready.value)
            w = int(d.wvalid.value) and int(d.wready.value)
            b, resp = int(d.bvalid.value), int(d.bresp.value)
            await FallingEdge(d.clk)
            if aw:
                d.awvalid.value = 0
            if w:
                d.wvalid.value = 0
            if b:
                d.bready.value = 0
                return resp
        raise AssertionError("AXI write handshake timeout")

    async def _axi_read(self, address):
        d = self.d
        await FallingEdge(d.clk)
        d.araddr.value, d.arvalid.value, d.rready.value = address, 1, 1
        for _ in range(200):
            await Timer(1, units="ns")
            ar = int(d.arvalid.value) and int(d.arready.value)
            r = int(d.rvalid.value)
            data, resp = int(d.rdata.value), int(d.rresp.value)
            await FallingEdge(d.clk)
            if ar:
                d.arvalid.value = 0
            if r:
                d.rready.value = 0
                return resp, data
        raise AssertionError("AXI read handshake timeout")

    # Called from the C core (external thread).
    def read32(self, address):
        assert address % 4 == 0
        resp, data = self._read_sync(address)
        self.log.append(("r", address, data, resp))
        if resp:
            raise IOError(f"SLVERR read 0x{address:x}")
        return data

    def write32(self, address, value):
        assert address % 4 == 0
        resp = self._write_sync(address, value)
        self.log.append(("w", address, value, resp))
        if resp:
            raise IOError(f"SLVERR write 0x{address:x}")

    def slverr(self):
        return [entry for entry in self.log if entry[3]]


async def start(dut):
    cocotb.start_soon(Clock(dut.clk, 10, units="ns").start())
    for name in ("rst_n", "permit", "fault", "site_busy", "awaddr", "awvalid", "wdata",
                 "wstrb", "wvalid", "bready", "araddr", "arvalid", "rready",
                 "engine_out", "engine_oe", "pad_in"):
        getattr(dut, name).value = 0
    for _ in range(3):
        await RisingEdge(dut.clk)
    dut.rst_n.value = 1
    await RisingEdge(dut.clk)
    return Bus(dut), load_library(os.environ["PLASMA_PIN_ROUTER_SO"])


def router(bus, lib):
    return PinRouter(lib, bus.read32, bus.write32, site_id=1, base=0, max_polls=16)


def expect(code, fn, *args):
    try:
        fn(*args)
    except PinRouterError as exc:
        assert exc.code == code, (exc.code, code)
        return
    raise AssertionError(f"expected {code}")


@cocotb.test()
async def permit_low_reset_state_shadow_and_negative_commit(dut):
    """Physical HIL operating point: PERMIT low. Reads + SHADOW only, then the
    BFM-only negative COMMIT (SLVERR) that physical HIL leaves NOT_RUN."""
    bus, lib = await start(dut)

    @cocotb.external
    def scenario():
        r = router(bus, lib)
        r.admit()
        assert (r.version, r.capability) == (0x00010000, 0xF)
        assert r.active() == 0 and r.shadow() == 0 and r.pad_oe() == 0
        assert r.native_lock() == 0 and r.status() == 0
        assert r.gpio_state() == (0, 0, 0)
        assert not [e for e in bus.log if e[0] == "w"], "read-only phase wrote"
        pattern = r.encode_route([2, 3] + [0] * 10)
        r.stage_route(pattern)
        assert r.shadow() == pattern and r.active() == 0 and r.pad_oe() == 0
        report = r.safe_cleanup()
        assert report["writes"] == 2 and report["shadow"] == 0 and report["pad_oe"] == 0
        assert r.safe_cleanup()["writes"] == 0
        assert not bus.slverr()
        # Negative: COMMIT with PERMIT low is refused by RTL and poisons the core.
        expect("REJECTED", r.commit)
        assert bus.slverr()[-1][:2] == ("w", 0x48)
        expect("IO_UNCERTAIN", r.status)
        r2 = router(bus, lib)
        r2.admit()
        expect("LEASE_STATE", r2.lease_acquire)  # no committed route: no write
        assert r2.active() == 0 and r2.pad_oe() == 0 and r2.native_lock() == 0

    await scenario()
    assert int(dut.pad_oe.value) == 0
    assert all(e[1] % 4 == 0 for e in bus.log)


@cocotb.test()
async def permit_commit_gpio_lease_cleanup(dut):
    bus, lib = await start(dut)
    dut.permit.value = 1
    await RisingEdge(dut.clk)

    @cocotb.external
    def scenario():
        r = router(bus, lib)
        r.admit()
        for bad, code in (([14] + [0] * 11, "INVALID_SELECTOR"),
                          ([2, 2] + [0] * 10, "DUPLICATE_ENDPOINT")):
            writes = r.counters["writes"]
            expect(code, r.encode_route, bad)
            assert r.counters["writes"] == writes
        route = r.encode_route([1, 4, 5] + [0] * 9)  # GPIO, UART TX, UART RX
        r.stage_route(route)
        status = r.commit()
        assert status == 0x2 and r.active() == route
        r.gpio_configure(0x1, 0x1, 0x0)
        assert r.pad_oe() & 0x1
        r.lease_acquire()
        assert r.native_lock() == 1
        expect("BUSY", r.stage_route, 0)
        expect("BUSY", r.gpio_configure, 0, 0, 0)
        assert not bus.slverr()
        report = r.safe_cleanup()
        assert report == {"writes": 5, "native_lock": 0, "gpio_dir": 0, "shadow": 0,
                          "active": 0, "pad_oe": 0, "status": 0x2}, report
        assert not bus.slverr()
        return r

    r = await scenario()
    assert int(dut.native_lock.value) == 0 and int(dut.pad_oe.value) == 0

    @cocotb.external
    def reroute():
        route = r.encode_route([1] + [0] * 11)
        r.stage_route(route)
        r.commit()
        r.gpio_configure(0x1, 0x0, 0x0)

    await reroute()
    assert int(dut.pad_oe.value) & 0x1
    # PERMIT loss: RTL clears GPIO/lease/ACTIVE; cleanup must not need PERMIT.
    dut.permit.value = 0
    for _ in range(3):
        await RisingEdge(dut.clk)
    assert int(dut.pad_oe.value) == 0

    @cocotb.external
    def after_loss():
        assert r.active() == 0 and r.gpio_state() == (0, 0, 0)
        report = r.safe_cleanup()
        assert report["writes"] == 2 and report["shadow"] == 0
        assert not bus.slverr()

    await after_loss()


@cocotb.test()
async def site_busy_and_fault_reject_and_bounded_errors(dut):
    bus, lib = await start(dut)
    dut.permit.value = 1
    dut.site_busy.value = 1  # SWD engine owns the Site
    await RisingEdge(dut.clk)

    @cocotb.external
    def busy():
        r = router(bus, lib)
        r.admit()
        expect("REJECTED", r.stage_route, 0x1)  # SHADOW refused while site_busy

    await busy()
    dut.site_busy.value = 0
    dut.fault.value = 1
    await RisingEdge(dut.clk)

    @cocotb.external
    def fault():
        r = router(bus, lib)
        r.admit()
        r.stage_route(0x1)
        expect("REJECTED", r.gpio_configure, 0x1, 0, 0)

    await fault()
    assert int(dut.pad_oe.value) == 0
    assert all(e[1] % 4 == 0 for e in bus.log)
