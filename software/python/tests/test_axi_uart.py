"""UART transport candidate: fake MMIO only, no physical access."""
from collections import deque

import pytest

from plasma_interfaces.axi_uart import (
    AxiUartTransport, UartConfig, UartTransportError, SUPPORTED_BAUD,
    DATA, IER, FCR, LCR, MCR, LSR, DLAB, DR, OE, PE, FE, BI,
    THRE, TEMT, RX_ERROR,
)

BASE = 0x43100000


class FakeUart:
    def __init__(self):
        self.regs = {LCR: 3, IER: 0, MCR: 0}
        self.dll = 0
        self.dlm = 0
        self.fcr = 0
        self.rx = deque()
        self.tx = []
        self.writes = []
        self.flags = 0
        self.empty = THRE | TEMT
        self.bad_divisor = False

    def read32(self, address):
        offset = address - BASE
        dlab = self.regs[LCR] & DLAB
        if offset == DATA:
            return (self.dll ^ int(self.bad_divisor)) if dlab else self.rx.popleft()
        if offset == IER and dlab:
            return self.dlm
        if offset == FCR:
            return self.fcr if dlab else (0xC1 if self.fcr & 1 else 1)
        if offset == LSR:
            value = self.empty | (DR if self.rx else 0) | self.flags
            self.flags = 0
            return value
        return self.regs[offset]

    def write32(self, address, value):
        offset = address - BASE
        self.writes.append((offset, value))
        dlab = self.regs[LCR] & DLAB
        if offset == DATA:
            if dlab:
                self.dll = value
            else:
                self.tx.append(value)
        elif offset == IER and dlab:
            self.dlm = value
        elif offset == FCR:
            self.fcr = value & 0xC1
            if value & 2:
                self.rx.clear()
        else:
            self.regs[offset] = value


def driver(fake, cfg=None, **kwargs):
    return AxiUartTransport(fake.read32, fake.write32, base=BASE,
                            config=cfg or UartConfig(115200), **kwargs)


@pytest.mark.parametrize("baud,divisor", zip(SUPPORTED_BAUD, (313, 156, 78, 52, 26, 13, 6, 4, 3)))
def test_rate_divisor_and_programming_order(baud, divisor):
    fake = FakeUart()
    cfg = UartConfig(baud)
    dut = driver(fake, cfg)
    dut.configure()
    assert cfg.divisor == divisor
    assert abs(cfg.actual_baud - baud) <= baud * 0.02
    assert fake.writes[:6] == [
        (IER, 0), (MCR, 0), (LCR, 0x83), (DATA, divisor & 255),
        (IER, divisor >> 8), (LCR, 3),
    ]
    assert fake.dll | fake.dlm << 8 == divisor
    assert dut.safe_cleanup()


@pytest.mark.parametrize("bits", [5, 6, 7, 8])
@pytest.mark.parametrize("parity,parity_bits", [("none", 0), ("odd", 8), ("even", 24)])
@pytest.mark.parametrize("long_stop", [False, True])
@pytest.mark.parametrize("trigger", [1, 4, 8, 14])
def test_frame_and_fifo(bits, parity, parity_bits, long_stop, trigger):
    fake = FakeUart()
    stop = (3 if bits == 5 else 4) if long_stop else 2
    cfg = UartConfig(1_000_000, bits, parity, stop, trigger)
    dut = driver(fake, cfg)
    dut.configure()
    assert fake.regs[LCR] == bits - 5 | parity_bits | (4 if long_stop else 0)
    assert fake.fcr == 1 | ((1, 4, 8, 14).index(trigger) << 6)
    payload = bytes(i & ((1 << bits)-1) for i in range(33))
    dut.write(payload, 1)
    assert bytes(fake.tx) == payload
    fake.rx.extend(payload)
    assert dut.read(len(payload), 1) == payload
    assert dut.safe_cleanup()


@pytest.mark.parametrize("kwargs", [
    {"baud": 460800}, {"baud": 921600}, {"baud": True}, {"baud": 0},
    {"data_bits": 9}, {"data_bits": True}, {"parity": "mark"},
    {"stop_bits_x2": 3}, {"data_bits": 5, "stop_bits_x2": 4},
    {"rx_trigger": 16},
])
def test_invalid_config(kwargs):
    with pytest.raises(ValueError, match="UART_CONFIG_UNSUPPORTED"):
        UartConfig(**({"baud": 115200} | kwargs))


def test_busy_prevents_writes_and_active_config_rejected():
    fake = FakeUart()
    dut = driver(fake)
    fake.empty = THRE
    with pytest.raises(UartTransportError, match="UART_NOT_QUIESCENT"):
        dut.configure()
    assert not fake.writes
    fake.empty = THRE | TEMT
    dut.configure()
    before = fake.writes.copy()
    with pytest.raises(UartTransportError, match="UART_CONFIGURATION_SESSION_ACTIVE"):
        dut.configure()
    assert fake.writes == before


def test_divisor_mismatch_seals_without_retry():
    fake = FakeUart()
    fake.bad_divisor = True
    dut = driver(fake)
    with pytest.raises(UartTransportError, match="UART_DIVISOR_READBACK") as exc:
        dut.configure()
    assert exc.value.uncertain and not dut.safe_cleanup()
    assert fake.writes.count((DATA, 26)) == 1


@pytest.mark.parametrize("flag", [OE, PE, FE, BI, RX_ERROR])
def test_line_error_latched_even_if_status_read_clears_it(flag):
    fake = FakeUart()
    dut = driver(fake)
    dut.configure()
    fake.flags = flag
    with pytest.raises(UartTransportError, match="UART_LINE_ERROR") as exc:
        dut.read_status()
    assert exc.value.uncertain and exc.value.lsr & flag
    assert not dut.safe_cleanup()


def test_timeout_and_cancel_fail_closed():
    fake = FakeUart()
    ticks = iter([0, 0, 0.1, 0.2])
    dut = driver(fake, clock=lambda: next(ticks, 1))
    dut.configure()
    with pytest.raises(UartTransportError, match="UART_TIMEOUT"):
        dut.read(1, 0.1)
    assert not dut.safe_cleanup()

    fake = FakeUart()
    cancelled = [False]
    dut = driver(fake, cancel=lambda: cancelled[0])
    dut.configure()
    cancelled[0] = True
    with pytest.raises(UartTransportError, match="UART_CANCELLED"):
        dut.write(b"x", 1)
    assert not fake.tx and not dut.safe_cleanup()


def test_no_live_access_after_unknown_mmio():
    fake = FakeUart()
    def write(address, value):
        if address == BASE + DATA:
            raise OSError("bus")
        fake.write32(address, value)
    dut = AxiUartTransport(fake.read32, write, base=BASE, config=UartConfig(115200))
    with pytest.raises(UartTransportError, match="UART_MMIO_UNCERTAIN"):
        dut.configure()
    assert dut.uncertain
    before = fake.writes.copy()
    assert not dut.safe_cleanup()
    assert fake.writes == before


def test_cleanup_requires_transmitter_empty_and_no_unconsumed_rx():
    fake = FakeUart()
    dut = driver(fake)
    dut.configure()
    fake.rx.append(0x42)
    assert not dut.safe_cleanup()
    assert dut.uncertain
