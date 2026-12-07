"""UART transport candidate: fake MMIO only, no physical access."""
from collections import deque
from contextlib import contextmanager
from types import MappingProxyType

import plasma_interfaces.axi_uart as uart_module

import pytest

from plasma_interfaces.axi_uart import (
    AxiUartTransport, UartConfig, UartTransportError, SUPPORTED_BAUD,
    DATA, IER, FCR, LCR, MCR, LSR, DLAB, DR, OE, PE, FE, BI,
    THRE, TEMT, RX_ERROR, UART_ROUTE, UartProgrammingSession, site_apertures,
    root_uart_job_session,
)
from plasma_interfaces.linux_mmio import LinuxMMIO, MMIOError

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


BOUND = MappingProxyType({"uart_baud": 115200, "uart_data_bits": 8,
                          "uart_parity": "even", "uart_stop_bits_x2": 2,
                          "uart_rx_trigger": 4})


class FakeRouter:
    def __init__(self, driver, site=1):
        self.site_id = site
        self.base = 0x43400000 + (site-1)*0x10000
        self.capability = 2
        self.counters = {"poisoned": False}
        self.driver = driver
        self.route = self.lock = 0
        self.calls = []
        self.safety = 8

    def admit(self):
        self.calls.append("admit")

    def status(self):
        return self.safety

    def gpio_state(self):
        return (0, 0, 0)

    def native_lock(self):
        return self.lock

    def active(self):
        return self.route

    def shadow(self):
        return 0

    def pad_oe(self):
        return 0

    def stage_route(self, value):
        assert self.driver.started and self.route == self.lock == 0
        self.calls.append("stage")
        self.route = value

    def commit(self):
        self.calls.append("commit")
        return self.safety

    def lease_acquire(self):
        assert self.route == UART_ROUTE
        self.calls.append("lease")
        self.lock = 1

    def safe_cleanup(self):
        assert not self.driver.started
        self.calls.append("cleanup")
        self.route = self.lock = 0
        return {"native_lock": 0, "active": 0, "pad_oe": 0,
                "gpio_dir": 0, "status": self.safety}


def test_bound_configuration_cannot_carry_site_override():
    cfg = UartConfig.from_bound_settings(BOUND)
    assert cfg == UartConfig(115200, 8, "even", 2, 4)
    for settings in (dict(BOUND) | {"site_id": 2},
                     dict(BOUND) | {"uart_clock_hz": 48_000_000},
                     {k: v for k, v in BOUND.items() if k != "uart_parity"}):
        with pytest.raises(ValueError, match="UART_PROFILE_SETTINGS_INVALID"):
            UartConfig.from_bound_settings(settings)


def test_uart_session_configuration_before_route_and_cleanup(monkeypatch):
    monkeypatch.setattr(uart_module, "_verify_owned_leases", lambda *_: None)
    monkeypatch.setattr(uart_module, "_verify_admission", lambda *_: None)
    fake = FakeUart()
    dut = driver(fake, UartConfig.from_bound_settings(BOUND))
    router = FakeRouter(dut)
    with UartProgrammingSession(dut, router, site=1,
                                resource=(BASE, router.base, UART_ROUTE)) as session:
        assert router.lock == 1
        session.write(b"\x55", 1)
        fake.rx.append(0xAA)
        assert session.read(1, 1) == b"\xAA"
    assert router.calls == ["admit", "stage", "commit", "lease", "cleanup"]


def test_missing_admission_never_changes_mmio(monkeypatch, tmp_path):
    monkeypatch.setattr(uart_module, "ADMISSION_DIR", tmp_path)
    monkeypatch.setattr(uart_module, "_verify_owned_leases", lambda *_: None)
    fake = FakeUart()
    dut = driver(fake)
    router = FakeRouter(dut)
    with pytest.raises(UartTransportError, match="UART_ADMISSION_INVALID"):
        with UartProgrammingSession(dut, router, site=1,
                                    resource=(BASE, router.base, UART_ROUTE)):
            pytest.fail("unadmitted")
    assert not fake.writes and not router.calls


def test_uart_mmio_same_site_only_and_no_lsr_write(tmp_path):
    image = tmp_path / "fake-axi"
    with image.open("wb") as f:
        f.truncate(0x43410000)
    lock = tmp_path / "fence"
    apertures = site_apertures(1)
    with LinuxMMIO(apertures, device=str(image), owner_lock=str(lock),
                   site_owner=1, site_owner_protocol="uart") as backend:
        with backend.claim_site(1, apertures[0].base) as port:
            with backend.claim_site(1, apertures[1].base) as pins:
                port.write32(BASE+LCR, 3)
                with pytest.raises(MMIOError, match="allowlist"):
                    port.write32(BASE+LSR, 0)
                with pytest.raises(MMIOError, match="escapes"):
                    port.read32(pins.base)
                class RouterCallbacks:
                    _read32, _write32, base = pins.read32, pins.write32, pins.base
                class UartCallbacks:
                    read32, write32, base = port.read32, port.write32, port.base
                uart_module._verify_owned_leases(UartCallbacks(), RouterCallbacks(), 1)
    with pytest.raises(MMIOError, match="exact transport"):
        LinuxMMIO(apertures[:1], device=str(image), owner_lock=str(lock),
                  site_owner=1, site_owner_protocol="uart")
    for site in (3, 4, True):
        with pytest.raises(ValueError, match="UART_SITE_INVALID"):
            site_apertures(site)


def test_root_factory_uses_bound_settings_and_requires_verified_revoke(monkeypatch, tmp_path):
    # Test only injected trusted callbacks and fake MMIO. No physical device.
    monkeypatch.setattr(uart_module, "ADMISSION_DIR", tmp_path)
    monkeypatch.setattr(uart_module.os, "geteuid", lambda: 0)
    monkeypatch.setattr(uart_module, "_verify_owned_leases", lambda *_: None)
    monkeypatch.setattr(uart_module, "_verify_admission", lambda *_: None)
    records = []
    drivers = []
    calls = []

    @contextmanager
    def fake_mmio(apertures, *, site_owner, site_owner_protocol):
        assert site_owner_protocol == "uart"
        fake = FakeUart()
        delta = apertures[0].base-BASE
        class Port:
            def read32(self, address):
                return fake.read32(address-delta)
            def write32(self, address, value):
                fake.write32(address-delta, value)
        class Backend:
            @contextmanager
            def claim_site(self, site, base):
                assert site == site_owner
                yield Port()
        yield Backend()

    make_driver = uart_module.AxiUartTransport
    def capture_driver(*args, **kwargs):
        instance = make_driver(*args, **kwargs)
        drivers.append(instance)
        return instance

    monkeypatch.setattr(uart_module, "LinuxMMIO", fake_mmio)
    monkeypatch.setattr(uart_module, "AxiUartTransport", capture_driver)
    monkeypatch.setattr(uart_module, "PinRouter",
                        lambda *args, site_id, base: FakeRouter(drivers[-1], site_id))

    def admit(site):
        record = tmp_path / f"uart-site{site}-admission"
        record.write_text("synthetic")
        records.append(record)
        calls.append(("admit",site))
        return {"result": "SITE_ADMISSION_RECORD_ISSUED", "site_id": site,
                "record": str(record), "uart_base": f"0x{0x43100000+(site-1)*0x10000:08X}",
                "pin_router_base": f"0x{0x43400000+(site-1)*0x10000:08X}",
                "uart_route": f"0x{UART_ROUTE:012X}"}

    def revoke(site):
        (tmp_path / f"uart-site{site}-admission").unlink()
        calls.append(("revoke",site))
        return {"result": "SITE_ADMISSION_RECORD_REVOKED", "site_id": site, "existed": True}

    # One immutable Profile, two engineering Site sessions. No alternative
    # per-Site configuration field or runtime override in the factory.
    for site in (1, 2):
        with root_uart_job_session(site, bound_settings=BOUND, admit=admit,
                                   revoke=revoke, router_library=None) as session:
            assert session.config == UartConfig.from_bound_settings(BOUND)
            session.write(b"\x55", 1)
        assert session.release_verified
    assert drivers[0].config == drivers[1].config
    assert calls == [("admit",1),("revoke",1),("admit",2),("revoke",2)]
    assert not any(p.exists() for p in records)
    with pytest.raises(UartTransportError, match="UART_ADMISSION_REVOKE_UNPROVEN"):
        with root_uart_job_session(1, bound_settings=BOUND, admit=admit,
                                   revoke=lambda _: {}, router_library=None) as session:
            session.write(b"\x55",1)
    assert not session.release_verified and records[-1].exists()
