"""Bounded AXI Quad SPI v3.2 Standard SPI transport (AMD PG153).

8-bit, one active-low CS, 256-entry FIFO, fixed image SCK. No device
algorithm, hardware discovery, mapping, IRQ, DMA, or automatic retry.
The caller must supply an exclusively owned MMIO window.
"""
from __future__ import annotations

import time
from typing import Callable
from pathlib import Path
import stat

from .linux_mmio import MMIOAperture, SiteMMIO
from .axi_iic import site_apertures as iic_apertures

ISR, CR, SR, TX, RX, SS = 0x20, 0x60, 0x64, 0x68, 0x6C, 0x70
EN, MASTER, CPOL, CPHA, MANUAL, INHIBIT = 2, 4, 8, 16, 128, 256
RX_EMPTY, RX_FULL, TX_EMPTY, TX_FULL, MODF = 1, 2, 4, 8, 16
IRQ_ERRORS = 0x23  # MODF, slave MODF, DRR overrun (PG153)
FIFO_DEPTH = 256
SCK_HZ = 781250  # 50 MHz / (16 * 4), nominal, not a measured rate
MAX_SCK_HZ = 25_000_000
MIN_SCK_HZ = 100_000
CLOCK_ID, CLOCK_ABI, CLOCK_ACTIVE, CLOCK_REQUEST, CLOCK_STATUS = 0, 4, 8, 12, 16
CLOCK_PENDING, CLOCK_DENIED, CLOCK_IDLE = 1, 2, 4
MAX_TRANSFER = 65536

def spi_clock_divisor(requested_hz: int) -> int:
    """Batch/Profile ceiling: never exceed the requested maximum SCK."""
    if type(requested_hz) is not int or not MIN_SCK_HZ <= requested_hz <= MAX_SCK_HZ:
        raise ValueError("SPI_CLOCK_INVALID")
    return (MAX_SCK_HZ + requested_hz - 1) // requested_hz

ADMISSION_DIR = Path('/run/plasma-z2-swd05')
SPI_ROUTE = 0xBA98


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
        self.clock_configured = False
        self.clock_divisor = 32
        self.nominal_sck_hz = SCK_HZ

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

    def configure_clock(self, read_clock: Callable[[int], int],
                        write_clock: Callable[[int, int], None], *,
                        requested_hz: int) -> int:
        """Configure once before routing; callbacks must be admitted by caller.

        Offsets are relative to the separately owned divider aperture.
        No automatic mapping, controller reset, retry or physical admission.
        Failed or ambiguous readback seals this transport.
        """
        divisor = spi_clock_divisor(requested_hz)
        if self.started or self.uncertain or self.clock_configured:
            raise SpiTransportError("SPI_SESSION_INVALID", uncertain=self.uncertain)
        try:
            if read_clock(CLOCK_ID) != 0x53434431 or read_clock(CLOCK_ABI) != 0x10000:
                self._fail("SPI_CLOCK_ABI_MISMATCH")
            # Require disabled controller (not merely inhibited), empty FIFOs,
            # deselected CS. Actual completed AXI reads establish guard proof.
            if self._read(CR) & EN or not self._idle():
                self._fail("SPI_CLOCK_NOT_IDLE")
            if read_clock(CLOCK_STATUS) & (CLOCK_PENDING | CLOCK_IDLE) != CLOCK_IDLE:
                self._fail("SPI_CLOCK_NOT_IDLE")
            write_clock(CLOCK_REQUEST, divisor)
            deadline = self.clock() + self.timeout_s
            while True:
                self._deadline(deadline)
                status = read_clock(CLOCK_STATUS)
                if status & CLOCK_DENIED:
                    self._fail("SPI_CLOCK_DENIED")
                if not status & CLOCK_PENDING:
                    break
            if not status & CLOCK_IDLE or read_clock(CLOCK_ACTIVE) != divisor:
                self._fail("SPI_CLOCK_UNPROVEN")
        except SpiTransportError:
            raise
        except BaseException as exc:
            self.uncertain = True
            raise SpiTransportError("SPI_CLOCK_MMIO_UNCERTAIN", uncertain=True) from exc
        self.clock_configured = True
        self.clock_divisor = divisor
        self.nominal_sck_hz = MAX_SCK_HZ // divisor
        return self.nominal_sck_hz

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


def _verify_admission(site: int, resource: tuple[int, int, int], clock_base: int | None = None) -> None:
    """Consume the existing Root-issued, short-lived SPI Site admission."""
    try:
        path = ADMISSION_DIR / f"spi-site{site}-admission"
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or
                info.st_mode & 0o077 or not 0 < info.st_size <= 4096):
            raise ValueError("untrusted record")
        values = dict(line.split("=", 1) for line in path.read_text().splitlines())
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        expected = {"schema": "plasma.spi.ps-admission.v1", "site_id": str(site),
                    "boot_id": boot_id, "spi_base": f"0x{resource[0]:08X}",
                    "pin_router_base": f"0x{resource[1]:08X}",
                    "spi_route": f"0x{resource[2]:012X}",
                    "manager_operating": "1", "active_image_attested": "1",
                    "owner_scan_complete": "1"}
        expected_clock = None if clock_base is None else f"0x{clock_base:08X}"
        valid = (values.get("spi_clock_base") == expected_clock and
                 all(values.get(key) == value for key, value in expected.items()) and
                 int(values.get("record_expires_epoch", "0")) > time.time())
    except (OSError, ValueError) as exc:
        raise SpiTransportError("SPI_ADMISSION_INVALID") from exc
    if not valid:
        raise SpiTransportError("SPI_ADMISSION_INVALID")


def _verify_owned_leases(transport, router, site: int) -> None:
    spi = getattr(transport.read32, "__self__", None)
    route = getattr(getattr(router, "_read32", None), "__self__", None)
    if (not isinstance(spi, SiteMMIO) or not isinstance(route, SiteMMIO) or
            getattr(transport.write32, "__self__", None) is not spi or
            getattr(getattr(router, "_write32", None), "__self__", None) is not route or
            spi._parent is not route._parent or
            spi._parent.site_owner != site or
            spi._parent.site_owner_protocol != "spi" or
            spi.site_id != site or route.site_id != site or
            spi.base != transport.base or route.base != router.base or
            spi._parent._owners.get(spi.base) is not spi or
            spi._parent._owners.get(route.base) is not route):
        raise SpiTransportError("SPI_SITE_LEASE_INVALID")



def site_apertures(site: int, *, programmable: bool = False) -> tuple[MMIOAperture, ...]:
    if type(site) is not int or site not in (1, 2):
        raise ValueError("SPI_SITE_INVALID")
    base = 0x43200000 + (site - 1) * 0x10000
    apertures = (MMIOAperture(base, frozenset({ISR, CR, SR, RX, SS}),
                             frozenset({CR, TX, SS}), size=0x10000),
                 iic_apertures(site)[1])
    if programmable:
        apertures += (MMIOAperture(0x43600000 + (site - 1) * 0x10000,
                                  frozenset({CLOCK_ID, CLOCK_ABI, CLOCK_ACTIVE, CLOCK_STATUS}),
                                  frozenset({CLOCK_REQUEST})),)
    return apertures


class SpiProgrammingSession:
    """One Root-admitted Site and existing native Router lease.

    The trusted caller must retain the admission record on uncertainty.
    """
    def __init__(self, transport: AxiSpiTransport, router, *, site: int,
                 resource: tuple[int, int, int],
                 clock_port: SiteMMIO | None = None, requested_hz: int | None = None):
        if (clock_port is None) != (requested_hz is None):
            raise ValueError("SPI_CLOCK_CONFIG_REQUIRED")
        if requested_hz is not None:
            spi_clock_divisor(requested_hz)
        apertures = site_apertures(site, programmable=clock_port is not None)
        expected = (apertures[0].base, apertures[1].base, SPI_ROUTE)
        if (resource != expected or transport.base != expected[0] or
                router.site_id != site or router.base != expected[1]):
            raise ValueError("SPI_SITE_RESOURCE_MISMATCH")
        self.transport, self.router, self.site = transport, router, site
        self.resource, self.active, self.engaged_status = resource, False, 0
        self.clock_port, self.requested_hz = clock_port, requested_hz
        self.clock_base = apertures[2].base if clock_port is not None else None

    def __enter__(self):
        _verify_owned_leases(self.transport, self.router, self.site)
        if self.clock_port is not None:
            port = self.clock_port
            spi = getattr(self.transport.read32, "__self__", None)
            if (not isinstance(port, SiteMMIO) or not isinstance(spi, SiteMMIO) or
                    port._parent is not spi._parent or port.site_id != self.site or
                    port.base != self.clock_base or
                    spi._parent._owners.get(port.base) is not port or
                    not port._active):
                raise SpiTransportError("SPI_SITE_LEASE_INVALID")
        _verify_admission(self.site, self.resource, self.clock_base)
        r = self.router
        r.admit()
        if not r.capability & 4:
            raise SpiTransportError("SPI_CAPABILITY_ABSENT")
        status = r.status()
        direction, _, _ = r.gpio_state()
        if (not status & 8 or status & 1 or r.native_lock() or direction or
                r.active() or r.shadow() or r.pad_oe()):
            raise SpiTransportError("SPI_ROUTER_NOT_IDLE")
        try:
            # Configure only before route/lease acquisition, after Root admission.
            if self.clock_port is not None:
                port = self.clock_port
                self.transport.configure_clock(
                    lambda off: port.read32(port.base + off),
                    lambda off, value: port.write32(port.base + off, value),
                    requested_hz=self.requested_hz)
            # Prepare inactive CS and idle clock before any route is driven.
            self.transport.initialize()
            r.stage_route(SPI_ROUTE)
            self.engaged_status = r.commit()
            if r.active() != SPI_ROUTE or r.pad_oe():
                self.transport._fail("SPI_ROUTE_UNPROVEN")
            r.lease_acquire()
            if r.native_lock() != 1:
                self.transport._fail("SPI_LEASE_UNPROVEN")
            self.active = True
            self._check_route()
            return self
        except BaseException:
            self.transport.uncertain = True
            self.active = False
            raise

    def _check_route(self) -> None:
        r = self.router
        if r.counters["poisoned"]:
            self.transport._fail("SPI_ROUTE_UNPROVEN")
        status = r.status()
        if (not status & 8 or status & 1 or
                r.active() != SPI_ROUTE or r.native_lock() != 1 or
                ((status >> 16) & 0xFF) != ((self.engaged_status >> 16) & 0xFF)):
            self.transport._fail("SPI_ROUTE_UNPROVEN")

    def transfer(self, tx: bytes) -> bytes:
        if not self.active or self.transport.uncertain:
            raise SpiTransportError("SPI_SESSION_INVALID", uncertain=self.transport.uncertain)
        try:
            self._check_route()
            data = self.transport.transfer(tx)
            self._check_route()
            return data
        except BaseException:
            self.transport.uncertain = True
            raise

    def __exit__(self, _type, _value, _traceback):
        self.active = False
        if self.transport.uncertain or self.router.counters["poisoned"]:
            raise SpiTransportError("SPI_RELEASE_UNPROVEN", uncertain=True)
        try:
            self._check_route()
            if not self.transport.safe_cleanup():
                self.transport._fail("SPI_RELEASE_UNPROVEN")
            report = self.router.safe_cleanup()
            if (report["native_lock"] or report["active"] or report["pad_oe"] or
                    report["gpio_dir"] or ((report["status"] >> 16) & 0xFF) !=
                    ((self.engaged_status >> 16) & 0xFF)):
                self.transport._fail("SPI_RELEASE_UNPROVEN")
        except BaseException:
            self.transport.uncertain = True
            raise
