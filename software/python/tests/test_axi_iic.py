"""Host-only AXI IIC transport tests; no FPGA, Z2 or EEPROM access."""
from __future__ import annotations

from collections import deque

import pytest
import plasma_interfaces.axi_iic as iic_module

from plasma_interfaces.axi_iic import (
    AxiIicTransport, IicMessage, IicProgrammingSession, IicTransportError,
    CR, ISR, RX, RX_PIRQ, SR, TX, START, STOP, site_apertures,
    TIMING_REGISTERS, timing_profile,
)
from plasma_interfaces.linux_mmio import LinuxMMIO, MMIOError


BASE = 0x43300000


class FakeIic:
    def __init__(self, *, data=b"\x11\x22\x33\x44", nack=False,
                 arbitration=False, stuck=False, hang=False):
        self.words = []
        self.registers = {CR: 0, **dict.fromkeys(TIMING_REGISTERS, 0)}
        self.rx = deque()
        self.data = data
        self.flags = 0
        self.busy = False
        self.nack = nack
        self.arbitration = arbitration
        self.stuck = stuck
        self.hang = hang

    def read32(self, address):
        offset = address - BASE
        if offset == SR:
            return (0x80 | (0x40 if not self.rx else 0) |
                    (4 if self.busy or self.stuck else 0))
        if offset == ISR:
            return self.flags
        if offset == RX:
            return self.rx.popleft()
        if offset in self.registers:
            return self.registers[offset]
        raise AssertionError(hex(address))

    def write32(self, address, value):
        offset = address - BASE
        self.words.append((offset, value))
        if offset == ISR:
            self.flags ^= value
        elif offset == TX:
            if value & START:
                self.busy = True
                if self.arbitration:
                    self.flags |= 1
                elif self.nack:
                    self.flags |= 2
                    self.busy = False
            elif not self.nack and value & STOP and value <= 0x2FF:
                if self.hang:
                    return
                if self.words[-2][1] & 1 and self.words[-2][1] & START:
                    self.rx.extend(self.data[:value & 0xFF])
                    self.flags |= 2  # expected receiver's final NACK
                self.busy = False
                self.flags |= 4
            else:
                self.flags |= 4  # output pipeline empty for repeated START
        elif offset in self.registers:
            self.registers[offset] = value
        elif offset == RX_PIRQ:
            pass
        else:
            raise AssertionError(hex(address))


def transport(fake, *, clock=None):
    return AxiIicTransport(fake.read32, fake.write32, base=BASE,
                           clock=clock or __import__("time").monotonic)


def test_at24c02_shaped_write_and_repeated_start_read():
    fake = FakeIic()
    driver = transport(fake)
    driver.initialize()
    assert driver.transfer((IicMessage(0x50, write=b"\x33\xAB\xCD"),)) == (b"",)
    assert (TX, START | 0xA0) in fake.words
    assert (TX, STOP | 0xCD) in fake.words
    assert driver.transfer((IicMessage(0x50, write=b"\x33"),
                            IicMessage(0x50, read_length=4))) == (b"", b"\x11\x22\x33\x44")
    words = [value for offset, value in fake.words if offset == TX]
    assert words[-4:] == [0x1A0, 0x33, 0x1A1, 0x204]
    assert driver.safe_cleanup()


@pytest.mark.parametrize("bad", [IicMessage(0x50, write=b"\x01")])
def test_no_unowned_or_invalid_transfer(bad):
    fake = FakeIic()
    driver = transport(fake)
    with pytest.raises(IicTransportError, match="IIC_TRANSFER_INVALID"):
        driver.transfer((bad,))
    assert fake.words == []
    for kwargs in ({"address": 0x00, "write": b"\x01"},
                   {"address": 0x50, "write": b"x" * 15},
                   {"address": 0x50, "read_length": 17},
                   {"address": 0x50, "write": b"\x01", "read_length": 1}):
        with pytest.raises(ValueError, match="IIC_MESSAGE_INVALID"):
            IicMessage(**kwargs)


def test_nack_is_distinct_from_expected_final_read_nack():
    fake = FakeIic(nack=True)
    driver = transport(fake)
    driver.initialize()
    with pytest.raises(IicTransportError, match="IIC_NACK"):
        driver.transfer((IicMessage(0x50, write=b"\x01"),))
    assert driver.safe_cleanup()


def test_arbitration_and_timeout_fail_closed():
    fake = FakeIic(arbitration=True)
    driver = transport(fake)
    driver.initialize()
    with pytest.raises(IicTransportError, match="IIC_ARBITRATION_LOST"):
        driver.transfer((IicMessage(0x50, write=b"\x01"),))
    assert driver.uncertain and not driver.safe_cleanup()
    ticks = iter((0, 0, 1))
    stuck = FakeIic(stuck=True)
    timed = transport(stuck, clock=lambda: next(ticks, 1))
    with pytest.raises(IicTransportError, match="IIC_BUS_BUSY"):
        timed.initialize()
    assert all(offset != TX for offset, _ in stuck.words)
    hang = FakeIic(hang=True)
    steps = iter((0.0, 0.0, 1.0))
    driver = transport(hang, clock=lambda: next(steps, 1.0))
    driver.initialize()
    with pytest.raises(IicTransportError, match="IIC_TIMEOUT"):
        driver.transfer((IicMessage(0x50, write=b"\x01"),))
    assert driver.uncertain and not driver.safe_cleanup()


class FakeRouter:
    site_id, base, capability = 1, 0x43400000, 8

    def __init__(self):
        self.route = 0
        self.lock = 0
        self.calls = []
        self.counters = {"poisoned": False}

    def admit(self):
        self.calls.append("admit")

    def status(self):
        return 8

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

    def stage_route(self, route):
        self.calls.append("stage")
        self.route = route

    def commit(self):
        self.calls.append("commit")
        return 8

    def lease_acquire(self):
        self.calls.append("lease")
        self.lock = 1

    def safe_cleanup(self):
        self.calls.append("cleanup")
        self.lock = self.route = 0
        return {"native_lock": 0, "active": 0, "pad_oe": 0,
                "gpio_dir": 0, "status": 8}


def test_session_orders_route_native_lease_transfer_and_cleanup(monkeypatch):
    monkeypatch.setattr(iic_module, "_verify_owned_leases", lambda *args: None)
    monkeypatch.setattr(iic_module, "_verify_admission", lambda *args: None)
    fake, router = FakeIic(), FakeRouter()
    driver = transport(fake)
    with IicProgrammingSession(driver, router, site=1,
                               resource=(BASE, 0x43400000, 0xDC0000)) as session:
        assert session.transfer((IicMessage(0x50, write=b"\x00"),)) == (b"",)
    assert router.calls == ["admit", "stage", "commit", "lease", "cleanup"]
    assert fake.words.index((CR, 0)) > fake.words.index((TX, STOP))


def test_iic_uses_existing_site_lock_and_exact_two_mmio_apertures(tmp_path):
    image = tmp_path / "fake-axi"
    with image.open("wb") as handle:
        handle.truncate(0x43410000)
    lock = tmp_path / "ppu-fence"
    apertures = site_apertures(1)
    with LinuxMMIO(apertures, device=str(image), owner_lock=str(lock),
                   site_owner=1, site_owner_protocol="iic") as backend:
        with backend.claim_site(1, apertures[0].base) as iic:
            with backend.claim_site(1, apertures[1].base) as router:
                iic.write32(BASE + CR, 1)
                router.write32(0x43400000 + 0x50, 0)
                with pytest.raises(MMIOError, match="escapes"):
                    iic.read32(0x43400000)
                with pytest.raises(MMIOError, match="escapes"):
                    router.write32(BASE + TX, 0)
                with pytest.raises(MMIOError, match="allowlist"):
                    iic.write32(BASE + 0x114, 1)
                class RouterCallbacks:
                    _read32, _write32, base = router.read32, router.write32, router.base
                class TransportCallbacks:
                    read32, write32, base = iic.read32, iic.write32, iic.base
                iic_module._verify_owned_leases(TransportCallbacks(),
                                                RouterCallbacks(), 1)
    with pytest.raises(MMIOError, match="exact transport"):
        LinuxMMIO(apertures[:1], device=str(image), owner_lock=str(lock),
                  site_owner=1, site_owner_protocol="iic")


def test_session_requires_current_root_admission(monkeypatch, tmp_path):
    monkeypatch.setattr(iic_module, "ADMISSION_DIR", tmp_path)
    resource = (BASE, 0x43400000, 0xDC0000)
    with pytest.raises(IicTransportError, match="IIC_ADMISSION_INVALID"):
        iic_module._verify_admission(1, resource)
    boot = __import__("pathlib").Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    record = tmp_path / "iic-site1-admission"
    record.write_text("\n".join(("schema=plasma.iic.ps-admission.v1", "site_id=1",
                                 f"boot_id={boot}", "iic_base=0x43300000",
                                 "pin_router_base=0x43400000", "iic_route=0x000000DC0000",
                                 "manager_operating=1", "active_image_attested=1",
                                 "owner_scan_complete=1", "record_expires_epoch=1")))
    record.chmod(0o600)
    with pytest.raises(IicTransportError, match="IIC_ADMISSION_INVALID"):
        iic_module._verify_admission(1, resource)


@pytest.mark.parametrize("rate,expected", [
    (100_000, (570, 500, 430, 55, 570, 497, 493, 1)),
    (400_000, (90, 90, 90, 40, 160, 97, 143, 1)),
    (1_000_000, (38, 38, 38, 17, 62, 37, 53, 1)),
])
def test_iic_clock_profile_readback_and_enable_order(rate, expected):
    fake = FakeIic()
    driver = AxiIicTransport(fake.read32, fake.write32, base=BASE,
                             requested_hz=rate)
    driver.initialize()
    assert tuple(fake.words[:8]) == tuple(zip(TIMING_REGISTERS, expected))
    assert tuple(fake.registers[x] for x in TIMING_REGISTERS) == expected
    assert timing_profile(rate) == expected
    with pytest.raises(IicTransportError, match="IIC_CLOCK_SESSION_ACTIVE"):
        driver.configure_clock()
    assert driver.safe_cleanup()
    # Reopening a legacy profile explicitly returns to 100 kHz.
    transport(fake).initialize()
    assert tuple(fake.registers[x] for x in TIMING_REGISTERS) == timing_profile(100_000)


@pytest.mark.parametrize("rate", [0, 100_001, 3_400_000, True, "400000", 400000.0])
def test_iic_clock_invalid_rate_no_mmio(rate):
    fake = FakeIic()
    with pytest.raises(ValueError, match="IIC_CLOCK_RATE_UNSUPPORTED"):
        AxiIicTransport(fake.read32, fake.write32, base=BASE, requested_hz=rate)
    assert fake.words == []


@pytest.mark.parametrize("busy", ["bus", "rx", "enabled"])
def test_iic_clock_refuses_nonquiescent_core(busy):
    fake = FakeIic(stuck=busy == "bus")
    if busy == "rx":
        fake.rx.append(1)
    if busy == "enabled":
        fake.registers[CR] = 1
    with pytest.raises(IicTransportError, match="IIC_BUS_BUSY|IIC_CLOCK_NOT_QUIESCENT"):
        transport(fake).initialize()
    assert fake.words == []


def test_iic_clock_readback_failure_poison_no_enable_or_retry():
    fake = FakeIic()
    read = fake.read32

    def mismatch(address):
        value = read(address)
        return value ^ 1 if address == BASE + TIMING_REGISTERS[3] else value

    driver = AxiIicTransport(mismatch, fake.write32, base=BASE,
                             requested_hz=1_000_000)
    with pytest.raises(IicTransportError, match="IIC_CLOCK_READBACK_MISMATCH") as err:
        driver.initialize()
    assert err.value.uncertain and driver.uncertain
    assert all(offset in TIMING_REGISTERS for offset, _ in fake.words)
    assert not driver.safe_cleanup()
    with pytest.raises(IicTransportError, match="IIC_SESSION_INVALID"):
        driver.initialize()
