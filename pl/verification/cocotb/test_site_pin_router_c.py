"""site_pin_axi RTL driven by the production Pin Router C core (no physical MMIO).

Same C source as the Z2 HIL path (software/native/pin_router), bound through
plasma_interfaces.pin_router; this file only supplies an AXI4-Lite BFM and
safety-signal injection points. Every C call runs in a cocotb.external
thread; each word callback blocks on a cocotb.function AXI transaction with
WSTRB=0xF (ARMv7 full-word model).

Pin Router ABI 2.0 (IP-2D): the C core only issues well-formed writes, so
no PERMIT / FAULT / busy / lease timing may ever produce an AXI SLVERR; every
test asserts that, plus the safety invariants after each injected race.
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

SAFE, ROUTE_VALID = 0x8, 0x20
REG_GPIO_DIR, REG_COMMIT, REG_LOCK, REG_SHADOW_HI = 0x10, 0x48, 0x50, 0x104


class Bus:
    def __init__(self, dut):
        self.d = dut
        self.log = []  # (op, address, value, resp)
        self.before_write = None   # (address, value) -> None, scheduler context
        self.after_write = None
        self._read_sync = cocotb.function(self._axi_read)
        self._write_sync = cocotb.function(self._axi_write)

    async def _axi_write(self, address, value):
        d = self.d
        await FallingEdge(d.clk)
        if self.before_write is not None:
            self.before_write(address, value)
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
                if self.after_write is not None:
                    self.after_write(address, value)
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


async def reset(dut, permit=1):
    dut.rst_n.value = 0
    dut.permit.value, dut.fault.value, dut.site_busy.value = permit, 0, 0
    for _ in range(3):
        await RisingEdge(dut.clk)
    dut.rst_n.value = 1
    for _ in range(2):
        await RisingEdge(dut.clk)


def router(bus, lib, polls=16):
    return PinRouter(lib, bus.read32, bus.write32, site_id=1, base=0, max_polls=polls)


def expect(code, fn, *args):
    try:
        fn(*args)
    except PinRouterError as exc:
        assert exc.code == code, (exc.code, code)
        return
    raise AssertionError(f"expected {code}")


def outcome(fn, *args):
    try:
        fn(*args)
        return "OK"
    except PinRouterError as exc:
        return exc.code


def drop(dut, pin):
    if pin == "permit":
        dut.permit.value = 0
    else:
        dut.fault.value = 1


def restore(dut):
    dut.permit.value, dut.fault.value = 1, 0


@cocotb.test()
async def permit_low_reset_state_shadow_and_safety_rejection(dut):
    """Physical HIL operating point: PERMIT low. Reads + SHADOW, then the B1
    case itself: COMMIT/GPIO/lease with PERMIT low answer AXI OKAY, the
    receipt says SAFETY, nothing changes and the context stays usable."""
    bus, lib = await start(dut)

    @cocotb.external
    def scenario():
        r = router(bus, lib)
        r.admit()
        assert (r.version, r.capability) == (0x00020000, 0xF)        # T01
        assert r.active() == 0 and r.shadow() == 0 and r.pad_oe() == 0
        assert r.native_lock() == 0 and r.status() == 0               # T03: SAFE=0
        assert r.gpio_state() == (0, 0, 0)
        assert not [e for e in bus.log if e[0] == "w"], "read-only phase wrote"
        pattern = r.encode_route([2, 3] + [0] * 10)
        r.stage_route(pattern)
        assert r.shadow() == pattern and r.active() == 0 and r.pad_oe() == 0
        writes = r.counters["writes"]
        expect("SAFETY", r.commit)                                    # precheck: no write
        expect("SAFETY", r.gpio_configure, 1, 1, 0)
        expect("SAFETY", r.lease_acquire)
        assert r.counters["writes"] == writes and not r.counters["poisoned"]
        report = r.safe_cleanup()
        assert report["writes"] == 2 and report["shadow"] == 0 and report["pad_oe"] == 0
        assert r.safe_cleanup()["writes"] == 0
        assert not bus.slverr()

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
        assert status & 0x3F == 0x2 | SAFE | ROUTE_VALID and r.active() == route
        assert (status >> 8) & 0xFF == r.last_result & 0xFF         # T17 own tag
        r.gpio_configure(0x1, 0x1, 0x0)
        assert r.pad_oe() & 0x1
        r.lease_acquire()
        assert r.native_lock() == 1
        expect("BUSY", r.stage_route, 0)
        expect("BUSY", r.gpio_configure, 0, 0, 0)
        assert not bus.slverr()
        report = r.safe_cleanup()
        status = report.pop("status")
        assert report == {"writes": 5, "native_lock": 0, "gpio_dir": 0, "shadow": 0,
                          "active": 0, "pad_oe": 0}, report
        assert status & 0x7 == 0x2 and status & SAFE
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
async def site_busy_fault_and_repeated_rejections(dut):
    """T07/T06/T19: busy and safety refusals are receipts, never poison."""
    bus, lib = await start(dut)
    dut.permit.value = 1
    dut.site_busy.value = 1  # SWD engine owns the Site
    await RisingEdge(dut.clk)

    @cocotb.external
    def busy():
        r = router(bus, lib)
        r.admit()
        expect("BUSY", r.stage_route, 0x1)      # STATUS.SITE_BUSY precheck

    await busy()
    dut.site_busy.value = 0
    dut.fault.value = 1
    await RisingEdge(dut.clk)

    @cocotb.external
    def fault():
        r = router(bus, lib)
        r.admit()
        r.stage_route(0x1)
        for _ in range(5):                      # T19 multiple rejected operations
            expect("SAFETY", r.gpio_configure, 0x1, 0, 0)
            expect("SAFETY", r.commit)
        assert not r.counters["poisoned"]
        assert r.safe_cleanup()["shadow"] == 0  # T28 SAFE_OFF after rejection

    await fault()
    assert int(dut.pad_oe.value) == 0
    assert all(e[1] % 4 == 0 for e in bus.log)
    assert not bus.slverr()


@cocotb.test()
async def t21_safety_loss_at_every_commit_phase(dut):
    """R05-R10 / T21 / M03 / M06: PERMIT drop or FAULT at every cycle from
    before COMMIT through BREAK, APPLY, DONE and the readbacks. Never AXI
    SLVERR, never a success with safety lost, never a stale DONE, never an
    automatic restore, and the context stays usable for cleanup."""
    bus, lib = await start(dut)
    seen = {}
    for pin in ("permit", "fault"):
        for delay in range(-1, 26):
            await reset(dut)
            pending = {"armed": True}

            async def fire(n):
                for _ in range(n):
                    await RisingEdge(dut.clk)
                drop(dut, pin)

            def before(address, value, delay=delay, pending=pending):
                if pending["armed"] and address == REG_COMMIT and delay < 0:
                    pending["armed"] = False
                    drop(dut, pin)

            def after(address, value, delay=delay, pending=pending):
                if pending["armed"] and address == REG_COMMIT and delay >= 0:
                    pending["armed"] = False
                    cocotb.start_soon(fire(delay))

            bus.before_write, bus.after_write = before, after

            @cocotb.external
            def attempt():
                r = router(bus, lib)
                r.admit()
                r.stage_route(r.encode_route([1] + [0] * 11))
                rc = outcome(r.commit)
                return r, rc

            r, rc = await attempt()
            bus.before_write = bus.after_write = None
            for _ in range(30):                  # let any pending injection land
                await RisingEdge(dut.clk)
            assert int(dut.pad_oe.value) == 0 and int(dut.pad_out.value) == 0
            assert rc in ("OK", "SAFETY"), (pin, delay, rc)
            seen.setdefault(rc, []).append((pin, delay))
            restore(dut)
            for _ in range(5):
                await RisingEdge(dut.clk)
            assert int(dut.pad_oe.value) == 0    # T22 no automatic restoration

            @cocotb.external
            def check(r=r, rc=rc):
                status = r.status()
                assert not status & 0x2, hex(status)         # no stale DONE
                assert r.active() == 0                       # RTL dropped the route
                assert not r.counters["poisoned"]
                if rc == "OK":   # fault after commit() returned: gen moved since
                    assert (status >> 16) & 0xFF != (r.commit_status >> 16) & 0xFF
                report = r.safe_cleanup()
                assert report["shadow"] == report["active"] == report["pad_oe"] == 0

            await check()
    assert not bus.slverr(), bus.slverr()[:3]
    # The sweep really covered both sides of the race.
    assert "SAFETY" in seen and "OK" in seen, {k: len(v) for k, v in seen.items()}


@cocotb.test()
async def sequence_races_gpio_lease_staging_cleanup(dut):
    """R04/T23 partial staging, R16/T24 GPIO sequence, R15 lease acquire,
    R13/R14 cleanup readback-then-write."""
    bus, lib = await start(dut)
    await reset(dut)
    route_gpio_uart = 0x1 | (4 << 4)

    # R04: SWD engine takes the Site between SHADOW_LO and SHADOW_HI.
    def busy_before_hi(address, value):
        if address == REG_SHADOW_HI:
            dut.site_busy.value = 1
    bus.before_write = busy_before_hi

    @cocotb.external
    def partial():
        r = router(bus, lib)
        r.admit()
        expect("BUSY", r.stage_route, (1 << 40) | 0x1)
        return r

    r = await partial()
    bus.before_write = None
    dut.site_busy.value = 0
    await RisingEdge(dut.clk)

    @cocotb.external
    def no_commit_of_partial():
        assert r.shadow() == 0x1                 # LO landed, HI refused
        writes = r.counters["writes"]
        expect("READBACK", r.commit)             # never COMMIT a partial SHADOW
        assert r.counters["writes"] == writes and r.active() == 0
        assert r.safe_cleanup()["shadow"] == 0

    await no_commit_of_partial()

    # R16: PERMIT drops right before GPIO_DIR (written last).
    def drop_before_dir(address, value):
        if address == REG_GPIO_DIR and value:
            dut.permit.value = 0
    bus.before_write = drop_before_dir

    @cocotb.external
    def gpio():
        r = router(bus, lib)
        r.admit()
        r.stage_route(route_gpio_uart)
        r.commit()
        expect("SAFETY", r.gpio_configure, 0x1, 0x1, 0)
        assert r.gpio_state() == (0, 0, 0) and r.pad_oe() == 0
        return r

    await gpio()
    bus.before_write = None
    assert int(dut.pad_oe.value) == 0
    await reset(dut)

    # R15: FAULT right before NATIVE_LOCK=1.
    def fault_before_lock(address, value):
        if address == REG_LOCK and value == 1:
            dut.fault.value = 1
    bus.before_write = fault_before_lock

    @cocotb.external
    def lease():
        r = router(bus, lib)
        r.admit()
        r.stage_route(route_gpio_uart)
        r.commit()
        expect("SAFETY", r.lease_acquire)
        assert r.native_lock() == 0 and not r.counters["poisoned"]

    await lease()
    bus.before_write = None
    assert int(dut.native_lock.value) == 0
    await reset(dut)

    # R13/R14: cleanup read GPIO_DIR != 0; PERMIT drops before the clear.
    @cocotb.external
    def drive():
        r = router(bus, lib)
        r.admit()
        r.stage_route(route_gpio_uart)
        r.commit()
        r.gpio_configure(0x1, 0x1, 0)
        r.lease_acquire()
        return r

    r = await drive()
    assert int(dut.pad_oe.value) & 1

    def drop_before_clear(address, value):
        if address == REG_GPIO_DIR and value == 0:
            dut.permit.value = 0
    bus.before_write = drop_before_clear

    @cocotb.external
    def cleanup():
        report = r.safe_cleanup()
        assert report["gpio_dir"] == report["active"] == report["pad_oe"] == 0
        assert report["native_lock"] == report["shadow"] == 0
        assert not r.counters["poisoned"]
        # No COMMIT was needed: the RTL had already dropped ACTIVE.
        return report

    await cleanup()
    bus.before_write = None
    assert not [e for e in bus.log if e[0] == "w" and e[1] == REG_COMMIT and e[3]]
    assert not bus.slverr()


@cocotb.test()
async def unknown_outcome_stays_fail_closed(dut):
    """T29/T30: a real transport error or a receipt not produced by this
    write stays IO_UNCERTAIN + poisoned (no retry), unlike a rejection."""
    bus, lib = await start(dut)
    await reset(dut)

    @cocotb.external
    def foreign_writer():
        r = router(bus, lib)
        r.admit()
        other = router(bus, lib)
        other.admit()
        other.stage_route(0x1)                   # another writer moves SEQ
        writes = len([e for e in bus.log if e[0] == "w"])
        expect("IO_UNCERTAIN", r.stage_route, 0x5)
        assert r.counters["poisoned"]
        assert len([e for e in bus.log if e[0] == "w"]) == writes + 1  # LO only, no retry
        expect("IO_UNCERTAIN", r.status)

    await foreign_writer()

    fail = {"on": True}
    real = bus.write32

    def broken(address, value):
        if fail["on"]:
            fail["on"] = False
            raise IOError("injected bus error")
        real(address, value)

    @cocotb.external
    def transport():
        r = PinRouter(lib, bus.read32, broken, site_id=1, base=0, max_polls=16)
        r.admit()
        expect("IO_UNCERTAIN", r.stage_route, 0x1)
        assert r.counters["poisoned"] and r.counters["writes"] == 1
        expect("IO_UNCERTAIN", r.safe_cleanup)

    await transport()
