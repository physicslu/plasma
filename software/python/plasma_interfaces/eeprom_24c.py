"""24Cxx EEPROM algorithms using the already admitted IIC transfer surface.

Geometry is supplied by the selected IC profile, never inferred from a probe.
No MMIO, ownership, retries, erase emulation or OPF receipt authority here.
The host supplies the session transfer and owns cleanup and Job deadline policy.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import time
from typing import Callable

from .axi_iic import IicMessage, MAX_READ, MAX_WRITE


@dataclass(frozen=True)
class EepromGeometry:
    capacity_bytes: int
    page_size: int
    address_bytes: int
    bank_bits: int
    slave_address: int
    write_cycle_max_ms: int

    def __post_init__(self) -> None:
        values = (self.capacity_bytes, self.page_size, self.address_bytes,
                  self.bank_bits, self.slave_address, self.write_cycle_max_ms)
        if (any(type(v) is not int for v in values)
                or self.address_bytes not in (1, 2)
                or not 0 <= self.bank_bits <= 3
                or (self.address_bytes == 2 and self.bank_bits)
                or not 0x50 <= self.slave_address <= 0x57
                or self.slave_address & ((1 << self.bank_bits) - 1)
                or not 0 < self.capacity_bytes <= self.bank_size * (1 << self.bank_bits)
                or self.capacity_bytes <= self.bank_size * ((1 << self.bank_bits) - 1)
                or not 0 < self.page_size <= self.bank_size
                or self.page_size & (self.page_size - 1)
                or self.capacity_bytes % self.page_size
                or not 0 < self.write_cycle_max_ms <= 100):
            raise ValueError("EEPROM_GEOMETRY_INVALID")

    @property
    def bank_size(self) -> int:
        return 1 << (8 * self.address_bytes)

    def address(self, offset: int) -> tuple[int, bytes]:
        if type(offset) is not int or not 0 <= offset < self.capacity_bytes:
            raise ValueError("EEPROM_RANGE_INVALID")
        bank, word = divmod(offset, self.bank_size)
        return self.slave_address | bank, word.to_bytes(self.address_bytes, "big")


class Eeprom24cProvider:
    """Provider algorithm only; pass an existing IicProgrammingSession.transfer.

    Datasheet rules: write within a page, then allow the full maximum internal
    write cycle; random read sends a word address followed by repeated START.
    Partial-page writes are necessary with the current bounded IIC FIFO API.
    The host must classify interrupted writes and release evidence independently.
    """

    def __init__(self, geometry: EepromGeometry,
                 transfer: Callable[[tuple[IicMessage, ...]], tuple[bytes, ...]],
                 *, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.geometry, self.transfer = geometry, transfer
        self.clock, self.sleep = clock, sleep

    def _range(self, offset: int, length: int) -> None:
        if (type(offset) is not int or type(length) is not int
                or offset < 0 or length <= 0
                or offset + length > self.geometry.capacity_bytes):
            raise ValueError("EEPROM_RANGE_INVALID")

    def _deadline(self, deadline: float, reserve: float = 0) -> None:
        if (type(deadline) not in (int, float) or not math.isfinite(deadline)
                or self.clock() + reserve >= deadline):
            raise TimeoutError("EEPROM_DEADLINE")

    def program(self, offset: int, image: bytes, *, deadline: float) -> None:
        if type(image) is not bytes:
            raise ValueError("EEPROM_IMAGE_INVALID")
        self._range(offset, len(image))
        g = self.geometry
        delay = g.write_cycle_max_ms / 1000
        pos = 0
        while pos < len(image):
            address = offset + pos
            slave, word = g.address(address)
            n = min(len(image) - pos, g.page_size - address % g.page_size,
                    g.bank_size - address % g.bank_size, MAX_WRITE - g.address_bytes)
            self._deadline(deadline, delay)
            # A transfer error propagates unchanged: never blindly resend.
            result = self.transfer((IicMessage(slave, write=word + image[pos:pos + n]),))
            # Even if the Job budget expired during the bus transaction,
            # allow the completed write cycle to settle before reporting timeout.
            self.sleep(delay)
            if result != (b"",):
                raise RuntimeError("EEPROM_WRITE_RESPONSE_INVALID")
            self._deadline(deadline)
            pos += n

    def read(self, offset: int, length: int, *, deadline: float) -> bytes:
        self._range(offset, length)
        g = self.geometry
        data = bytearray()
        while len(data) < length:
            address = offset + len(data)
            slave, word = g.address(address)
            n = min(length - len(data), g.bank_size - address % g.bank_size, MAX_READ)
            self._deadline(deadline)
            result = self.transfer((IicMessage(slave, write=word),
                                    IicMessage(slave, read_length=n)))
            if (type(result) is not tuple or len(result) != 2 or result[0] != b""
                    or type(result[1]) is not bytes or len(result[1]) != n):
                raise RuntimeError("EEPROM_READ_RESPONSE_INVALID")
            self._deadline(deadline)
            data.extend(result[1])
        return bytes(data)

    def verify(self, offset: int, image: bytes, *, deadline: float) -> bytes:
        if type(image) is not bytes:
            raise ValueError("EEPROM_IMAGE_INVALID")
        actual = self.read(offset, len(image), deadline=deadline)
        if actual != image:
            raise ValueError("EEPROM_VERIFY_MISMATCH")
        return actual
