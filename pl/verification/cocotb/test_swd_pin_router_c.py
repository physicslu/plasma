"""IP-2C: production C SWD lifecycle + Pin Router C library on Universal RTL.

The UNMODIFIED production sources software/native/swd/plasma_swd_fifo_core.c,
software/native/pin_router/plasma_pin_router.c and software/native/swd/
plasma_swd_site_route.c (the lifecycle the PS-local OpenOCD owner runs) are
compiled into one shared library. Every register access they make goes
through an AXI BFM into the real Site RTL (SWD engine -> site_native_signals
-> site_pin_axi_bd -> site_pad_guard). The tests only pick calls, PERMIT /
FAULT levels and the target, then check results, the MMIO order and the pads.

Host-only RTL transaction simulation. Pin Router ABI 2.0 (IP-2D): no
PERMIT / FAULT / ownership timing may produce an AXI SLVERR on a router
write (on ARM Linux an SLVERR is a bus abort); every test asserts that.
PAD drive = 0 is digital-logic evidence, never physical Hi-Z or power OFF.
NOT ARMv7/PS7 MMIO, OpenOCD, Z2, Blue Pill or Flash evidence.
"""
import os
import sys
from ctypes import (CFUNCTYPE, POINTER, Structure, byref, c_int, c_uint,
                    c_uint32, c_uint64, c_void_p, sizeof)
from pathlib import Path

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, Timer

sys.path.insert(0, str(Path(__file__).resolve().parent))
from swd_c_core_bridge import (DP_DPIDR_R, OK, EdgePhaseTarget, Fifo,  # noqa: E402
                               WordIO, load_library as load_swd_library)
import types as _types  # noqa: E402
if "plasma_interfaces" not in sys.modules:  # no package __init__ side effects
    _pkg = _types.ModuleType("plasma_interfaces")
    _pkg.__path__ = [str(Path(__file__).resolve().parents[3] / "software/python/plasma_interfaces")]
    sys.modules["plasma_interfaces"] = _pkg
from plasma_interfaces import pin_router as pr  # noqa: E402

SWD_BASE = {1: 0x43C01000, 2: 0x43C02000}
PR_BASE = {1: 0x43400000, 2: 0x43410000}
ROUTE = 0x32            # pad 0 = SWCLK (2), pad 1 = SWDIO (3)
DPIDR = 0x2BA01477      # VirtualSWDTarget
# enum plasma_swd_route_stage
DONE, ARG, SWD_OFF, IDENTITY, BAD_ROUTE, PRECHECK, STALE, COMMIT, POSTCHECK, \
    SWD_ENABLE, CLEANUP, SAFETY_LOST = range(12)
REG_COMMIT, REG_NATIVE_LOCK, REG_GPIO_DIR = 0x48, 0x50, 0x10
REG_SHADOW_LO, REG_SHADOW_HI, REG_ACTIVE_LO, REG_PAD_OE = 0x100, 0x104, 0x140, 0x2C
SWD_MODE, SWD_CONTROL = 0x38, 0x28
PR_REJECTED, PR_BUSY, PR_SAFETY = -11, -10, -15
REG_RESULT, REG_STATUS = 0x54, 0x4C


class Report(Structure):
    _fields_ = [("stage", c_int), ("swd_rc", c_int), ("router_rc", c_int),
                ("recovered", c_int), ("stale_route", c_int), ("active", c_uint64),
                ("pad_oe", c_uint32), ("native_lock", c_uint32),
                ("status", c_uint32), ("safety_lost", c_int)]


def load():
    path = os.environ["PLASMA_SWD_C_CORE_SO"]
    lib = load_swd_library()            # SWD FIFO signatures + layout guard
    prlib = pr.load_library(Path(path))  # Pin Router signatures + layout guard
    assert lib.plasma_swd_site_route_layout(0) == sizeof(Report)
    fifo_p, router_p = POINTER(Fifo), POINTER(pr._Router)
    for name, argtypes in {
            "plasma_swd_site_engage": [fifo_p, router_p, c_uint64, POINTER(Report)],
            "plasma_swd_site_release": [fifo_p, router_p, POINTER(Report)],
            "plasma_swd_route_check": [c_uint64]}.items():
        fn = getattr(lib, name)
        fn.argtypes, fn.restype = argtypes, c_int
    return lib, prlib


LIB, PRLIB = load()
LIB.plasma_swd_site_route_layout.argtypes = [c_uint]
LIB.plasma_swd_site_route_layout.restype = c_uint


class Bench:
    def __init__(self, dut):
        self.d = dut
        self.target = EdgePhaseTarget()
        self.log = []      # (op, absolute address, value, resp), in bus order
        self.errors = []
        self.drive_seen = {1: 0, 2: 0}
        self.host_swdio = self.target_swdio = 0
        self.lock_seen = False
        self.on_write = None
        self.before_write = None
        self._read_sync = cocotb.function(self._axi_read)
        self._write_sync = cocotb.function(self._axi_write)
        self._cb_read = pr.READ_CB(self._c_read32)
        self._cb_write = pr.WRITE_CB(self._c_write32)
        self._cb_barrier = CFUNCTYPE(c_int, c_void_p)(lambda _ctx: 0)
        self.swd_io = WordIO(None, self._cb_read, self._cb_write, self._cb_barrier)
        self.pr_io = pr._IO(None, self._cb_read, self._cb_write)
        self.fifo = {1: Fifo(), 2: Fifo()}
        self.router = {1: pr._Router(), 2: pr._Router()}

    # ---- simulator -------------------------------------------------------
    async def start(self, permit=(1, 1), fault=(0, 0)):
        d = self.d
        cocotb.start_soon(Clock(d.clk, 10, units="ns").start())
        d.rst_n.value = 0
        for name in ("awaddr", "awvalid", "wdata", "wstrb", "wvalid", "bready",
                     "araddr", "arvalid", "rready", "target_oe", "target_out"):
            getattr(d, name).value = 0
        self.safety(1, permit[0], fault[0])
        self.safety(2, permit[1], fault[1])
        for _ in range(4):
            await FallingEdge(d.clk)
        d.rst_n.value = 1
        for _ in range(4):  # site_pad_guard two-flop PERMIT synchroniser
            await FallingEdge(d.clk)
        cocotb.start_soon(self._monitor())

    def safety(self, site, permit, fault):
        getattr(self.d, f"permit{site}_i").value = permit
        getattr(self.d, f"fault{site}_i").value = fault

    async def _monitor(self):
        d = self.d
        last = 0
        while True:
            await RisingEdge(d.clk)
            await Timer(1, units="ns")
            drive = {1: int(d.s1_drive.value), 2: int(d.s2_drive.value)}
            for site in (1, 2):
                self.drive_seen[site] |= drive[site]
            self.lock_seen |= bool(int(d.s1_native_lock.value) or int(d.s2_native_lock.value))
            levels = d.s2_pads_level.value.binstr  # pad p is levels[-1 - p]
            clock = 1 if levels[-1] == "1" else 0
            host_oe = (drive[2] >> 1) & 1
            target_oe = int(d.target_oe.value)
            assert not (host_oe and target_oe), "SWDIO contention between RTL and target"
            self.host_swdio += host_oe
            self.target_swdio += target_oe
            if clock and not last:
                host_value = 0 if levels[-2] == "0" else 1
                drive_t, value = self.target.rising(host_oe, host_value)
                d.target_oe.value = int(drive_t)
                d.target_out.value = int(value)
            last = clock

    async def _axi_write(self, address, value):
        d = self.d
        await FallingEdge(d.clk)
        if self.before_write is not None:  # scheduler context: may drive pins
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
                if self.on_write is not None:  # scheduler context: may drive pins
                    self.on_write(address, value)
                return resp
        raise AssertionError(f"AXI write timeout 0x{address:08X}")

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
        raise AssertionError(f"AXI read timeout 0x{address:08X}")

    # ---- C callbacks (cocotb.external thread) ------------------------------
    def _c_read32(self, _ctx, address, value_p):
        try:
            resp, data = self._read_sync(address)
            self.log.append(("r", address, data, resp))
            if resp:
                return -1
            value_p[0] = data
            return 0
        except BaseException as exc:
            self.errors.append(exc)
            return -1

    def _c_write32(self, _ctx, address, value):
        try:
            resp = self._write_sync(address, value)
            self.log.append(("w", address, value, resp))
            return -1 if resp else 0
        except BaseException as exc:
            self.errors.append(exc)
            return -1

    # ---- production C API --------------------------------------------------
    async def c(self, fn, *args):
        rc = await cocotb.external(lambda: fn(*args))()
        assert not self.errors, self.errors
        return rc

    def init(self, site, polls=64):
        self.fifo[site] = Fifo()
        self.router[site] = pr._Router()
        assert LIB.plasma_swd_fifo_init(byref(self.fifo[site]), byref(self.swd_io),
                                        site, 200000) == OK
        assert PRLIB.plasma_pin_router_init(byref(self.router[site]), byref(self.pr_io),
                                            site, PR_BASE[site], polls) == 0

    async def engage(self, site, route=ROUTE, router=True):
        report = Report()
        rc = await self.c(LIB.plasma_swd_site_engage, byref(self.fifo[site]),
                          byref(self.router[site]) if router else None,
                          route, byref(report))
        return rc, report

    async def release(self, site, router=True):
        report = Report()
        rc = await self.c(LIB.plasma_swd_site_release, byref(self.fifo[site]),
                          byref(self.router[site]) if router else None, byref(report))
        return rc, report

    async def dpidr(self, site=2):
        value = c_uint32(0)
        fifo = byref(self.fifo[site])
        assert await self.c(LIB.plasma_swd_fifo_set_half_period, fifo, 4) == OK
        assert await self.c(LIB.plasma_swd_fifo_queue_line_reset, fifo) == OK
        assert await self.c(LIB.plasma_swd_fifo_queue_read, fifo, DP_DPIDR_R,
                            byref(value), 0) == OK
        rc = await self.c(LIB.plasma_swd_fifo_run, fifo)
        return rc, value.value

    async def reg(self, address):
        resp, data = await self._axi_read(address)
        assert resp == 0
        return data

    def index(self, op, address, value=None, since=0):
        """Bus-order index of the first matching access (or None)."""
        for i, (o, a, v, _r) in enumerate(self.log[since:], since):
            if o == op and a == address and (value is None or v == value):
                return i
        return None

    def router_slverr(self):
        return [e for e in self.log if e[3] and 0x43400000 <= e[1] < 0x43420000]

    def window_writes(self, site, since=0):
        base = PR_BASE[site]
        return [(a - base, v) for o, a, v, _r in self.log[since:]
                if o == "w" and base <= a < base + 0x10000]


async def bench(dut, **kw):
    b = Bench(dut)
    await b.start(**kw)
    return b


@cocotb.test()
async def t02_t17_site2_route_commit_before_normal_dpidr_and_cleanup(dut):
    """Universal Image Site 2: commit precedes NORMAL, DPIDR over routed pads,
    MODE_OFF precedes route disable, route cleared and pads released."""
    b = await bench(dut)
    b.init(2)
    rc, rep = await b.engage(2)
    assert rc == OK and rep.stage == DONE, (rc, rep.stage, rep.router_rc)
    assert (rep.active, rep.pad_oe, rep.native_lock, rep.stale_route) == (ROUTE, 0, 0, 0)
    pr2, swd2 = PR_BASE[2], SWD_BASE[2]
    # T06: complete 48-bit SHADOW (LO then HI) before COMMIT.
    lo = b.index("w", pr2 + REG_SHADOW_LO, ROUTE)
    hi = b.index("w", pr2 + REG_SHADOW_HI, 0)
    commit = b.index("w", pr2 + REG_COMMIT, 1)
    normal = b.index("w", swd2 + SWD_MODE, 1)
    assert None not in (lo, hi, commit, normal) and lo < hi < commit < normal
    # T07: no Pin Router write after SWD MODE=1 during engage.
    assert all(a < pr2 or a >= pr2 + 0x10000 for o, a, _v, _r in b.log[normal:] if o == "w")
    # T08/T14: ACTIVE == route, no NATIVE_LOCK write of 1 ever.
    assert await b.reg(pr2 + REG_ACTIVE_LO) == ROUTE
    assert (REG_NATIVE_LOCK, 1) not in b.window_writes(2)
    # Engine is NORMAL and routed but idle: SWCLK pad driven, others not.
    assert (int(dut.s2_drive.value) & ~0x3) == 0
    rc, value = await b.dpidr()
    assert rc == OK and value == DPIDR, (rc, hex(value))           # T11/T12
    assert b.target.resets == 1
    # T09/T10/T13: only pads 0 (SWCLK) and 1 (SWDIO) ever driven on Site 2;
    # SWDIO direction alternated between host and target without contention.
    assert b.drive_seen[2] == 0x3 and b.drive_seen[1] == 0
    assert b.host_swdio > 0 and b.target_swdio > 0
    mark = len(b.log)
    rc, rep = await b.release(2)
    assert rc == OK and rep.stage == DONE, (rc, rep.stage, rep.router_rc)
    off = b.index("w", swd2 + SWD_MODE, 0, mark)
    clear = b.index("w", pr2 + REG_SHADOW_LO, 0, mark)
    recommit = b.index("w", pr2 + REG_COMMIT, 1, mark)
    assert None not in (off, clear, recommit) and off < clear < recommit   # T16
    assert (rep.active, rep.pad_oe, rep.native_lock) == (0, 0, 0)        # T17
    assert await b.reg(pr2 + REG_ACTIVE_LO) == 0 and await b.reg(swd2 + SWD_MODE) == 0
    await Timer(50, units="ns")
    assert int(dut.s2_drive.value) == 0 and not b.lock_seen
    assert rep.safety_lost == 0 and rep.status & 0x8 and not b.router_slverr()


@cocotb.test()
async def t29_repeated_engage_dpidr_release_cycles(dut):
    b = await bench(dut)
    for cycle in range(3):
        b.init(2)
        rc, rep = await b.engage(2)
        assert rc == OK and rep.stale_route == 0 and rep.recovered == 0, (cycle, rep.stage)
        rc, value = await b.dpidr()
        assert rc == OK and value == DPIDR, (cycle, rc, hex(value))
        rc, rep = await b.release(2)
        assert rc == OK and (rep.active, rep.pad_oe) == (0, 0), (cycle, rep.stage)
    assert b.log.count(("w", PR_BASE[2] + REG_COMMIT, 1, 0)) == 6
    assert not b.lock_seen and b.drive_seen[1] == 0


@cocotb.test()
async def t28_crashed_owner_is_recovered_and_route_reproven(dut):
    """A previous owner died with SWD NORMAL and its route active: the next
    owner proves MODE_OFF first, clears the stale route, then re-commits."""
    b = await bench(dut)
    b.init(2)
    assert (await b.engage(2))[0] == OK
    b.init(2)  # fresh process: new C state, same hardware
    mark = len(b.log)
    rc, rep = await b.engage(2)
    assert rc == OK and rep.recovered == 1 and rep.stale_route == 1, (rc, rep.stage)
    off = b.index("w", SWD_BASE[2] + SWD_MODE, 0, mark)
    clear = b.index("w", PR_BASE[2] + REG_SHADOW_LO, 0, mark)
    commit = b.index("w", PR_BASE[2] + REG_SHADOW_LO, ROUTE, mark)
    normal = b.index("w", SWD_BASE[2] + SWD_MODE, 1, mark)
    assert off < clear < commit < normal
    rc, value = await b.dpidr()
    assert rc == OK and value == DPIDR
    assert (await b.release(2))[0] == OK


@cocotb.test()
async def t18_permit_low_refuses_engage_and_never_enables_swd(dut):
    """B1: PERMIT low is a deterministic refusal (STATUS.SAFE), not a bus
    error: no router write, no poison, MODE stays OFF, release succeeds."""
    b = await bench(dut, permit=(1, 0))
    b.init(2)
    rc, rep = await b.engage(2)
    assert rc != OK and rep.stage == PRECHECK and rep.router_rc == PR_SAFETY, (rep.stage, rep.router_rc)
    assert b.window_writes(2) == [] and not b.router[2].poisoned
    assert b.index("w", SWD_BASE[2] + SWD_MODE, 1) is None
    assert await b.reg(SWD_BASE[2] + SWD_MODE) == 0
    assert b.drive_seen == {1: 0, 2: 0}
    rc, rep = await b.release(2)  # nothing to clear: SAFE_OFF proven
    assert rc == OK and (rep.active, rep.pad_oe, rep.native_lock) == (0, 0, 0)
    assert not b.router_slverr()


@cocotb.test()
async def t19_fault_high_refuses_engage_and_never_enables_swd(dut):
    b = await bench(dut, fault=(0, 1))
    b.init(2)
    rc, rep = await b.engage(2)
    assert rc != OK and rep.stage == PRECHECK and rep.router_rc == PR_SAFETY
    assert b.index("w", SWD_BASE[2] + SWD_MODE, 1) is None
    assert b.drive_seen == {1: 0, 2: 0} and not b.router_slverr()


@cocotb.test()
async def t05_t06_safety_lost_between_precheck_and_commit(dut):
    """R05/R06: STATUS.SAFE read 1, then PERMIT drops / FAULT rises right
    before COMMIT. The COMMIT write itself answers AXI OKAY with a SAFETY
    receipt; nothing is enabled and the attempt is undone with receipts."""
    b = await bench(dut)
    for site_pins in ((0, 0), (1, 1)):   # (permit, fault): PERMIT drop, FAULT
        b.safety(2, 1, 0)
        await Timer(100, units="ns")
        b.init(2)
        mark = len(b.log)

        def drop(address, value, pins=site_pins):
            if address == PR_BASE[2] + REG_COMMIT:
                b.safety(2, *pins)
                b.before_write = None

        b.before_write = drop
        rc, rep = await b.engage(2)
        assert rc != OK and rep.stage == COMMIT and rep.router_rc == PR_SAFETY, (rep.stage, rep.router_rc)
        commit = b.index("w", PR_BASE[2] + REG_COMMIT, 1, mark)
        assert commit is not None and b.log[commit][3] == 0   # AXI OKAY, not SLVERR
        assert not b.router[2].poisoned and not b.router_slverr()
        assert await b.reg(PR_BASE[2] + REG_SHADOW_LO) == 0     # undone
        assert await b.reg(PR_BASE[2] + REG_ACTIVE_LO) == 0
        assert b.index("w", SWD_BASE[2] + SWD_MODE, 1, mark) is None
        assert b.drive_seen[2] == 0
        b.safety(2, 1, 0)
        await Timer(100, units="ns")
        assert int(dut.s2_drive.value) == 0              # no automatic restore


@cocotb.test()
async def t15_route_change_refused_while_swd_engine_owns_site(dut):
    """RTL fence: swd_owned blocks SHADOW/COMMIT while MODE != OFF. The C
    core refuses early from STATUS.SITE_BUSY; a raw write is answered AXI
    OKAY with a SITE_BUSY receipt and changes nothing (B1)."""
    b = await bench(dut)
    b.init(2)
    assert (await b.engage(2))[0] == OK
    mark = len(b.log)
    rc = await b.c(PRLIB.plasma_pin_router_stage_route, byref(b.router[2]), 0x23)
    assert rc == PR_BUSY and not b.router[2].poisoned and b.window_writes(2, mark) == []
    for reg, value in ((REG_SHADOW_LO, 0x23), (REG_SHADOW_HI, 0), (REG_COMMIT, 1)):
        resp = await b._axi_write(PR_BASE[2] + reg, value)
        assert resp == 0
        result = await b.reg(PR_BASE[2] + REG_RESULT)
        assert not result & 0x100 and (result >> 16) & 0x1F == 0x2 and (result >> 24) << 2 == reg
    assert await b.reg(PR_BASE[2] + REG_ACTIVE_LO) == ROUTE
    assert await b.reg(PR_BASE[2] + REG_SHADOW_LO) == ROUTE
    rc, value = await b.dpidr()
    assert rc == OK and value == DPIDR   # the active route is untouched
    # The raw writes moved RESULT.SEQ: this context's next write would be an
    # unknown outcome. Re-admission re-seeds it (read-only), then release.
    assert await b.c(PRLIB.plasma_pin_router_admit, byref(b.router[2])) == 0
    rc, rep = await b.release(2)
    assert rc == OK and (rep.active, rep.pad_oe) == (0, 0), (rep.stage, rep.router_rc)
    assert await b.reg(SWD_BASE[2] + SWD_MODE) == 0
    assert not b.router_slverr()


@cocotb.test()
async def t11_safety_lost_between_route_verification_and_normal(dut):
    """R11: FAULT right before SWD MODE_NORMAL, after every route check
    passed. The engage precheck cannot close this race: the pad guard stops
    the pads at once and SAFETY_GEN makes release report SAFETY_LOST."""
    b = await bench(dut)
    b.init(2)

    def drop(address, value):
        if address == SWD_BASE[2] + SWD_MODE and value == 1:
            b.safety(2, 1, 1)
            b.before_write = None

    b.before_write = drop
    rc, rep = await b.engage(2)
    assert rc == OK                         # the race is after the last check
    rc, value = await b.dpidr()
    assert rc != OK                         # no wire: never a DPIDR success
    assert b.drive_seen[2] == 0
    b.safety(2, 1, 0)
    await Timer(200, units="ns")
    assert int(dut.s2_drive.value) == 0
    rc, rep = await b.release(2)
    assert rc != OK and rep.stage == SAFETY_LOST and rep.safety_lost == 1
    assert (rep.active, rep.pad_oe, rep.native_lock) == (0, 0, 0)
    assert not b.router_slverr()


@cocotb.test()
async def t20_t22_fault_during_swd_releases_pads_without_restoration(dut):
    b = await bench(dut)
    b.init(2)
    assert (await b.engage(2))[0] == OK
    rc, value = await b.dpidr()
    assert rc == OK and value == DPIDR
    b.safety(2, 1, 1)                   # FAULT asserted with SWD NORMAL
    await Timer(30, units="ns")
    assert int(dut.s2_drive.value) == 0
    assert await b.reg(PR_BASE[2] + REG_ACTIVE_LO) == 0      # RTL cleared route
    status = await b.reg(PR_BASE[2] + 0x4C)
    assert status & 0x2 == 0                                  # no historical DONE
    rc, value = await b.dpidr()
    assert rc != OK                                           # no wire, no ACK
    b.safety(2, 1, 0)                   # FAULT clears: nothing comes back
    await Timer(200, units="ns")
    b.drive_seen[2] = 0
    await Timer(200, units="ns")
    assert int(dut.s2_drive.value) == 0 and b.drive_seen[2] == 0
    assert await b.reg(PR_BASE[2] + REG_ACTIVE_LO) == 0
    mark = len(b.log)
    rc, rep = await b.release(2)
    # Route clear proven, but the session lost safety: never a clean
    # SAFE_OFF even though every final readback is 0 (R12).
    assert rc != OK and rep.stage == SAFETY_LOST and rep.safety_lost == 1, (rc, rep.stage)
    assert (rep.active, rep.pad_oe, rep.native_lock) == (0, 0, 0)
    # Cleanup needed no COMMIT (ACTIVE already 0): SHADOW cleared only.
    assert b.index("w", PR_BASE[2] + REG_COMMIT, None, mark) is None
    assert await b.reg(PR_BASE[2] + REG_SHADOW_LO) == 0
    assert not b.router_slverr()


@cocotb.test()
async def t21_fault_during_cleanup_needs_no_privileged_write(dut):
    b = await bench(dut)
    b.init(2)
    assert (await b.engage(2))[0] == OK
    b.safety(2, 0, 1)                   # PERMIT low + FAULT before quit
    await Timer(30, units="ns")
    mark = len(b.log)
    rc, rep = await b.release(2)
    assert rc != OK and rep.stage == SAFETY_LOST                       # R13
    assert (rep.active, rep.pad_oe, rep.native_lock) == (0, 0, 0)
    # No COMMIT (ACTIVE already 0) and no SLVERR anywhere.
    assert b.index("w", PR_BASE[2] + REG_COMMIT, None, mark) is None
    assert all(r == 0 for _o, _a, _v, r in b.log[mark:])


@cocotb.test()
async def t25_commit_error_mid_commit_is_cleaned_and_swd_stays_off(dut):
    b = await bench(dut)
    b.init(2)

    def glitch(address, value):
        if address == PR_BASE[2] + REG_COMMIT and value == 1:
            b.safety(2, 1, 1)
            cocotb.start_soon(release_fault())

    async def release_fault():
        await Timer(40, units="ns")
        b.safety(2, 1, 0)

    b.on_write = glitch
    rc, rep = await b.engage(2)
    b.on_write = None
    assert rc != OK and rep.stage == COMMIT and rep.router_rc in (PR_REJECTED, PR_SAFETY)
    assert not b.router[2].poisoned            # STATUS.error, not a bus error
    assert not b.router_slverr()
    assert await b.reg(PR_BASE[2] + REG_SHADOW_LO) == 0     # undone
    assert await b.reg(PR_BASE[2] + REG_ACTIVE_LO) == 0
    assert b.index("w", SWD_BASE[2] + SWD_MODE, 1) is None
    assert b.drive_seen[2] == 0


@cocotb.test()
async def invalid_routes_are_refused_before_any_router_write(dut):
    b = await bench(dut)
    for route in (0x22, 0x33, 0x132, 0x42, 0x2, 0xE3):
        b.init(2)
        mark = len(b.log)
        rc, rep = await b.engage(2, route)
        assert rc != OK and rep.stage == BAD_ROUTE, (hex(route), rep.stage)
        assert b.window_writes(2, mark) == []
        assert b.index("w", SWD_BASE[2] + SWD_MODE, 1, mark) is None
        assert LIB.plasma_swd_route_check(route) != 0
    assert LIB.plasma_swd_route_check(ROUTE) == 0


@cocotb.test()
async def t23_native_lease_holder_blocks_swd_engage(dut):
    """Hardware ownership conflict: a UART lease on Site 2 is never taken over
    and SWD never acquires or releases NATIVE_LOCK."""
    b = await bench(dut)
    other = pr._Router()
    assert PRLIB.plasma_pin_router_init(byref(other), byref(b.pr_io), 2, PR_BASE[2], 64) == 0
    assert await b.c(PRLIB.plasma_pin_router_admit, byref(other)) == 0
    assert await b.c(PRLIB.plasma_pin_router_stage_route, byref(other), 4 << 20) == 0
    assert await b.c(PRLIB.plasma_pin_router_commit, byref(other), None) == 0
    assert await b.c(PRLIB.plasma_pin_router_lease_acquire, byref(other)) == 0
    assert int(dut.s2_native_lock.value) == 1
    b.init(2)
    mark = len(b.log)
    rc, rep = await b.engage(2)
    assert rc != OK and rep.stage == PRECHECK and rep.native_lock == 1
    assert b.window_writes(2, mark) == []
    assert b.index("w", SWD_BASE[2] + SWD_MODE, 1, mark) is None
    assert int(dut.s2_native_lock.value) == 1


@cocotb.test()
async def t26_site1_and_site2_routes_are_independent(dut):
    b = await bench(dut)
    b.init(1)
    b.init(2)
    assert (await b.engage(1))[0] == OK
    assert (await b.engage(2))[0] == OK
    rc, value = await b.dpidr(2)
    assert rc == OK and value == DPIDR
    assert (b.drive_seen[1] & ~0x3) == 0 and b.drive_seen[2] == 0x3
    rc, rep = await b.release(1)
    assert rc == OK and rep.active == 0
    assert await b.reg(PR_BASE[2] + REG_ACTIVE_LO) == ROUTE   # Site 2 untouched
    rc, value = await b.dpidr(2)
    assert rc == OK and value == DPIDR
    assert (await b.release(2))[0] == OK
    # Each lifecycle wrote only its own Site's windows.
    for o, a, _v, _r in b.log:
        assert (0x43C01000 <= a < 0x43C03000) or (0x43400000 <= a < 0x43420000)


@cocotb.test()
async def fixed_pin_lifecycle_never_touches_a_router_window(dut):
    """router == NULL (fixed-pin Image path) issues no Pin Router access; on
    this Universal RTL the engine is then unrouted and drives no pad."""
    b = await bench(dut)
    b.init(2)
    rc, rep = await b.engage(2, 0, router=False)
    assert rc == OK and rep.stage == DONE
    rc, value = await b.dpidr()
    assert rc != OK                       # nothing reaches the target
    assert (await b.release(2, router=False))[0] == OK
    assert all(not (0x43400000 <= a < 0x43420000) for _o, a, _v, _r in b.log)
    assert b.drive_seen == {1: 0, 2: 0}
