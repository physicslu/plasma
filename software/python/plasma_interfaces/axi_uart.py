"""Host-testable AMD AXI UART 16550 transport (PG143 v2.0).

48 MHz XIN, 100 MHz AXI. The caller must provide exclusive, admitted MMIO
and keep the Router disconnected during configuration. This module neither
opens /dev/mem nor grants admission, nor implements a DUT bootloader.
"""
from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from fractions import Fraction
import math
import os
from pathlib import Path
import stat
from threading import RLock
import time
from typing import Callable

from .linux_mmio import LinuxMMIO, MMIOAperture, SiteMMIO
from .pin_router import PinRouter

DATA, IER, FCR, LCR, MCR, LSR = range(0x1000, 0x1018, 4)
DLAB = 0x80
DR, OE, PE, FE, BI, THRE, TEMT, RX_ERROR = (1 << i for i in range(8))
ERROR_MASK = OE | PE | FE | BI | RX_ERROR
REFERENCE_HZ = 48_000_000
UART_ROUTE = 0x5400  # PIO2 TX (4), PIO3 RX (5); same as native pad peer.
ADMISSION_DIR = Path("/run/plasma-z2-swd05")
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

    @classmethod
    def from_bound_settings(cls, settings: Mapping) -> UartConfig:
        """Consume one immutable, already-bound Profile, never a Site override."""
        fields = {"uart_baud", "uart_data_bits", "uart_parity",
                  "uart_stop_bits_x2", "uart_rx_trigger"}
        if not isinstance(settings, Mapping) or set(settings) != fields:
            raise ValueError("UART_PROFILE_SETTINGS_INVALID")
        return cls(settings["uart_baud"], settings["uart_data_bits"],
                   settings["uart_parity"], settings["uart_stop_bits_x2"],
                   settings["uart_rx_trigger"])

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
            if self._read(FCR) & 0xC0 != 0xC0:
                self._fail("UART_FIFO_ENABLE_UNPROVEN")
            # PG143: FCR can be read in the DLAB bank. Ignore transient
            # self-clearing reset bits, verify only persistent mode/trigger.
            self._write(LCR, cfg.line_control | DLAB)
            if self._read(LCR) != cfg.line_control | DLAB:
                self._fail("UART_DLAB_READBACK")
            if self._read(FCR) & 0xC9 != cfg.fifo_control:
                self._fail("UART_FIFO_READBACK")
            self._write(LCR, cfg.line_control)
            if self._read(LCR) != cfg.line_control or self._read(IER) != 0:
                self._fail("UART_FRAME_READBACK")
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


def site_apertures(site: int) -> tuple[MMIOAperture, MMIOAperture]:
    """Only Root's current programming Sites; exact word allowlists."""
    if type(site) is not int or site not in (1, 2):
        raise ValueError("UART_SITE_INVALID")
    uart = 0x43100000 + (site-1)*0x10000
    router = 0x43400000 + (site-1)*0x10000
    return (
        MMIOAperture(uart, frozenset({DATA, IER, FCR, LCR, MCR, LSR}),
                     frozenset({DATA, IER, FCR, LCR, MCR}), size=0x10000),
        MMIOAperture(router,
                     frozenset({0x00, 0x04, 0x08, 0x10, 0x14, 0x1C, 0x2C,
                                0x4C, 0x50, 0x54, 0x100, 0x104, 0x140, 0x144}),
                     frozenset({0x10, 0x14, 0x1C, 0x48, 0x50, 0x100, 0x104}),
                     size=0x10000),
    )


def _verify_admission(site: int, resource: tuple[int, int, int]) -> None:
    try:
        path = ADMISSION_DIR / f"uart-site{site}-admission"
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or
                info.st_mode & 0o077 or not 0 < info.st_size <= 4096):
            raise ValueError("untrusted record")
        entries = [line.split("=", 1) for line in path.read_text().splitlines()]
        values = dict(entries)
        if len(values) != len(entries):
            raise ValueError("duplicate record fields")
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        expected = {"schema": "plasma.uart.ps-admission.v1",
                    "site_id": str(site), "boot_id": boot_id,
                    "uart_base": f"0x{resource[0]:08X}",
                    "pin_router_base": f"0x{resource[1]:08X}",
                    "uart_route": f"0x{resource[2]:012X}",
                    "manager_operating": "1", "active_image_attested": "1",
                    "owner_scan_complete": "1", "axi_isolation_proven": "1"}
        if (any(values.get(k) != v for k, v in expected.items()) or
                int(values.get("record_expires_epoch", "0")) <= time.time()):
            raise ValueError("record mismatch or expiry")
    except (OSError, ValueError) as exc:
        raise UartTransportError("UART_ADMISSION_INVALID") from exc


def _verify_owned_leases(transport, router, site: int) -> None:
    uart = getattr(transport.read32, "__self__", None)
    route = getattr(router._read32, "__self__", None)
    if (not isinstance(uart, SiteMMIO) or not isinstance(route, SiteMMIO) or
            getattr(transport.write32, "__self__", None) is not uart or
            getattr(router._write32, "__self__", None) is not route or
            uart._parent is not route._parent or
            uart._parent.site_owner != site or
            uart._parent.site_owner_protocol != "uart" or
            uart.site_id != site or route.site_id != site or
            uart.base != transport.base or route.base != router.base or
            uart._parent._owners.get(uart.base) is not uart or
            uart._parent._owners.get(route.base) is not route):
        raise UartTransportError("UART_SITE_LEASE_INVALID")


class UartProgrammingSession:
    """Root-admitted session. Configuration happens before any pad drive.

    No device algorithm or production route registration is added here.
    Caller retains the Root record and seals/reconciles on unproven cleanup.
    """
    def __init__(self, transport: AxiUartTransport, router, *, site: int,
                 resource: tuple[int, int, int]):
        uart, pins = site_apertures(site)
        if (resource != (uart.base, pins.base, UART_ROUTE) or
                transport.base != uart.base or router.site_id != site or
                router.base != pins.base):
            raise ValueError("UART_SITE_RESOURCE_MISMATCH")
        self.transport, self.router, self.site = transport, router, site
        self.resource = resource
        self.active = False
        self.engaged_status = 0

    def __enter__(self):
        _verify_owned_leases(self.transport, self.router, self.site)
        _verify_admission(self.site, self.resource)
        r, uart = self.router, self.transport
        touched = False
        try:
            r.admit()
            if not r.capability & 2:
                raise UartTransportError("UART_CAPABILITY_ABSENT")
            status = r.status()
            if (not status & 8 or status & 0x11 or r.native_lock() or
                    r.gpio_state()[0] or r.active() or r.shadow() or r.pad_oe()):
                raise UartTransportError("UART_ROUTER_NOT_IDLE")
            # The disconnected route prevents a live RX start bit and TX
            # drive while the aliased registers change banks.
            uart.configure()
            touched = True
            r.stage_route(UART_ROUTE)
            self.engaged_status = r.commit()
            if r.active() != UART_ROUTE or r.pad_oe():
                uart._fail("UART_ROUTE_UNPROVEN")
            r.lease_acquire()
            if r.native_lock() != 1:
                uart._fail("UART_LEASE_UNPROVEN")
            self.active = True
            return self
        except BaseException:
            if not uart.uncertain and not r.counters["poisoned"]:
                try:
                    if uart.started and not uart.safe_cleanup():
                        uart._fail("UART_RELEASE_UNPROVEN")
                    if touched:
                        report = r.safe_cleanup()
                        if any(report[k] for k in ("native_lock", "active", "pad_oe", "gpio_dir")):
                            uart._fail("UART_RELEASE_UNPROVEN")
                except BaseException:
                    uart.uncertain = True
            raise

    def write(self, data: bytes, timeout_s: float):
        if not self.active:
            raise UartTransportError("UART_SESSION_INVALID")
        self.transport.write(data, timeout_s)

    def read(self, size: int, timeout_s: float) -> bytes:
        if not self.active:
            raise UartTransportError("UART_SESSION_INVALID")
        return self.transport.read(size, timeout_s)

    def __exit__(self, _type, _value, _traceback):
        self.active = False
        uart, r = self.transport, self.router
        if uart.uncertain or r.counters["poisoned"] or not uart.safe_cleanup():
            uart._fail("UART_RELEASE_UNPROVEN")
        try:
            report = r.safe_cleanup()
            if (any(report[k] for k in ("native_lock", "active", "pad_oe", "gpio_dir"))
                    or (report["status"] >> 16) & 0xFF !=
                       (self.engaged_status >> 16) & 0xFF):
                uart._fail("UART_RELEASE_UNPROVEN")
        except BaseException:
            uart.uncertain = True
            raise


@dataclass
class UartJobSession:
    """Engineering transport session; no programming result or Catalog claim."""
    native: UartProgrammingSession
    config: UartConfig
    release_verified: bool = False

    def write(self, data: bytes, timeout_s: float):
        self.native.write(data, timeout_s)

    def read(self, size: int, timeout_s: float) -> bytes:
        return self.native.read(size, timeout_s)


@contextmanager
def root_uart_job_session(site: int, *, bound_settings: Mapping,
                          admit: Callable, revoke: Callable, router_library,
                          cancel: Callable[[], bool] = lambda: False):
    """Trusted Host supplies callbacks from its verified release.

    No service registers a UART programming Provider in IP-4C.1. There is
    no caller-supplied address/route or per-Site setting override. An
    unproven failure retains the record for the existing startup seal.
    """
    cfg = UartConfig.from_bound_settings(bound_settings)
    apertures = site_apertures(site)
    if os.geteuid() != 0:
        raise UartTransportError("UART_ROOT_SITE_REQUIRED")
    record = ADMISSION_DIR / f"uart-site{site}-admission"
    if os.path.lexists(record):
        raise UartTransportError("SITE_ADMISSION_RECORD_PRESENT")
    resource = (apertures[0].base, apertures[1].base, UART_ROUTE)
    receipt = admit(site)
    if (receipt.get("result") != "SITE_ADMISSION_RECORD_ISSUED"
            or receipt.get("site_id") != site
            or receipt.get("record") != str(record)
            or receipt.get("uart_base") != f"0x{resource[0]:08X}"
            or receipt.get("pin_router_base") != f"0x{resource[1]:08X}"
            or receipt.get("uart_route") != f"0x{resource[2]:012X}"):
        raise UartTransportError("UART_ADMISSION_RECEIPT_INVALID", uncertain=True)
    _verify_admission(site, resource)
    with LinuxMMIO(apertures, site_owner=site, site_owner_protocol="uart") as mmio:
        with mmio.claim_site(site, resource[0]) as uart, mmio.claim_site(site, resource[1]) as pins:
            driver = AxiUartTransport(uart.read32, uart.write32, base=resource[0],
                                      config=cfg, cancel=cancel)
            router = PinRouter(router_library, pins.read32, pins.write32,
                               site_id=site, base=resource[1])
            with UartProgrammingSession(driver, router, site=site, resource=resource) as native:
                session = UartJobSession(native, cfg)
                yield session
            revoked = revoke(site)
            if (revoked.get("result") != "SITE_ADMISSION_RECORD_REVOKED"
                    or revoked.get("site_id") != site or revoked.get("existed") is not True
                    or os.path.lexists(record)):
                raise UartTransportError("UART_ADMISSION_REVOKE_UNPROVEN", uncertain=True)
    session.release_verified = True
