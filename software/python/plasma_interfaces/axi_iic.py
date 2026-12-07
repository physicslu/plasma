"""Bounded, polling AXI IIC dynamic-mode transport for an admitted PPU Site.

The caller supplies an already owned, exact Site MMIO aperture. This module
does not open /dev/mem, select a target IC, load an image, or implement EEPROM
page writes or ACK polling. Register semantics follow AMD PG090 (AXI IIC 2.1).
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import stat
import time
from typing import Callable

from .linux_mmio import MMIOAperture, SiteMMIO


ISR, CR, SR, TX, RX, RX_PIRQ = 0x20, 0x100, 0x104, 0x108, 0x10C, 0x120
ISR_ARB_LOST, ISR_TX_ERROR, ISR_TX_EMPTY = 1, 2, 4
CR_EN, CR_TX_RESET = 1, 2
SR_RX_EMPTY, SR_TX_FULL, SR_BUS_BUSY = 0x40, 0x10, 0x04
SR_TX_EMPTY = 0x80
TIMING_REGISTERS = tuple(range(0x128, 0x148, 4))
DEFAULT_IIC_CLOCK_HZ = 100_000
# Fixed 100 MHz AXI, default zero inertial-delay configuration (PG090).
# Timing order: TSUSTA, TSUSTO, THDSTA, TSUDAT, TBUF, THIGH, TLOW, THDDAT.
# SCL high/low estimates are (register + 7) cycles; budget four extra
# cycles per period for the PG090 approximate SCL frequency. Deliberately
# asymmetric fast-mode profiles leave room for tLOW, not a 50% duty claim.
# Exact pad timing requires native model measurement and eventual HIL.
_TIMING_PROFILES = {
    100_000: (570, 500, 430, 55, 570, 497, 493, 1),
    400_000: (90, 90, 90, 40, 160, 97, 143, 1),
    1_000_000: (38, 38, 38, 17, 62, 37, 53, 1),
}


def timing_profile(requested_hz: int) -> tuple[int, ...]:
    """Return only an explicitly supported, bounded mode at 100 MHz AXI."""
    if type(requested_hz) is not int or requested_hz not in _TIMING_PROFILES:
        raise ValueError("IIC_CLOCK_RATE_UNSUPPORTED")
    return _TIMING_PROFILES[requested_hz]
START, STOP = 0x100, 0x200
MAX_WRITE, MAX_READ = 14, 16  # 16-entry FIFO; first candidate is AT24C02.
ADMISSION_DIR = Path("/run/plasma-z2-swd05")


def _verify_admission(site: int, resource: tuple[int, int, int]) -> None:
    """Consume the existing Root-issued, short-lived IIC Site admission."""
    try:
        path = ADMISSION_DIR / f"iic-site{site}-admission"
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or
                info.st_mode & 0o077 or not 0 < info.st_size <= 4096):
            raise ValueError("untrusted record")
        values = dict(line.split("=", 1) for line in path.read_text().splitlines())
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        expected = {"schema": "plasma.iic.ps-admission.v1", "site_id": str(site),
                    "boot_id": boot_id, "iic_base": f"0x{resource[0]:08X}",
                    "pin_router_base": f"0x{resource[1]:08X}",
                    "iic_route": f"0x{resource[2]:012X}",
                    "manager_operating": "1", "active_image_attested": "1",
                    "owner_scan_complete": "1"}
        valid = (all(values.get(key) == value for key, value in expected.items()) and
                 int(values.get("record_expires_epoch", "0")) > time.time())
    except (OSError, ValueError) as exc:
        raise IicTransportError("IIC_ADMISSION_INVALID") from exc
    if not valid:
        raise IicTransportError("IIC_ADMISSION_INVALID")


def _verify_owned_leases(transport, router, site: int) -> None:
    iic = getattr(transport.read32, "__self__", None)
    route = getattr(router._read32, "__self__", None)
    if (not isinstance(iic, SiteMMIO) or not isinstance(route, SiteMMIO) or
            getattr(transport.write32, "__self__", None) is not iic or
            getattr(router._write32, "__self__", None) is not route or
            iic._parent is not route._parent or
            iic._parent.site_owner != site or
            iic._parent.site_owner_protocol != "iic" or
            iic.site_id != site or route.site_id != site or
            iic.base != transport.base or route.base != router.base or
            iic._parent._owners.get(iic.base) is not iic or
            iic._parent._owners.get(route.base) is not route):
        raise IicTransportError("IIC_SITE_LEASE_INVALID")


def site_apertures(site: int) -> tuple[MMIOAperture, MMIOAperture]:
    """Exact same-Site transport/Router windows for LinuxMMIO Site mode."""
    if type(site) is not int or site not in (1, 2):
        raise ValueError("IIC_SITE_INVALID")
    iic = 0x43300000 + (site - 1) * 0x10000
    router = 0x43400000 + (site - 1) * 0x10000
    return (
        MMIOAperture(iic, frozenset({ISR, CR, SR, RX, *TIMING_REGISTERS}),
                     frozenset({ISR, CR, TX, RX_PIRQ, *TIMING_REGISTERS}), size=0x10000),
        MMIOAperture(router,
                     frozenset({0x00, 0x04, 0x08, 0x10, 0x14, 0x1C, 0x2C,
                                0x4C, 0x50, 0x54, 0x100, 0x104, 0x140, 0x144}),
                     frozenset({0x10, 0x14, 0x1C, 0x48, 0x50, 0x100, 0x104}),
                     size=0x10000),
    )


class IicTransportError(RuntimeError):
    def __init__(self, code: str, *, uncertain: bool = False):
        self.code, self.uncertain = code, uncertain
        super().__init__(code)


@dataclass(frozen=True)
class IicMessage:
    address: int
    write: bytes = b""
    read_length: int = 0

    def __post_init__(self) -> None:
        if (type(self.address) is not int or not 0x08 <= self.address <= 0x77
                or type(self.write) is not bytes or type(self.read_length) is not int
                or bool(self.write) == bool(self.read_length)
                or len(self.write) > MAX_WRITE
                or not 0 <= self.read_length <= MAX_READ):
            raise ValueError("IIC_MESSAGE_INVALID")


class AxiIicTransport:
    """One transaction at a time; no automatic retry after any bus action."""

    def __init__(self, read32: Callable[[int], int],
                 write32: Callable[[int, int], None], *, base: int,
                 timeout_s: float = 0.25,
                 requested_hz: int = DEFAULT_IIC_CLOCK_HZ,
                 clock: Callable[[], float] = time.monotonic) -> None:
        if (type(base) is not int or base & 0xFFF or
                type(timeout_s) not in (float, int) or not 0 < timeout_s <= 10):
            raise ValueError("IIC_TRANSPORT_CONFIG_INVALID")
        self.read32, self.write32 = read32, write32
        self.base, self.timeout_s, self.clock = base, timeout_s, clock
        self.requested_hz = requested_hz
        self._timing = timing_profile(requested_hz)
        self.started = False
        self.controller_enabled = False
        self.uncertain = False

    def _read(self, offset: int) -> int:
        try:
            return self.read32(self.base + offset)
        except BaseException as exc:
            self.uncertain = True
            raise IicTransportError("IIC_MMIO_UNCERTAIN", uncertain=True) from exc

    def _write(self, offset: int, value: int) -> None:
        try:
            self.write32(self.base + offset, value)
        except BaseException as exc:
            self.uncertain = True
            raise IicTransportError("IIC_MMIO_UNCERTAIN", uncertain=True) from exc

    def _errors(self, *, receiving: bool = False) -> None:
        flags = self._read(ISR)
        if flags & ISR_ARB_LOST:
            self.uncertain = True
            raise IicTransportError("IIC_ARBITRATION_LOST", uncertain=True)
        # PG090: INT(1) means expected final NACK while receiving, but an
        # address/data NACK while transmitting. It is never a success there.
        if flags & ISR_TX_ERROR and not receiving:
            self._write(ISR, ISR_TX_ERROR)
            raise IicTransportError("IIC_NACK")

    def _wait(self, predicate: Callable[[int], bool], deadline: float,
              *, receiving: bool = False) -> int:
        while True:
            self._errors(receiving=receiving)
            status = self._read(SR)
            if predicate(status):
                return status
            if (receiving and status & SR_RX_EMPTY and not status & SR_BUS_BUSY
                    and self._read(ISR) & ISR_TX_ERROR):
                self._write(ISR, ISR_TX_ERROR)
                raise IicTransportError("IIC_NACK")
            if self.clock() >= deadline:
                self.uncertain = True
                raise IicTransportError("IIC_TIMEOUT", uncertain=True)

    def _put(self, word: int, deadline: float, *, receiving: bool = False) -> None:
        self._wait(lambda s: not s & SR_TX_FULL, deadline, receiving=receiving)
        self._write(TX, word)

    def configure_clock(self) -> None:
        """Apply the selected mode only to a disabled, empty, idle core.

        Called during the already-owned Site session, before enabling the
        controller. Reapply even the default on every session so a previous
        faster Job cannot leak its settings. A partial update or mismatched
        readback poisons the session; do not attempt a blind restore.
        """
        if self.started or self.controller_enabled or self.uncertain:
            raise IicTransportError("IIC_CLOCK_SESSION_ACTIVE")
        status = self._read(SR)
        if status & SR_BUS_BUSY:
            raise IicTransportError("IIC_BUS_BUSY")
        if (status & (SR_TX_EMPTY | SR_RX_EMPTY) != (SR_TX_EMPTY | SR_RX_EMPTY)
                or self._read(CR) & CR_EN):
            raise IicTransportError("IIC_CLOCK_NOT_QUIESCENT")
        for offset, value in zip(TIMING_REGISTERS, self._timing):
            self._write(offset, value)
        for offset, value in zip(TIMING_REGISTERS, self._timing):
            if self._read(offset) != value:
                self.uncertain = True
                raise IicTransportError("IIC_CLOCK_READBACK_MISMATCH", uncertain=True)
        status = self._read(SR)
        if (status & (SR_BUS_BUSY | SR_TX_EMPTY | SR_RX_EMPTY) !=
                (SR_TX_EMPTY | SR_RX_EMPTY) or self._read(CR) & CR_EN):
            self.uncertain = True
            raise IicTransportError("IIC_CLOCK_IDLE_LOST", uncertain=True)

    def initialize(self) -> None:
        """Configure and enable an idle controller; never reset a busy bus."""
        if self.started or self.uncertain:
            raise IicTransportError("IIC_SESSION_INVALID")
        self.configure_clock()
        self._write(CR, CR_TX_RESET)
        self._write(RX_PIRQ, 0x0F)
        self._write(CR, CR_EN)
        self.controller_enabled = True
        status = self._read(SR)
        if not status & 0x80 or not status & SR_RX_EMPTY or status & SR_BUS_BUSY:
            self.uncertain = True
            raise IicTransportError("IIC_FIFO_NOT_IDLE", uncertain=True)
        flags = self._read(ISR)
        # ISR is toggle-on-write; clear only currently asserted bits.
        if flags:
            self._write(ISR, flags & 0xFF)
        self.started = True

    def transfer(self, messages: tuple[IicMessage, ...]) -> tuple[bytes, ...]:
        """One write, one read, or write then repeated-START read.

        The two-message form is the AT24C02 random-read bus pattern. A write
        ends with STOP on its last byte; a read ends with STOP on its count.
        """
        if (not self.started or self.uncertain or type(messages) is not tuple
                or not 1 <= len(messages) <= 2
                or any(not isinstance(m, IicMessage) for m in messages)
                or (len(messages) == 2 and
                    (not messages[0].write or not messages[1].read_length or
                     messages[0].address != messages[1].address))):
            raise IicTransportError("IIC_TRANSFER_INVALID")
        deadline = self.clock() + self.timeout_s
        self._wait(lambda s: not s & SR_BUS_BUSY and bool(s & SR_RX_EMPTY), deadline)
        pending = self._read(ISR) & ISR_TX_EMPTY
        if pending:
            self._write(ISR, pending)
        results: list[bytes] = []
        for index, msg in enumerate(messages):
            receiving = bool(msg.read_length)
            self._put(START | (msg.address << 1) | int(receiving), deadline)
            if receiving:
                self._put(STOP | msg.read_length, deadline, receiving=True)
                data = bytearray()
                for _ in range(msg.read_length):
                    self._wait(lambda s: not s & SR_RX_EMPTY, deadline,
                               receiving=True)
                    data.append(self._read(RX) & 0xFF)
                results.append(bytes(data))
            else:
                for pos, byte in enumerate(msg.write):
                    last = index == len(messages) - 1 and pos == len(msg.write) - 1
                    self._put(byte | (STOP if last else 0), deadline)
                results.append(b"")
            # The next START command follows the write bytes in the
            # FIFO, exactly as PG090's EEPROM repeated-START example.
        if messages[-1].write:
            # SR.TX_EMPTY can assert while the final byte is still on SDA.
            # PG090 INT(2) means the output pipeline has actually emptied.
            while True:
                self._errors()
                if self._read(ISR) & ISR_TX_EMPTY:
                    break
                if self.clock() >= deadline:
                    self.uncertain = True
                    raise IicTransportError("IIC_TIMEOUT", uncertain=True)
            self._write(ISR, ISR_TX_EMPTY)
        self._wait(lambda s: not s & SR_BUS_BUSY, deadline,
                   receiving=bool(messages[-1].read_length))
        if messages[-1].read_length and self._read(ISR) & ISR_TX_ERROR:
            # PG090 calls the last receiver NACK "transmit complete".
            self._write(ISR, ISR_TX_ERROR)
        return tuple(results)

    def safe_cleanup(self) -> bool:
        """Stop/disable only if the bus is observed idle; return proof of idle."""
        if self.uncertain:
            return False
        try:
            self._wait(lambda s: not s & SR_BUS_BUSY,
                       self.clock() + self.timeout_s, receiving=True)
        except IicTransportError:
            self.uncertain = True
            return False
        self._write(CR, 0)
        self.started = False
        self.controller_enabled = False
        return not bool(self._read(SR) & SR_BUS_BUSY)


class IicProgrammingSession:
    """One Root-admitted Site route and native lease around AXI IIC traffic.

    ``resource`` is exactly ``fpga_image_guard.site_iic(release, site)`` from
    protected Root after its same-boot live admission. ``transport`` and
    ``router`` must use already owned MMIO apertures under the PPU reload
    fence and the same Site lock. This class grants no Linux privileges.
    """

    def __init__(self, transport: AxiIicTransport, router, *, site: int,
                 resource: tuple[int, int, int]) -> None:
        expected_iic = 0x43300000 + (site - 1) * 0x10000
        expected_router = 0x43400000 + (site - 1) * 0x10000
        if (site not in (1, 2) or resource !=
                (expected_iic, expected_router, 0xDC0000) or
                transport.base != expected_iic or
                router.site_id != site or router.base != expected_router):
            raise ValueError("IIC_SITE_RESOURCE_MISMATCH")
        self.transport, self.router = transport, router
        self.site = site
        self.resource = resource
        self.route = resource[2]
        self.active = False
        self.engaged_status = 0

    def __enter__(self) -> IicProgrammingSession:
        _verify_owned_leases(self.transport, self.router, self.site)
        _verify_admission(self.site, self.resource)
        r = self.router
        touched = False
        try:
            r.admit()
            if not r.capability & 8:
                raise IicTransportError("IIC_CAPABILITY_ABSENT")
            status = r.status()
            gpio_dir, _, _ = r.gpio_state()
            if (not status & 8 or status & 1 or r.native_lock() or
                    gpio_dir or r.active() or r.shadow() or r.pad_oe()):
                raise IicTransportError("IIC_ROUTER_NOT_IDLE")
            touched = True
            r.stage_route(self.route)
            self.engaged_status = r.commit()
            if r.active() != self.route or r.pad_oe():
                raise IicTransportError("IIC_ROUTE_UNPROVEN", uncertain=True)
            r.lease_acquire()
            if r.native_lock() != 1:
                raise IicTransportError("IIC_LEASE_UNPROVEN", uncertain=True)
            self.transport.initialize()
            self.active = True
            return self
        except BaseException:
            # An uncertain AXI or Pin Router write is not safe to probe or
            # retry. The caller must retain the Site seal and reconcile.
            if touched and not self.transport.uncertain and not r.counters["poisoned"]:
                try:
                    if self.transport.controller_enabled and not self.transport.safe_cleanup():
                        raise IicTransportError("IIC_RELEASE_UNPROVEN", uncertain=True)
                    r.safe_cleanup()
                except BaseException:
                    self.transport.uncertain = True
            raise

    def transfer(self, messages: tuple[IicMessage, ...]) -> tuple[bytes, ...]:
        if not self.active:
            raise IicTransportError("IIC_SESSION_INVALID")
        return self.transport.transfer(messages)

    def __exit__(self, _type, _value, _traceback) -> None:
        self.active = False
        if self.transport.uncertain or self.router.counters["poisoned"]:
            raise IicTransportError("IIC_RELEASE_UNPROVEN", uncertain=True)
        if not self.transport.safe_cleanup():
            raise IicTransportError("IIC_RELEASE_UNPROVEN", uncertain=True)
        report = self.router.safe_cleanup()
        if (report["native_lock"] or report["active"] or report["pad_oe"] or
                report["gpio_dir"] or
                ((report["status"] >> 16) & 0xFF) !=
                ((self.engaged_status >> 16) & 0xFF)):
            raise IicTransportError("IIC_RELEASE_UNPROVEN", uncertain=True)
