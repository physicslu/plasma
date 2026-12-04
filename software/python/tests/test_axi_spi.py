"""Host-only SPI transport regression: no device, /dev/mem or FPGA."""
from collections import deque

import pytest

from plasma_interfaces.axi_spi import (
    AxiSpiTransport, SpiTransportError, CR, SR, ISR, SS, TX, RX,
    EN, INHIBIT, CPOL, CPHA, RX_EMPTY, RX_FULL, TX_EMPTY, TX_FULL,
    FIFO_DEPTH,
)

BASE = 0x43200000


class FakeSpi:
    def __init__(self, *, hang=False, overrun=False):
        self.cr, self.ss, self.flags = INHIBIT, 1, 0
        self.tx, self.rx = deque(), deque()
        self.writes, self.transmitted = [], []
        self.hang, self.overrun = hang, overrun
        self.pipeline = None

    def read32(self, address):
        offset = address - BASE
        if offset == CR:
            return self.cr
        if offset == SS:
            return self.ss
        if offset == ISR:
            return self.flags
        if offset == RX:
            return self.rx.popleft()
        assert offset == SR
        # Independent shift progress: TX empty can precede RX final byte.
        if not self.cr & INHIBIT and not self.hang:
            if self.pipeline is not None:
                byte, self.pipeline = self.pipeline, None
                self.transmitted.append(byte)
                self.rx.append(byte ^ 0xFF)
                if self.overrun:
                    self.flags |= 0x20
            elif self.tx:
                self.pipeline = self.tx.popleft()
        return ((RX_EMPTY if not self.rx else 0) |
                (RX_FULL if len(self.rx) == FIFO_DEPTH else 0) |
                (TX_EMPTY if not self.tx else 0) |
                (TX_FULL if len(self.tx) == FIFO_DEPTH else 0))

    def write32(self, address, value):
        offset = address - BASE
        self.writes.append((offset, value))
        if offset == CR:
            if value & INHIBIT and not self.cr & INHIBIT:
                assert not self.tx and not self.rx and self.pipeline is None
            self.cr = value
        elif offset == SS:
            assert self.cr & INHIBIT
            self.ss = value
        elif offset == TX:
            assert self.cr & INHIBIT and self.ss == 0
            assert len(self.tx) < FIFO_DEPTH
            self.tx.append(value)
        else:
            raise AssertionError(offset)


def driver(fake, **kw):
    return AxiSpiTransport(fake.read32, fake.write32, base=BASE, **kw)


@pytest.mark.parametrize("mode", range(4))
@pytest.mark.parametrize("length", [1, 4, 255, 256, 257, 1024])
def test_full_duplex_fifo_and_single_cs(mode, length):
    fake = FakeSpi()
    spi = driver(fake, mode=mode)
    spi.initialize()
    assert bool(fake.cr & CPOL) == bool(mode & 2)
    assert bool(fake.cr & CPHA) == bool(mode & 1)
    tx = bytes(i % 256 for i in range(length))
    assert spi.transfer(tx) == bytes(b ^ 0xFF for b in tx)
    assert bytes(fake.transmitted) == tx
    assert [v for o, v in fake.writes if o == SS] == [1, 0, 1]
    assert spi.safe_cleanup() and not fake.cr & EN


def test_invalid_and_stale_state_no_writes():
    fake = FakeSpi()
    spi = driver(fake)
    with pytest.raises(SpiTransportError, match="SPI_TRANSFER_INVALID"):
        spi.transfer(b"x")
    assert not fake.writes
    fake.ss = 0
    with pytest.raises(SpiTransportError, match="SPI_CONTROLLER_NOT_IDLE"):
        spi.initialize()
    assert not fake.writes
    assert spi.uncertain


@pytest.mark.parametrize("fault", ["hang", "overrun"])
def test_fault_retains_uncertain_state_no_retry_or_mmio_cleanup(fault):
    fake = FakeSpi(hang=fault == "hang", overrun=fault == "overrun")
    ticks = iter(i / 10 for i in range(100))
    spi = driver(fake, clock=lambda: next(ticks, 100.0), timeout_s=1)
    spi.initialize()
    with pytest.raises(SpiTransportError, match="SPI_TIMEOUT|SPI_CONTROLLER_FAULT"):
        spi.transfer(b"x")
    writes = list(fake.writes)
    assert spi.uncertain and not spi.safe_cleanup()
    with pytest.raises(SpiTransportError, match="SPI_TRANSFER_INVALID"):
        spi.transfer(b"x")
    assert fake.writes == writes


def test_exact_site_mmio_apertures(tmp_path):
    from plasma_interfaces.axi_spi import site_apertures
    from plasma_interfaces.linux_mmio import LinuxMMIO, MMIOError
    apertures = site_apertures(1)
    assert tuple(item.base for item in apertures) == (BASE, 0x43400000)
    with pytest.raises(MMIOError, match="exact transport"):
        LinuxMMIO(apertures[:1], device=str(tmp_path / "axi"),
                  owner_lock=str(tmp_path / "lock"), site_owner=1,
                  site_owner_protocol="spi")
    with pytest.raises(ValueError, match="SPI_SITE_INVALID"):
        site_apertures(3)


def test_session_reuses_router_lease_and_releases_after_controller(monkeypatch):
    from plasma_interfaces import axi_spi
    from test_axi_iic import FakeRouter
    monkeypatch.setattr(axi_spi, "_verify_owned_leases", lambda *args: None)
    monkeypatch.setattr(axi_spi, "_verify_admission", lambda *args: None)
    fake, router = FakeSpi(), FakeRouter()
    router.capability = 4
    spi = driver(fake)
    with axi_spi.SpiProgrammingSession(
            spi, router, site=1, resource=(BASE, 0x43400000, 0xBA98)) as session:
        assert session.transfer(b"\x9f\x00") == b"\x60\xff"
    assert router.calls == ["admit", "stage", "commit", "lease", "cleanup"]
    assert not fake.cr & EN


def test_spi_session_denies_unowned_callbacks_before_writes():
    from plasma_interfaces import axi_spi
    from test_axi_iic import FakeRouter
    fake, router = FakeSpi(), FakeRouter()
    router.capability = 4
    with pytest.raises(SpiTransportError, match="SPI_SITE_LEASE_INVALID"):
        with axi_spi.SpiProgrammingSession(
                driver(fake), router, site=1, resource=(BASE, 0x43400000, 0xBA98)):
            pytest.fail("unowned session admitted")
    assert fake.writes == [] and router.calls == []


def test_route_generation_loss_seals_session(monkeypatch):
    from plasma_interfaces import axi_spi
    from test_axi_iic import FakeRouter
    monkeypatch.setattr(axi_spi, "_verify_owned_leases", lambda *args: None)
    monkeypatch.setattr(axi_spi, "_verify_admission", lambda *args: None)
    fake, router = FakeSpi(), FakeRouter()
    router.capability = 4
    spi = driver(fake)
    with pytest.raises(SpiTransportError, match="SPI_RELEASE_UNPROVEN"):
        with axi_spi.SpiProgrammingSession(
                spi, router, site=1, resource=(BASE, 0x43400000, 0xBA98)) as session:
            router.status = lambda: 0x10008
            session.transfer(b"x")
    assert spi.uncertain and "cleanup" not in router.calls
    assert all(offset != TX for offset, _ in fake.writes)
