"""Host-testable AMD AXI UART 16550 transport (PG143 v2.0).

48 MHz XIN, 100 MHz AXI. The caller must provide exclusive, admitted MMIO
and keep the Router disconnected during configuration. This module neither
opens /dev/mem nor grants admission, nor implements a DUT bootloader.
"""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
import math
from threading import RLock
import time
from typing import Callable

DATA, IER, FCR, LCR, MCR, LSR = range(0x1000, 0x1018, 4)
DLAB = 0x80
DR, OE, PE, FE, BI, THRE, TEMT, RX_ERROR = (1 << i for i in range(8))
ERROR_MASK = OE | PE | FE | BI | RX_ERROR
REFERENCE_HZ = 48_000_000
SUPPORTED_BAUD = (9600, 19200, 38400, 57600, 115200, 230400,
                  500000, 750000, 1000000)


@dataclass(frozen=True)
class UartConfig:
    baud: int
    data_bits: int = 8
    parity: str = "none"
    stop_bits_x2: int = 2
    rx_trigger: int = 1

    def __post_init__(self) -> None:
        if (type(self.baud) is not int or self.baud not in SUPPORTED_BAUD
                or type(self.data_bits) is not int or self.data_bits not in (5, 6, 7, 8)
                or type(self.parity) is not str or self.parity not in ("none", "odd", "even")
                or type(self.stop_bits_x2) is not int
                or self.stop_bits_x2 not in (2, 3 if self.data_bits == 5 else 4)
                or type(self.rx_trigger) is not int or self.rx_trigger not in (1, 4, 8, 14)):
            raise ValueError("UART_CONFIG_UNSUPPORTED")
        if abs(self.actual_baud - self.baud) * 100 > self.baud * 2:
            raise ValueError("UART_BAUD_TOLERANCE")

    @property
    def divisor(self) -> int:
        ideal = Fraction(REFERENCE_HZ, 16 * self.baud)
        low = ideal.numerator // ideal.denominator
        return min((n for n in (low, low + 1) if 1 <= n <= 65535),
                   key=lambda n: (abs(Fraction(REFERENCE_HZ, 16*n) - self.baud), -n))

    @property
    def actual_baud(self) -> Fraction:
        return Fraction(REFERENCE_HZ, 16 * self.divisor)

    @property
    def line_control(self) -> int:
        return ((self.data_bits - 5) | (4 if self.stop_bits_x2 != 2 else 0)
                | {"none": 0, "odd": 8, "even": 24}[self.parity])

    @property
    def fifo_control(self) -> int:
        return 1 | ((1, 4, 8, 14).index(self.rx_trigger) << 6)


class UartTransportError(RuntimeError):
    def __init__(self, code: str, *, uncertain: bool = False, lsr: int = 0):
        self.code, self.uncertain, self.lsr = code, uncertain, lsr
        super().__init__(code)


class AxiUartTransport:
    """Single-session polling transport, no retry or automatic live access.

    A per-instance lock serializes DLAB and data accesses; the surrounding
    Site owner must exclude all other MMIO and kernel/IRQ access. LSR errors
    are destructive reads: every read goes through _status. No assertion of
    physical Linux FIFO service latency or electrical safe-off is made.
    """
    def __init__(self, read32: Callable[[int], int],
                 write32: Callable[[int, int], None], *, base: int,
                 config: UartConfig, clock: Callable[[], float] = time.monotonic,
                 cancel: Callable[[], bool] = lambda: False):
        if (type(base) is not int or base not in
                tuple(0x43100000 + i*0x10000 for i in range(4))
                or not isinstance(config, UartConfig)):
            raise ValueError("UART_TRANSPORT_CONFIG_INVALID")
        self.read32, self.write32, self.base = read32, write32, base
        self.config, self.clock, self.cancel = config, clock, cancel
        self._lock = RLock()
        self.started = False
        self.uncertain = False

    def _fail(self, code: str, *, lsr: int = 0):
        self.uncertain = True
        raise UartTransportError(code, uncertain=True, lsr=lsr)

    def _read(self, offset: int) -> int:
        try:
            return self.read32(self.base + offset) & 0xFF
        except BaseException as exc:
            self.uncertain = True
            raise UartTransportError("UART_MMIO_UNCERTAIN", uncertain=True) from exc

    def _write(self, offset: int, value: int):
        try:
            self.write32(self.base + offset, value)
        except BaseException as exc:
            self.uncertain = True
            raise UartTransportError("UART_MMIO_UNCERTAIN", uncertain=True) from exc

    def _status(self) -> int:
        status = self._read(LSR)
        if status & ERROR_MASK:
            self._fail("UART_LINE_ERROR", lsr=status)
        return status

    def _deadline(self, timeout_s: float) -> float:
        if (type(timeout_s) not in (int, float) or not math.isfinite(timeout_s)
                or timeout_s <= 0):
            raise ValueError("UART_TIMEOUT_INVALID")
        return self.clock() + timeout_s

    def _wait(self, mask: int, deadline: float) -> int:
        while True:
            if self.cancel():
                self._fail("UART_CANCELLED")
            if self.clock() >= deadline:
                self._fail("UART_TIMEOUT")
            status = self._status()
            if status & mask == mask:
                return status

    def _require_started(self):
        if not self.started or self.uncertain:
            raise UartTransportError("UART_SESSION_INVALID", uncertain=self.uncertain)
        if self._read(LCR) != self.config.line_control:
            self._fail("UART_CONFIGURATION_LOST")

    def configure(self):
        """Only once, with disconnected route and idle TX/empty RX.

        DLAB is cleared before IER access; partial update/readback failure
        seals the session, never guessing at register bank or retrying writes.
        """
        with self._lock:
            if self.started or self.uncertain:
                raise UartTransportError("UART_CONFIGURATION_SESSION_ACTIVE",
                                         uncertain=self.uncertain)
            if self.cancel():
                raise UartTransportError("UART_CANCELLED")
            if self._read(LCR) & (DLAB | 0x40):
                self._fail("UART_INITIAL_LCR_UNKNOWN")
            status = self._status()
            if status & (TEMT | THRE | DR) != (TEMT | THRE):
                raise UartTransportError("UART_NOT_QUIESCENT")
            cfg = self.config
            self._write(IER, 0)
            if self._read(IER) != 0:
                self._fail("UART_IRQ_DISABLE_UNPROVEN")
            self._write(MCR, 0)  # no loopback or modem outputs
            if self._read(MCR) != 0:
                self._fail("UART_MCR_READBACK")
            self._write(LCR, cfg.line_control | DLAB)
            if self._read(LCR) != cfg.line_control | DLAB:
                self._fail("UART_DLAB_READBACK")
            self._write(DATA, cfg.divisor & 0xFF)
            self._write(IER, cfg.divisor >> 8)
            if (self._read(DATA) | (self._read(IER) << 8)) != cfg.divisor:
                self._fail("UART_DIVISOR_READBACK")
            self._write(LCR, cfg.line_control)
            if self._read(LCR) != cfg.line_control or self._read(IER) != 0:
                self._fail("UART_FRAME_READBACK")
            self._write(FCR, cfg.fifo_control | 6)
            # IIR FIFO-mode bits verify enable; trigger readback is checked
            # separately against the actual native model during qualification.
            if self._read(FCR) & 0xC0 != 0xC0:
                self._fail("UART_FIFO_ENABLE_UNPROVEN")
            if self._status() & (TEMT | THRE | DR) != (TEMT | THRE):
                self._fail("UART_CONFIGURATION_IDLE_LOST")
            self.started = True

    def write(self, data: bytes, timeout_s: float) -> None:
        if type(data) is not bytes or any(b >= 1 << self.config.data_bits for b in data):
            raise ValueError("UART_DATA_INVALID")
        with self._lock:
            self._require_started()
            deadline = self._deadline(timeout_s)
            # THRE means the entire FIFO is empty, not merely not-full.
            for start in range(0, len(data), 16):
                self._wait(THRE, deadline)
                for b in data[start:start + 16]:
                    if self.cancel():
                        self._fail("UART_CANCELLED")
                    if self.clock() >= deadline:
                        self._fail("UART_TIMEOUT")
                    self._write(DATA, b)
            self._wait(TEMT, deadline)

    def read(self, size: int, timeout_s: float) -> bytes:
        if type(size) is not int or size < 0:
            raise ValueError("UART_SIZE_INVALID")
        with self._lock:
            self._require_started()
            deadline = self._deadline(timeout_s)
            result = bytearray()
            for _ in range(size):
                self._wait(DR, deadline)
                result.append(self._read(DATA) & ((1 << self.config.data_bits) - 1))
            return bytes(result)

    def read_status(self) -> int:
        with self._lock:
            self._require_started()
            return self._status()

    def wait_tx_idle(self, timeout_s: float):
        with self._lock:
            self._require_started()
            self._wait(TEMT, self._deadline(timeout_s))

    def safe_cleanup(self, timeout_s: float = 0.25) -> bool:
        with self._lock:
            if self.uncertain:
                return False
            if not self.started:
                return True
            try:
                self._require_started()
                status = self._wait(TEMT | THRE, self._deadline(timeout_s))
                if status & DR:
                    self._fail("UART_UNCONSUMED_RX")
                self._write(IER, 0)
                if self._read(IER) or self._status() & (TEMT | THRE | DR) != (TEMT | THRE):
                    self._fail("UART_RELEASE_UNPROVEN")
                self.started = False
                return True
            except UartTransportError:
                self.uncertain = True
                return False
