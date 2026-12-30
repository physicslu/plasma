"""Eight Sites at once: WAIT, FAULT, parity, timeout and no ACK on some Sites
never change the traffic of another one. Host-only RTL simulation."""
from ctypes import byref, c_uint32

import cocotb
from cocotb.triggers import Combine

from swd_c_core_bridge import (ACK_FAULT, AP0_R, AP0_W, BAD_RESPONSE, Bench,
                               BufferedTarget, DP_RDBUFF_R, IO_UNCERTAIN, OK,
                               load_library)

LIB = load_library()


class Site:
    """Signals of one generate scope, with the names Bench expects."""

    def __init__(self, scope):
        self.__dict__["_scope"] = scope

    def __getattr__(self, name):
        return getattr(self._scope.u_tb if name == "u_site" else self._scope, name)


@cocotb.test()
async def eight_sites_are_isolated(dut):
    benches = [Bench(Site(dut.g_site[s]), LIB, BufferedTarget()) for s in range(8)]
    outcome = {}

    async def traffic(s):
        b, t = benches[s], benches[s].target
        await b.start()
        await b.connect(ctrl=0x50000001)
        for batch in range(3):
            values = [(s << 16) | (batch << 8) | i for i in range(12)]
            if batch == 1:
                if s in (1, 5):
                    t.ack_script.extend([1] * 4 + [2])
                elif s == 2:
                    t.ack_script.extend([1] * 4 + [4])
                elif s == 3:
                    t.silent = True
                elif s == 4:
                    assert await b.write(0x0C, 20) == 0
                elif s == 6:
                    t.parity_fault = True
                elif s == 7:
                    t.busy = 130  # a WAIT at almost every write
            done = len(t.executed)
            for v in values:
                assert await b.call("plasma_swd_fifo_queue_write", AP0_W, v, 0) == OK
            last = c_uint32(0)
            if s != 7:
                assert await b.call("plasma_swd_fifo_queue_read", AP0_R, None, 0) == OK
                assert await b.call("plasma_swd_fifo_queue_read", DP_RDBUFF_R,
                                    byref(last), 0) == OK
            rc = await b.call("plasma_swd_fifo_run")
            outcome[s, batch] = rc
            if rc == OK:
                assert t.executed[done:] == values, (s, batch)
                assert s == 7 or last.value == values[-1]
            else:
                t.silent = t.parity_fault = False
                assert t.executed[done:] == values[:len(t.executed) - done]
                assert await b.write(0x0C, 1000000) == 0
                if b.fifo.blocked:  # a push after the timeout was refused
                    assert s == 4 and await b.quiesce() == 1
                    await b.connect(ctrl=0x50000001)
                else:
                    assert await b.reconnect(ctrl=0x50000001) == 0x2BA01477
        assert t.resets == (2 if s in (2, 3, 4, 6) else 1), (s, t.resets)
        await b.quiesce()

    await Combine(*[cocotb.start_soon(traffic(s)) for s in range(8)])
    bad = {k: v for k, v in outcome.items() if v != OK}
    assert bad == {(2, 1): ACK_FAULT, (3, 1): BAD_RESPONSE,
                   (4, 1): IO_UNCERTAIN, (6, 1): BAD_RESPONSE}, bad
    assert len(outcome) == 24
