"""WAIT/FAULT data phase, retry and write completion (#2039).

The production C FIFO core drives the ABI-v5 Site RTL against a DP model that
follows ARM IHI 0031G B4.2.3-B4.2.7. Host-only simulation, no hardware
evidence. A test that fails for a mutated copy of the RTL or of the C core is
listed in test_swd_wait_recovery_rtl.py.
"""
import os
import random
from ctypes import byref, c_uint32

import cocotb
from cocotb.triggers import FallingEdge

from swd_c_core_bridge import (ACK_FAULT, ACK_WAIT, AP0_R, AP0_W, BAD_RESPONSE,
                               Bench, BufferedTarget, DP_ABORT_W, DP_CTRL_R,
                               DP_CTRL_W, DP_DPIDR_R, DP_RDBUFF_R, DP_SELECT_W,
                               OK, load_library, slot)

LIB = load_library()
ORUN, NO_ORUN = 0x50000001, 0x50000000
STICKY = 0xB2
DRAIN = 934  # SWCLK periods: 16 transfers of 54, and the ABORT up to its ACK


async def bench(dut, ctrl=ORUN, half=4, **target):
    b = Bench(dut, LIB, BufferedTarget(**target))
    await b.start()
    await b.connect(half=half, ctrl=ctrl)
    return b


async def write(b, cmd, value, idle=0):
    assert await b.call("plasma_swd_fifo_queue_write", cmd, value, idle) == OK


async def read(b, cmd, destination=None, idle=0):
    assert await b.call("plasma_swd_fifo_queue_read", cmd, destination, idle) == OK


async def run(b):
    return await b.call("plasma_swd_fifo_run")


def aborts(b, since=0):
    return [v for ap, addr, v in b.target.writes[since:] if not ap and addr == 0]


def shape(b, mark, count):
    """Host SWDIO enable and value at each rising SWCLK edge."""
    edges = b.target.wire[mark:mark + count]
    return ("".join("H" if oe else "z" for oe, _, _ in edges),
            [v for oe, v, _ in edges if oe])


def refused(is_read, orun, idle):
    """Figures B4-3, B4-4 (no data phase), B4-6 (read) and B4-7 (write)."""
    if not orun:
        return "H" * 8 + "z" * 5 + "H" * idle
    if is_read:
        return "H" * 8 + "z" * 4 + "z" * 33 + "z" + "H" * idle
    return "H" * 8 + "z" * 5 + "H" * 33 + "H" * idle


async def check_shape(b, is_read, ack, orun, idle):
    """One refused AP transfer: exact clocks, ownership and values, and the
    very next transfers are understood without a line reset."""
    b.target.ack_script.append(ack)
    mark, log = len(b.target.wire), len(b.log)
    if is_read:
        await read(b, AP0_R, None, idle)
    else:
        await write(b, AP0_W, 0xFFFFFFFF, idle)
    rc = await run(b)
    # Without ORUNDETECT the RDBUFF read behind a refused write is executed:
    # the C core reports that and repeats nothing.
    expected = ACK_FAULT if ack == 4 else OK if orun or is_read else BAD_RESPONSE
    assert rc == expected, (rc, is_read, ack, orun)
    first = next(v for op, off, v, _ in b.log[log:] if op == "r" and off == 0x18)
    # No parity check of a phase that nobody drives: the status stays.
    assert (first & 0xF, first >> 4 & 7) == ((3, 2) if ack == 2 else (4, 4))
    expect = refused(is_read, orun, idle)
    owner, driven = shape(b, mark, len(expect))
    assert owner == expect, (is_read, ack, orun, idle, owner)
    assert not any(driven[8:])  # ignored data, parity and idle are all zero
    await write(b, DP_ABORT_W, 0x1E)
    await write(b, AP0_W, 0xA0 + idle)
    assert await run(b) == OK
    assert b.target.scratch == 0xA0 + idle and b.target.resets == 1


@cocotb.test()
async def refused_transfers_have_the_exact_wire_shape(dut):
    b = await bench(dut)
    for idle in (8, 32, 33, 255):
        for ack in (2, 4):
            for is_read in (True, False):
                await check_shape(b, is_read, ack, True, idle)
    await b.quiesce()


@cocotb.test()
async def refused_transfers_without_orundetect_have_no_data_phase(dut):
    b = await bench(dut, ctrl=NO_ORUN)
    for idle in (8, 32, 33, 255):
        for ack in (2, 4):
            for is_read in (True, False):
                await check_shape(b, is_read, ack, False, idle)
    await b.quiesce()


@cocotb.test()
async def data_phase_follows_only_accepted_ctrl_stat_accesses(dut):
    b = await bench(dut)
    await check_shape(b, True, 4, True, 8)
    # Off and on again, in one queue with the refused transfer behind it.
    for ctrl, orun, rc in ((NO_ORUN, False, BAD_RESPONSE), (ORUN, True, OK)):
        await read(b, DP_CTRL_R)  # else the C core adds it after a failed run
        assert await run(b) == OK
        b.target.ack_script.extend([1, 2])
        await write(b, DP_CTRL_W, ctrl)
        mark = len(b.target.wire) + 54
        await write(b, AP0_W, 5)
        assert await run(b) == rc
        expect = refused(False, orun, 8)
        assert shape(b, mark, len(expect))[0] == expect
    # A refused CTRL/STAT write changes neither the target nor the engine.
    b.target.ack_script.append(4)
    await write(b, DP_CTRL_W, NO_ORUN)
    assert await run(b) == ACK_FAULT and b.target.control & 1
    await write(b, DP_ABORT_W, 0x1E)
    assert await run(b) == OK
    await check_shape(b, True, 4, True, 8)
    # DP 0x4 in another bank (DLCR) is not CTRL/STAT.
    b.target.ack_script.extend([1, 1, 1])
    await write(b, DP_SELECT_W, 1)
    await write(b, DP_CTRL_W, 0x40)
    await write(b, DP_SELECT_W, 0)
    assert await run(b) == OK and b.target.dlcr == 0x40
    await check_shape(b, False, 4, True, 8)
    await b.quiesce()


@cocotb.test()
async def data_phase_survives_a_new_owner_and_an_fpga_reset(dut):
    b = await bench(dut)

    async def readmit():
        await b.init()
        assert await b.call("plasma_swd_fifo_admit") == OK
        assert await b.call("plasma_swd_fifo_set_half_period", 4) == OK
        b.target.resets = 0
        assert await b.call("plasma_swd_fifo_queue_line_reset") == OK
        b.fifo.mode_known = True  # the RTL alone: the C core does not ask
        await read(b, DP_DPIDR_R)
        await write(b, DP_ABORT_W, 0x1E)

    async def fpga_reset():
        dut.rst_n.value = 0
        for _ in range(4):
            await FallingEdge(dut.clk)
        dut.rst_n.value = 1
        await FallingEdge(dut.clk)

    # MODE OFF, new owner, line reset: the target keeps ORUNDETECT.
    await b.quiesce()
    await readmit()
    assert await run(b) == OK
    await check_shape(b, True, 2, True, 8)
    await b.quiesce()
    # FPGA reset: not known until CTRL/STAT is read; a WAIT before is safe.
    await fpga_reset()
    await readmit()
    b.target.ack_script.extend([1, 1, 2])
    await write(b, DP_SELECT_W, 0)
    assert await run(b) == OK
    await check_shape(b, False, 2, True, 8)
    await b.quiesce()
    # The same with a target whose ORUNDETECT is off: the write is harmless,
    # and the CTRL/STAT read tells the engine.
    b.target.control &= ~1
    await fpga_reset()
    await readmit()
    b.target.ack_script.extend([1, 1, 2])
    await write(b, DP_SELECT_W, 0)
    await read(b, DP_CTRL_R)
    assert await run(b) == OK
    await check_shape(b, True, 2, False, 8)
    await b.quiesce()


@cocotb.test()
async def mode_is_learned_before_the_first_refusal(dut):
    """No assumption about the target: neither side tells the client that
    ORUNDETECT changed, and the first transfer after the connection is refused."""
    b = await bench(dut)
    for event in ("fpga_reset", "target_power_cycle", "other_target", "new_owner"):
        for before, now in ((ORUN, NO_ORUN), (NO_ORUN, ORUN), (ORUN, ORUN),
                            (NO_ORUN, NO_ORUN)):
            if event == "target_power_cycle" and now == ORUN or \
                    event == "new_owner" and before != now:
                continue  # cannot happen
            assert await b.reconnect(ctrl=before) == 0x2BA01477
            await b.quiesce()
            if event == "fpga_reset":
                dut.rst_n.value = 0
                for _ in range(4):
                    await FallingEdge(dut.clk)
                dut.rst_n.value = 1
                await FallingEdge(dut.clk)
            if event != "new_owner":
                b.target.control = now & 1
            await b.init()
            assert await b.call("plasma_swd_fifo_admit") == OK
            assert await b.call("plasma_swd_fifo_set_half_period", 4) == OK
            for is_read in (True, False):
                assert await b.call("plasma_swd_fifo_queue_line_reset") == OK
                await read(b, DP_DPIDR_R)
                await write(b, DP_ABORT_W, 0x1E)
                assert await run(b) == OK
                # The CTRL/STAT read of the C core, then the refused transfer.
                b.target.ack_script.extend([1, 2])
                mark = len(b.target.wire) + 54
                await (read(b, AP0_R) if is_read else write(b, AP0_W, 0xFFFFFFFF))
                rc = await run(b)
                orun = bool(now & 1)
                assert rc == (OK if orun or is_read else BAD_RESPONSE)
                expect = refused(is_read, orun, 8)
                assert shape(b, mark, len(expect))[0] == expect, (event, before, now)
    await b.quiesce()


@cocotb.test()
async def last_write_behind_a_wait_is_not_lost(dut):
    # Flash half-word, 70 us at most (DS5319): 140 clocks at 2 MHz, 350 at 5 MHz.
    for depth, busy in ((1, 140), (2, 140), (1, 350)):
        b = await bench(dut, depth=depth, busy=busy)
        value = 0
        for n in (1, 2, 3, 4, 16):
            sent = [value + 1 + i for i in range(n)]
            value += n
            done, resets = len(b.target.executed), b.target.resets
            for v in sent:
                await write(b, AP0_W, v)
            where = (depth, busy, n, b.target.executed, b.target.dropped)
            assert await run(b) == OK, where
            assert b.target.executed[done:] == sent and not b.target.dropped, where
            assert b.target.resets == resets and b.target.idle
        await b.quiesce()
    # Without ORUNDETECT nothing is lost either, and nothing is executed twice.
    b = await bench(dut, ctrl=NO_ORUN, depth=1, busy=100)
    await write(b, AP0_W, 1)
    await write(b, AP0_W, 2)
    assert await run(b) == OK
    assert b.target.accepted == b.target.executed == [1, 2]
    await b.quiesce()


@cocotb.test()
async def wait_at_any_position_keeps_order_and_repeats_nothing(dut):
    b = await bench(dut)
    n = 20
    value = 0
    for position in (0, 7, 15, n - 1):
        for waits in (1, 3):
            sent = [value + i for i in range(n)]
            value += n
            done, writes, resets = (len(b.target.executed),
                                    len(b.target.writes), b.target.resets)
            # Every later answer is computed: FAULT while STICKYORUN is set.
            left, base = [waits], b.target._ack

            def ack():
                if b.target.request == (True, False, 0) and left[0] and \
                        len(b.target.executed) - done == position and \
                        not b.target.control & STICKY:
                    left[0] -= 1
                    b.target.ack_script.append(2)
                return base()
            b.target._ack = ack
            for v in sent:
                await write(b, AP0_W, v)
            assert await run(b) == OK
            b.target._ack = base
            assert b.target.executed[done:] == sent and not left[0]
            assert aborts(b, writes) == [0x10] * waits
            assert b.target.resets == resets
    await b.quiesce()


@cocotb.test()
async def endless_wait_stops_at_the_retry_limit(dut):
    b = await bench(dut, busy=10**9)
    await write(b, AP0_W, 1)
    await write(b, AP0_W, 2)
    writes = len(b.target.writes)
    assert await run(b) == ACK_WAIT
    assert b.fifo.blocked and aborts(b, writes) == [0x10] * 64
    assert b.target.accepted == [1] and b.target.executed == []
    await b.quiesce()


async def check_wait_lengths(dut, half, *cases):
    """One AP access takes us microseconds. The limits of the C core are counts
    of transfers, so a faster SWCLK leaves the target less time."""
    for us, depth, expect in cases:
        where = (half, us, depth)
        b = await bench(dut, half=half, depth=depth, busy=us * 50 // half)
        for v in (1, 2, 3):
            await write(b, AP0_W, v)
        assert await run(b) == expect, where
        t = b.target
        started = [t.active[2]] if t.active else []
        assert t.accepted == t.executed + started + t.dropped, where
        assert t.accepted == [1, 2, 3][:len(t.accepted)], where  # none twice
        assert bool(t.dropped) == bool(t.control & 0x80), where
        assert (expect == ACK_FAULT) == bool(t.dropped), where
        assert (expect == OK) == (t.executed == [1, 2, 3]), where
        assert b.fifo.blocked == (expect == ACK_WAIT), where
        t.active = None
        await b.quiesce()


# Flash half-word of the STM32F103: 70 us at most (DS5319).
@cocotb.test()
async def waits_at_12_5_mhz_are_finished_or_reported(dut):
    await check_wait_lengths(dut, 4, (20, 0, OK), (20, 1, OK), (70, 0, OK),
                             (70, 1, OK), (100, 1, ACK_FAULT))


@cocotb.test()
async def long_waits_at_12_5_mhz_end_at_the_retry_limit(dut):
    await check_wait_lengths(dut, 4, (300, 0, OK), (1000, 0, ACK_WAIT))


@cocotb.test()
async def waits_at_5_mhz_are_finished_or_reported(dut):
    await check_wait_lengths(dut, 10, (70, 0, OK), (70, 1, OK),
                             (250, 1, ACK_FAULT))


@cocotb.test()
async def waits_at_2_mhz_are_finished_or_reported(dut):
    await check_wait_lengths(dut, 25, (70, 1, OK), (600, 1, ACK_FAULT))


@cocotb.test()
async def the_drain_is_the_same_number_of_clocks_at_every_clock(dut):
    """The longest AP access behind which no buffered write is lost. The write
    must only have started when the ABORT comes, so one access has to fit."""
    async def lost(half, busy):
        b = await bench(dut, half=half, depth=1, busy=busy)
        await write(b, AP0_W, 1)
        await write(b, AP0_W, 2)
        rc, t = await run(b), b.target
        assert t.executed + t.dropped == [1, 2] and rc in (OK, ACK_FAULT), busy
        assert (rc == OK) == (not t.dropped), busy
        t.active = None
        await b.quiesce()
        return rc != OK

    for half in (4, 25):
        assert not await lost(half, DRAIN), half
        assert await lost(half, DRAIN + 1), half


@cocotb.test()
async def the_last_allowed_repeat_still_succeeds(dut):
    for waits, expect in ((64, OK), (65, ACK_WAIT)):
        b = await bench(dut)
        writes = len(b.target.writes)
        left, base = [waits], b.target._ack

        def ack():
            if b.target.request == (True, False, 0) and left[0] and \
                    not b.target.control & STICKY:
                left[0] -= 1
                b.target.ack_script.append(2)
            return base()
        b.target._ack = ack
        await write(b, AP0_W, 1)
        assert await run(b) == expect and left == [0]
        assert aborts(b, writes) == [0x10] * 64
        assert b.target.executed == ([1] if expect == OK else [])
        assert b.fifo.blocked == (expect != OK)
        if expect != OK:  # the client cannot start a second round of repeats
            assert await b.call("plasma_swd_fifo_queue_write", AP0_W, 1, 0) != OK
        await b.quiesce()


@cocotb.test()
async def transfer_timeout_is_exact_and_nothing_is_sent_again(dut):
    """The limit counts FPGA clocks, so it needs 54 SWCLK periods. Production:
    1,000,000 clocks, which a transfer reaches below 5.4 kHz (idle 8)."""
    for half in (4, 10, 25):
        need = 54 * 2 * half
        for budget, expect in ((need + 4, OK), (need - 2 * half, BAD_RESPONSE)):
            b = await bench(dut, half=half)
            await write(b, DP_SELECT_W, 0)
            assert await run(b) == OK
            assert await b.write(0x0C, budget) == 0
            await write(b, AP0_W, 1)
            await write(b, AP0_W, 2)
            assert await run(b) == expect, (half, budget)
            # Timed out in its idle clocks: 1 was written, the result is
            # unknown, it is reported and neither 1 nor 2 is sent again.
            assert b.target.executed == ([1, 2] if expect == OK else [1])
            assert await b.write(0x0C, 1000000) == 0
            assert await b.reconnect(ctrl=ORUN) == 0x2BA01477
            assert b.target.executed == ([1, 2] if expect == OK else [1])
            await b.quiesce()


@cocotb.test()
async def ok_means_that_buffered_writes_are_finished(dut):
    # 60 clocks per access and 54 per transfer: 3 is still running when it is
    # answered OK, so RDBUFF gets a WAIT first.
    b = await bench(dut, depth=3, busy=60)
    for v in (1, 2, 3):
        await write(b, AP0_W, v)
    assert await run(b) == OK
    assert b.target.idle and b.target.executed == [1, 2, 3]
    # In one queue: accesses that would drop a buffered write come after it.
    for v, never_waits in ((4, DP_DPIDR_R), (5, DP_CTRL_R)):
        await write(b, AP0_W, v)
        await read(b, never_waits)
    await write(b, AP0_W, 6)
    await write(b, DP_ABORT_W, 0x1E)
    await write(b, AP0_W, 7)
    assert await b.call("plasma_swd_fifo_queue_line_reset") == OK
    assert await run(b) == OK
    assert b.target.executed == list(range(1, 8)) and not b.target.dropped
    await b.quiesce()


@cocotb.test()
async def dropped_write_is_reported_and_stays_visible(dut):
    b = await bench(dut, depth=1, busy=3000)
    for v in (1, 2):
        await write(b, AP0_W, v)
    writes = len(b.target.writes)
    # 1 runs, 2 is buffered, RDBUFF gets WAIT; the ABORT makes the DP drop 2.
    assert await run(b) == ACK_FAULT
    assert aborts(b, writes) == [0x10] and b.target.dropped == [2]
    assert b.target.accepted == [1, 2]  # not sent again
    assert b.target.control & 0x80
    assert not b.fifo.blocked
    await b.quiesce()


@cocotb.test()
async def failed_write_is_reported_at_any_position(dut):
    for bad in (1, 2, 3):
        b = await bench(dut, depth=0, busy=60)
        b.target.bus_errors = {bad}
        for v in (1, 2, 3):
            await write(b, AP0_W, v)
        assert await run(b) == ACK_FAULT, bad
        assert b.target.executed == list(range(1, bad))
        assert b.target.control & 0x20
        b.target.active = None
        assert await b.reconnect(ctrl=ORUN) == 0x2BA01477
        await b.quiesce()


@cocotb.test()
async def posted_reads_are_matched_or_reported(dut):
    b = await bench(dut)
    b.target.read_values = iter(range(0x100, 0x200))
    got = (c_uint32 * 5)()
    # Six AP reads and RDBUFF: every result belongs to the read before it.
    await read(b, AP0_R)
    for i in range(4):
        await read(b, AP0_R, slot(got, i))
    await read(b, DP_RDBUFF_R, slot(got, 4))
    assert await run(b) == OK and list(got) == list(range(0x100, 0x105))
    # The AP is slow: the result is wanted, but ABORT would lose it.
    b.target.busy = 200
    one = c_uint32(0x5A5A)
    await read(b, AP0_R)
    await read(b, DP_RDBUFF_R, byref(one))
    writes = len(b.target.writes)
    assert await run(b) == ACK_WAIT
    assert one.value == 0x5A5A and aborts(b, writes) == []
    assert not b.fifo.blocked
    assert await b.reconnect(ctrl=ORUN) == 0x2BA01477
    # The same over two queues.
    await read(b, AP0_R)
    assert await run(b) == OK
    await read(b, DP_RDBUFF_R, byref(one))
    assert await run(b) == ACK_WAIT and one.value == 0x5A5A
    assert await b.reconnect(ctrl=ORUN) == 0x2BA01477
    # Nobody wants the result: the refused transfer is repeated.
    await read(b, AP0_R)
    await write(b, AP0_W, 9)
    assert await run(b) == OK and b.target.executed == [9]
    await b.quiesce()


@cocotb.test()
async def transfer_executed_past_a_wait_is_never_replayed(dut):
    b = await bench(dut, ctrl=NO_ORUN)  # nothing stops the transfers behind it
    b.target.ack_script.append(2)
    await write(b, AP0_W, 1)
    await write(b, AP0_W, 2)
    assert await run(b) == BAD_RESPONSE
    assert b.target.accepted == [2]
    await b.quiesce()


@cocotb.test()
async def random_traffic_never_reports_a_false_ok(dut):
    seed = int(os.environ.get("PLASMA_SWD_SEED", "2039"))
    rng = random.Random(seed)
    outcome = {True: 0, False: 0}
    for case in range(6):
        busy = rng.choice([0, 30, 60, 120, 400])
        b = await bench(dut, depth=rng.choice([0, 1, 2]),
                        busy=lambda: rng.randint(busy // 2, busy))
        t = b.target
        sent, wanted, n = [], [], rng.randint(3, 22)
        got = (c_uint32 * n)()
        if rng.random() < 0.2:
            t.bus_errors = {rng.randint(1, n)}
        for i in range(n):
            kind = rng.choice("wwwwrdca")
            if kind == "w":
                sent.append(len(sent) + 1)
                await write(b, AP0_W, sent[-1], rng.choice([0, 0, 40]))
            elif kind == "r" and sent:
                await read(b, AP0_R)
                await read(b, DP_RDBUFF_R, slot(got, i))
                wanted.append((i, sent[-1]))
            elif kind == "a":
                await write(b, DP_SELECT_W, 0)
            else:
                await read(b, DP_DPIDR_R if kind == "d" else DP_CTRL_R)
        ok = await run(b) == OK
        outcome[ok] += 1
        where = (seed, case, busy, t.depth, sent, t.executed, t.dropped)
        assert t.accepted == sorted(set(t.accepted)), where  # nothing twice
        assert t.executed == sorted(set(t.executed)), where  # and in order
        if ok:
            assert t.executed == sent and t.idle and not t.dropped, where
            assert [got[i] for i, _ in wanted] == [v for _, v in wanted], where
        else:
            assert not any(got), where
        if not b.fifo.blocked:
            await b.quiesce()
    dut._log.info("random traffic seed %d: %s", seed, outcome)
    assert outcome[True] and outcome[False], outcome
