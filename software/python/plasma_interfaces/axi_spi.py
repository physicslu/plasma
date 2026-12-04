"""Bounded AXI Quad SPI v3.2 Standard SPI transport (AMD PG153).

8-bit, one active-low CS, 256-entry FIFO, fixed image SCK. No device
algorithm, hardware discovery, mapping, IRQ, DMA, or automatic retry.
The caller must supply an exclusively owned MMIO window.
"""
from __future__ import annotations

import time
from typing import Callable

ISR, CR, SR, TX, RX, SS = 0x20, 0x60, 0x64, 0x68, 0x6C, 0x70
EN, MASTER, CPOL, CPHA, MANUAL, INHIBIT = 2, 4, 8, 16, 128, 256
RX_EMPTY, RX_FULL, TX_EMPTY, TX_FULL, MODF = 1, 2, 4, 8, 16
IRQ_ERRORS = 0x23  # MODF, slave MODF, DRR overrun (PG153)
FIFO_DEPTH = 256
SCK_HZ = 781250  # 50 MHz / (16 * 4), nominal, not a measured rate
MAX_TRANSFER = 65536


class SpiTransportError(RuntimeError):
    def __init__(self, code: str, *, uncertain: bool = False):
        self.code, self.uncertain = code, uncertain
        super().__init__(code)


class AxiSpiTransport:
    """Manual CS remains asserted across FIFO batches.

    Only release inhibit after filling a batch; receive exactly one byte
    per transmitted byte before inhibiting. TX_EMPTY alone is not completion:
    PG153 explicitly permits the final byte still in the shift pipeline.
    """
    def __init__(self, read32: Callable[[int], int],
                 write32: Callable[[int, int], None], *, base: int,
                 mode: int = 0, timeout_s: float = 2.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
        if (type(base) is not int or base < 0 or base & 0xFFFF or
                type(mode) is not int or not 0 <= mode <= 3 or
                type(timeout_s) not in (int, float) or not 0 < timeout_s <= 10):
            raise ValueError("SPI_TRANSPORT_CONFIG_INVALID")
        self.read32, self.write32 = read32, write32
        self.base, self.timeout_s, self.clock = base, timeout_s, clock
        self.config = MASTER | MANUAL | INHIBIT | (
            CPOL if mode & 2 else 0) | (CPHA if mode & 1 else 0)
        self.started = False
        self.uncertain = False

    def _fail(self, code: str) -> None:
        self.uncertain = True
        raise SpiTransportError(code, uncertain=True)

    def _read(self, offset: int) -> int:
        if self.uncertain:
            raise SpiTransportError("SPI_SESSION_UNCERTAIN", uncertain=True)
        try:
            return self.read32(self.base + offset)
        except BaseException as exc:
            self.uncertain = True
            raise SpiTransportError("SPI_MMIO_UNCERTAIN", uncertain=True) from exc

    def _write(self, offset: int, value: int) -> None:
        if self.uncertain:
            raise SpiTransportError("SPI_SESSION_UNCERTAIN", uncertain=True)
        try:
            self.write32(self.base + offset, value)
        except BaseException as exc:
            self.uncertain = True
            raise SpiTransportError("SPI_MMIO_UNCERTAIN", uncertain=True) from exc

    def _status(self) -> int:
        status = self._read(SR)
        if status & MODF or self._read(ISR) & IRQ_ERRORS:
            self._fail("SPI_CONTROLLER_FAULT")
        return status

    def _deadline(self, deadline: float) -> None:
        if self.clock() >= deadline:
            self._fail("SPI_TIMEOUT")

    def _wait(self, predicate: Callable[[int], bool], deadline: float) -> int:
        while True:
            self._deadline(deadline)
            status = self._status()
            if predicate(status):
                return status

    def _idle(self) -> bool:
        return (self._status() & (RX_EMPTY | TX_EMPTY | TX_FULL | RX_FULL)
                == RX_EMPTY | TX_EMPTY and self._read(SS) & 1 == 1)

    def initialize(self) -> None:
        """Configure only an observed idle/inhibited or disabled controller.

        Call before routing/lease activation, so no setup edge reaches DUT.
        Refuse stale FIFO/CS or enabled non-inhibited state, never reset it.
        """
        if self.started or self.uncertain:
            raise SpiTransportError("SPI_SESSION_INVALID")
        cr = self._read(CR)
        if (cr & EN and not cr & INHIBIT) or not self._idle():
            self._fail("SPI_CONTROLLER_NOT_IDLE")
        self._write(SS, 1)
        self._write(CR, self.config | EN)
        if self._read(CR) & 0x39F != self.config | EN or not self._idle():
            self._fail("SPI_INIT_UNPROVEN")
        self.started = True

    def transfer(self, tx: bytes) -> bytes:
        """One full-duplex transaction with continuous manual CS.

        Inter-batch clock gaps are possible; device timing qualification is
        separate. No TX writes while the core is shifting, no empty RX read.
        """
        if (not self.started or self.uncertain or type(tx) is not bytes or
                not 0 < len(tx) <= MAX_TRANSFER):
            raise SpiTransportError("SPI_TRANSFER_INVALID", uncertain=self.uncertain)
        deadline = self.clock() + self.timeout_s
        if not self._idle():
            self._fail("SPI_CONTROLLER_NOT_IDLE")
        received = bytearray()
        try:
            self._deadline(deadline)
            self._write(SS, 0)
            if self._read(SS) & 1:
                self._fail("SPI_CS_UNPROVEN")
            for start in range(0, len(tx), FIFO_DEPTH):
                batch = tx[start:start + FIFO_DEPTH]
                for byte in batch:
                    self._wait(lambda s: not s & TX_FULL, deadline)
                    self._write(TX, byte)
                self._deadline(deadline)
                self._write(CR, (self.config | EN) & ~INHIBIT)
                for _ in batch:
                    self._wait(lambda s: not s & RX_EMPTY, deadline)
                    received.append(self._read(RX) & 0xFF)
                self._wait(lambda s: bool(s & TX_EMPTY), deadline)
                if not self._status() & RX_EMPTY:
                    self._fail("SPI_RX_COUNT_MISMATCH")
                self._write(CR, self.config | EN)
            self._write(SS, 1)
            if not self._idle():
                self._fail("SPI_RELEASE_UNPROVEN")
            return bytes(received)
        except BaseException:
            self.uncertain = True
            raise

    def safe_cleanup(self) -> bool:
        """Disable only after proven completion, never abort uncertain shift."""
        if self.uncertain:
            return False
        try:
            if not self._idle() or not self._read(CR) & INHIBIT:
                self._fail("SPI_RELEASE_UNPROVEN")
            self._write(CR, self.config)  # SPE=0; outputs three-state
            if self._read(CR) & EN or not self._idle():
                self._fail("SPI_RELEASE_UNPROVEN")
        except SpiTransportError:
            return False
        self.started = False
        return True
