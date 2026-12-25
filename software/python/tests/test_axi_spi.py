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


@pytest.mark.parametrize("requested,divisor,actual", [
    (100_000, 250, 100_000), (781_250, 32, 781_250),
    (1_000_000, 25, 1_000_000), (5_000_000, 5, 5_000_000),
    (10_000_000, 3, 8_333_333), (20_000_000, 2, 12_500_000),
    (25_000_000, 1, 25_000_000),
])
def test_spi_clock_ceiling(requested, divisor, actual):
    from plasma_interfaces.axi_spi import spi_clock_divisor, MAX_SCK_HZ
    assert spi_clock_divisor(requested) == divisor
    assert MAX_SCK_HZ <= requested * divisor
    assert MAX_SCK_HZ // divisor == actual


@pytest.mark.parametrize("invalid", [True, 0, 99999, 25000001, 1.0, None])
def test_spi_clock_invalid_profile(invalid):
    from plasma_interfaces.axi_spi import spi_clock_divisor
    with pytest.raises(ValueError, match="SPI_CLOCK_INVALID"):
        spi_clock_divisor(invalid)


class FakeDivider:
    def __init__(self, fault=None):
        self.active, self.pending, self.writes = 32, 0, []
        self.fault = fault

    def read(self, off):
        if off == 0:
            return 0 if self.fault == "abi" else 0x53434431
        if off == 4:
            return 0x10000
        if off == 8:
            return self.active
        assert off == 16
        if self.fault == "not_idle":
            return 0
        if self.writes and self.fault == "denied":
            return 6
        if self.writes and self.fault == "timeout":
            return 5
        if self.pending:
            self.pending -= 1
            return 5
        return 4

    def write(self, off, val):
        assert off == 12
        self.writes.append(val)
        self.pending = 1
        if self.fault != "readback":
            self.active = val


def test_configure_clock_before_spi_init():
    fake, div = FakeSpi(), FakeDivider()
    spi = driver(fake)
    assert spi.configure_clock(div.read, div.write, requested_hz=10_000_000) == 8_333_333
    assert div.writes == [3] and spi.clock_divisor == 3 and not fake.writes
    spi.initialize()
    with pytest.raises(SpiTransportError, match="SPI_SESSION_INVALID"):
        spi.configure_clock(div.read, div.write, requested_hz=1_000_000)
    assert div.writes == [3]


@pytest.mark.parametrize("fault,code,writes", [
    ("abi", "SPI_CLOCK_ABI_MISMATCH", []),
    ("not_idle", "SPI_CLOCK_NOT_IDLE", []),
    ("denied", "SPI_CLOCK_DENIED", [5]),
    ("readback", "SPI_CLOCK_UNPROVEN", [5]),
    ("timeout", "SPI_TIMEOUT", [5]),
])
def test_clock_failure_seals_no_retry(fault, code, writes):
    fake, div = FakeSpi(), FakeDivider(fault)
    ticks = iter(i / 10 for i in range(100))
    spi = driver(fake, clock=lambda: next(ticks, 100.0), timeout_s=1)
    with pytest.raises(SpiTransportError, match=code):
        spi.configure_clock(div.read, div.write, requested_hz=5_000_000)
    assert spi.uncertain and div.writes == writes and fake.writes == []
    with pytest.raises(SpiTransportError, match="SPI_SESSION_INVALID"):
        spi.configure_clock(div.read, div.write, requested_hz=5_000_000)
    assert div.writes == writes


def test_programmable_spi_session_same_site_clock(monkeypatch, tmp_path):
    from plasma_interfaces import axi_spi
    from plasma_interfaces.linux_mmio import LinuxMMIO, MMIOError
    from test_axi_iic import FakeRouter
    fake, div, router = FakeSpi(), FakeDivider(), FakeRouter()
    router.capability = 4
    apertures = axi_spi.site_apertures(1, programmable=True)
    assert tuple(a.base for a in apertures) == (BASE, 0x43400000, 0x43600000)
    device = tmp_path / "fake-axi"
    device.touch()
    admissions = []
    monkeypatch.setattr(axi_spi, "_verify_admission", lambda *args: admissions.append(args))
    with LinuxMMIO(apertures, device=str(device), owner_lock=str(tmp_path/"fence"),
                   site_owner=1, site_owner_protocol="spi") as backend:
        with backend.claim_site(1, BASE) as spi_port, \
             backend.claim_site(1, 0x43400000) as route_port, \
             backend.claim_site(1, 0x43600000) as clock_port:
            def read32(address):
                return div.read(address-clock_port.base) if address >= clock_port.base else fake.read32(address)

            def write32(address, value):
                if address >= clock_port.base:
                    assert router.calls == ["admit"] and not fake.writes
                    div.write(address-clock_port.base, value)
                else:
                    fake.write32(address, value)

            monkeypatch.setattr(backend, "read32", read32)
            monkeypatch.setattr(backend, "write32", write32)
            router._read32, router._write32 = route_port.read32, route_port.write32
            spi = AxiSpiTransport(spi_port.read32, spi_port.write32, base=BASE)
            with axi_spi.SpiProgrammingSession(spi, router, site=1,
                    resource=(BASE, 0x43400000, 0xBA98), clock_port=clock_port,
                    requested_hz=5_000_000) as session:
                assert session.transfer(b"\x9f\x00") == b"\x60\xff"
            assert admissions == [(1, (BASE, 0x43400000, 0xBA98), 0x43600000)]
            assert div.writes == [5] and spi.nominal_sck_hz == 5_000_000
            assert router.calls == ["admit", "stage", "commit", "lease", "cleanup"]
    foreign = axi_spi.site_apertures(2, programmable=True)[2]
    with pytest.raises(MMIOError, match="exact transport"):
        LinuxMMIO(apertures[:2] + (foreign,), device=str(device),
                  owner_lock=str(tmp_path/"fence"), site_owner=1, site_owner_protocol="spi")


@pytest.mark.parametrize("fault", [None, "invalid-rate", "unknown-setting", "clock", "release", "verify"])
def test_c3_spi_profile_clock_policy(monkeypatch, fault):
    """Existing C-3 profile parser and receipt contract; simulated SPI only."""
    import base64
    import hashlib
    import threading
    import time
    from contextlib import contextmanager
    from pathlib import Path
    import json
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "scripts"))
    from ppu_site_worker import (
        parse_memory_profile, FlashImage, FlashRange, TransportDenied, TransportUnknown,
        operation_receipt_error,
    )
    from ppu_site_adapter_spi import SpiJobSession, SpiReadVerifyAdapter
    from plasma_opf.profile_v2 import parse_profile_v2
    root = Path(__file__).resolve().parents[3]
    doc = json.loads((root / "examples/opf-at24c02c-host-only-route.json").read_text()
                     )["profile"]["programming_profile"]
    doc["identity"] = {"profile_id": "spi-proof", "part_number": "SPI-PROOF",
                       "manufacturer_icpn": "SPI-PROOF"}
    doc["provider"] = {"id": "spi-read-verify",
                       "settings": {"spi_clock_hz": 10_000_000, "capacity_bytes": 256}}
    doc["memory"]["regions"][0]["operations"] = ["verify", "read"]
    if fault == "invalid-rate":
        doc["provider"]["settings"]["spi_clock_hz"] = 99_999
    if fault == "unknown-setting":
        doc["provider"]["settings"]["divider_mmio"] = 0x43600000
    calls = []
    payload = b"abcd"

    @contextmanager
    def factory(site, *, requested_hz):
        calls.append((site, requested_hz))
        def transfer(tx):
            assert tx == b"\x03\x00\x00\x02" + bytes(4)
            return bytes(4) + (b"xxxx" if fault == "verify" else payload)
        session = SpiJobSession(transfer, 25_000_000 if fault == "clock" else 8_333_333)
        yield session
        session.release_verified = fault != "release"

    adapter = SpiReadVerifyAdapter(driver_abi="host-only-spi:1",
                                   session_factory=factory, identity=lambda: {},
                                   startup_sealed_sites=lambda: set())
    route = {"provider_package": "spi-read-verify", "profile_package": "spi-proof",
             "transport": "fpga", "driver_abi": "host-only-spi:1",
             "operation": "programming", "operations": ["verify"], "max_image_bytes": 256}
    profile = parse_memory_profile(parse_profile_v2(doc).data, route, adapter)
    image = FlashImage(profile, payload, hashlib.sha256(payload).hexdigest(), 2)
    kwargs = dict(deadline=time.monotonic()+5, cancel=threading.Event(), image=image,
                  operations=("verify",))
    if fault in ("invalid-rate", "unknown-setting"):
        with pytest.raises(TransportDenied, match="SPI_PROFILE_INVALID"):
            adapter.run(1, "programming", **kwargs)
        assert not calls
        return
    if fault:
        with pytest.raises(TransportUnknown):
            adapter.run(1, "programming", **kwargs)
        assert calls == [(1, 10_000_000)]
        return
    result = adapter.run(1, "programming", **kwargs)
    assert result["safe_off"] is True
    assert result["spi_clock"] == {"requested_hz": 10_000_000, "divisor": 3,
                                   "nominal_sck_hz": 8_333_333, "measured": False}
    assert operation_receipt_error("verify", result["steps"]["verify"],
                                   image=image, flash_range=None) is None
    read = FlashRange(profile, "read", 2, 4)
    result = adapter.run(1, "read", deadline=time.monotonic()+5,
                         cancel=threading.Event(), flash_range=read)
    assert base64.b64decode(result["data_base64"]) == payload
    assert operation_receipt_error("read", result, image=None, flash_range=read) is None
    assert calls == [(1, 10_000_000), (1, 10_000_000)]
    with pytest.raises(TransportDenied, match="SPI_ROUTE_UNSUPPORTED"):
        adapter.run(1, "programming", **dict(kwargs, operations=("program",)))
    assert len(calls) == 2


def test_spi_root_factory_preserves_admission_on_uncertainty(monkeypatch, tmp_path):
    """Host-only Root factory orchestration; no real MMIO or privilege use."""
    from contextlib import contextmanager
    import ppu_site_adapter_spi as adapter
    record = tmp_path / "spi-site1-admission"
    calls = []
    monkeypatch.setattr(adapter, "ADMISSION_DIR", tmp_path)
    monkeypatch.setattr(adapter.os, "geteuid", lambda: 0)
    def admit(site):
        calls.append("admit")
        record.write_text("synthetic")
        return {"result": "SITE_ADMISSION_RECORD_ISSUED", "site_id": site,
                "record": str(record), "spi_base": "0x43200000",
                "pin_router_base": "0x43400000", "spi_route": "0x00000000BA98"}
    def revoke(site):
        calls.append("revoke")
        record.unlink()
        return {"result": "SITE_ADMISSION_RECORD_REVOKED", "site_id": site,
                "existed": True}
    def verify(site, resource, clock_base):
        assert (site, resource, clock_base) == (1, (0x43200000, 0x43400000, 0xBA98), 0x43600000)
        calls.append("verify")
    monkeypatch.setattr(adapter, "_verify_admission", verify)
    class Port:
        def read32(self, address):
            raise AssertionError("unexpected MMIO")
        def write32(self, address, value):
            raise AssertionError("unexpected MMIO")
    class Backend:
        def __init__(self, apertures, **kw):
            assert tuple(a.base for a in apertures) == (0x43200000, 0x43400000, 0x43600000)
            assert kw == {"site_owner": 1, "site_owner_protocol": "spi"}
        def __enter__(self):
            calls.append("lock")
            return self
        def __exit__(self, *args):
            calls.append("unlock")
        @contextmanager
        def claim_site(self, site, base):
            assert site == 1
            yield Port()
    class Native:
        def __init__(self, driver, router, **kw):
            assert kw["requested_hz"] == 10_000_000
            driver.nominal_sck_hz = 8_333_333
        def __enter__(self):
            calls.append("native-enter")
            return self
        def __exit__(self, *args):
            calls.append("native-exit")
        def transfer(self, tx):
            return tx
    monkeypatch.setattr(adapter, "LinuxMMIO", Backend)
    monkeypatch.setattr(adapter, "PinRouter", lambda *a, **kw: object())
    monkeypatch.setattr(adapter, "SpiProgrammingSession", Native)
    kw = dict(requested_hz=10_000_000, admit=admit, revoke=revoke, router_library=None)
    with adapter.root_spi_job_session(1, **kw) as session:
        assert session.transfer(b"x") == b"x"
        assert session.release_verified is False
    assert session.release_verified and not record.exists()
    assert calls == ["admit", "verify", "lock", "native-enter", "native-exit", "revoke", "unlock"]
    calls.clear()
    with pytest.raises(RuntimeError, match="uncertain"):
        with adapter.root_spi_job_session(1, **kw) as session:
            raise RuntimeError("uncertain")
    assert record.exists() and not session.release_verified and "revoke" not in calls
    with pytest.raises(adapter.TransportDenied, match="SITE_ADMISSION_RECORD_PRESENT"):
        with adapter.root_spi_job_session(1, **kw):
            pytest.fail("stale admission reused")


def test_spi_active_bundle_to_real_c3_socket():
    """Real OPF Bundle/Plan/Runtime/C-3 socket; only SPI electrical peer simulated."""
    import asyncio
    import json
    import os
    from pathlib import Path
    import sys
    import tempfile
    import time
    from contextlib import contextmanager
    from plasma_core.errors import PlasmaError
    from plasma_interfaces.site_worker_c3 import SiteWorkerControlClient
    from plasma_opf import bundle_v3 as b, profile_v2
    from .test_ofe1b_resource_reuse_job_image import stage_bundle

    if not sys.platform.startswith("linux"):
        pytest.skip("Linux SO_PEERCRED")
    import ppu_asset_set
    import ppu_site_worker as worker
    from ppu_site_worker_service import NotReadyAdapter
    from ppu_site_adapter_spi import SpiReadVerifyAdapter, SpiJobSession
    from ppu_opf_site_session import execute_neutral_memory

    root = Path(__file__).resolve().parents[3]
    raw = json.loads((root / "examples/opf-at24c02c-host-only-route.json").read_text())
    raw["route_id"] = "host-only-spi-clock-proof"
    raw["description"] = "Synthetic read/verify clock proof; not a qualified IC."
    raw["provider"]["id"] = "spi-read-verify"
    raw["profile"]["id"] = "spi-proof"
    raw["profile"]["capabilities"].update(
        target="SPI-PROOF", provider_package="spi-read-verify",
        operations=["verify", "read"], driver_abi="host-only-spi:1")
    doc = raw["profile"]["programming_profile"]
    doc["identity"] = {"profile_id": "spi-proof", "part_number": "SPI-PROOF",
                       "manufacturer_icpn": "SPI-PROOF"}
    doc["provider"] = {"id": "spi-read-verify",
                       "settings": {"spi_clock_hz": 10_000_000, "capacity_bytes": 256}}
    doc["memory"]["regions"][0]["operations"] = ["verify", "read"]
    route = b.parse_route(raw)
    image = bytes(range(256))
    built = b.build_user_image_bundle(route, image)
    resource = b.resource_set_descriptor(route)
    calls = []
    identity = {"status": "IMAGE", "image_id": "host-only-spi",
                "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                "firmware_sha256": "a" * 64}

    @contextmanager
    def session(site, *, requested_hz, confirm_image):
        confirm_image()
        assert site == 1 and requested_hz == 10_000_000
        calls.append((site, requested_hz))
        def transfer(tx):
            assert tx == b"\x03\x00\x00\x00" + bytes(256)
            return bytes(4) + image
        s = SpiJobSession(transfer, 8_333_333)
        yield s
        s.release_verified = True

    adapter = SpiReadVerifyAdapter(
        driver_abi="host-only-spi:1", session_factory=session,
        identity=lambda: identity, startup_sealed_sites=lambda: set(),
        platform=route.target)
    caps = profile_v2.installed_capabilities(route.provider_id, adapter.execution_procedures)
    with tempfile.TemporaryDirectory(prefix="ip4a1-") as directory:
        folder = Path(directory)
        stage_bundle(folder, built)
        active = ppu_asset_set.read_active(folder)
        core = worker.SiteWorkerCore(NotReadyAdapter("NO_OPENOCD"),
                                    provider_adapters=(adapter,), runtime_pid=os.getpid,
                                    lease_verifier=lambda job, kind: job in ("spi-v", "spi-read"),
                                    seal_dir=folder / "seals", image_root=folder / "images")
        server = worker.SiteWorkerServer(core, folder / "control.sock", role="control")
        server.start()
        client = SiteWorkerControlClient(server.socket_path)

        async def run_job(operation, job, data):
            asset = b.image_asset_descriptor(resource, data) if data else None
            binding = b.job_image_binding(resource, asset, ppu_id="host-test", site_id=1,
                                          operation=operation,
                                          operations=["verify"] if data else None,
                                          address=None if data else 0, length=None if data else 256)
            echo = {**binding, "asset_set_sha256": built.archive_sha256, "generation": 1,
                    "job_binding_sha256": b.sha256_hex(b.canonical_json(binding)),
                    **profile_v2.managed_execution_identity(
                        resource, caps, job_id=job, job_binding=binding,
                        asset_set_sha256=built.archive_sha256, target_finalization="NO_RESET")}
            assert echo["provider_settings"]["spi_clock_hz"] == 10_000_000
            kwargs = dict(product_root=folder, active_asset_set=active, job_id=job, site_id=1,
                          target=route.icpn, operation=operation, image=data,
                          image_root=folder / "images", job_deadline_monotonic=time.monotonic()+10,
                          job_timeout_s=10)
            before = list(calls)
            for tampered in (
                {**echo, "execution_plan_sha256": "0" * 64},
                {**echo, "provider_settings": {"spi_clock_hz": 25_000_000, "capacity_bytes": 256}},
            ):
                with pytest.raises(PlasmaError, match="NEUTRAL_EXECUTION_PLAN_MISMATCH"):
                    await execute_neutral_memory(client, **kwargs, job_binding=tampered)
                assert not client.call("status")["sessions"]
                assert calls == before
            return await execute_neutral_memory(client, **kwargs, job_binding=echo)

        try:
            result = asyncio.run(run_job("programming", "spi-v", image))
            assert result["result"] == "PASS" and result["safe_off"]
            assert result["opf_provider_package"] == route.provider_id
            assert result["steps"]["verify"]["readback_sha256"] == b.sha256_hex(image)
            read = asyncio.run(run_job("read", "spi-read", b""))
            assert read["data"] == image and read["safe_off"]
            assert calls == [(1, 10_000_000), (1, 10_000_000)]
            assert not client.call("status")["sessions"]
            assert not list((folder / "seals").glob("*.sealed"))
            assert not list((folder / "images").glob("*.bin"))
        finally:
            server.close()


@pytest.mark.parametrize("ship_spi", [False, True])
def test_installed_spi_provider_registration_same_release(monkeypatch, tmp_path, ship_spi):
    """Exercise trusted factory wiring, never execute Root helper or MMIO."""
    import json
    import sys
    from types import SimpleNamespace
    import ppu_site_worker_service as service
    from plasma_interfaces import pin_router

    release = tmp_path / "release"
    bootstrap = tmp_path / "bootstrap"
    bootstrap.mkdir()
    library = release / "runtime/ppu/native/libplasma_pin_router.so"
    helper = release / "runtime/control-plane/z2/plasma_spi_site_admission.py"
    helper.parent.mkdir(parents=True)
    helper.touch()
    if ship_spi:
        (bootstrap / "ppu_site_adapter_spi.py").touch()
    native = object()
    monkeypatch.setattr(service, "verified_iic_release", lambda p, b: (release, library))
    monkeypatch.setattr(service, "_root_owned", lambda path: None)
    monkeypatch.setattr(pin_router, "validate_armv7_library", lambda path: None)
    monkeypatch.setattr(pin_router, "load_library", lambda path: native)
    monkeypatch.setattr(service.sys, "path", list(sys.path))
    calls = []

    def invoke(argv, **kwargs):
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout="PLASMA_SPI_SITE_ADMISSION=" +
                               json.dumps({"result": "synthetic"}))
    monkeypatch.setattr(service.subprocess, "run", invoke)
    adapters = service.installed_iic_adapters(tmp_path, bootstrap)
    assert len(adapters) == (2 if ship_spi else 1)
    if ship_spi:
        spi = adapters[1]
        assert spi.provider_bindings == {("spi-read-verify", "fpga", "plasma_spi:1")}
        assert spi.supported_sites == {1, 2}
        assert spi.execution_procedures[0]["operations"] == ["verify"]
        assert spi._session_factory.keywords["router_library"] is native
        assert spi._session_factory.keywords["admit"](1) == {"result": "synthetic"}
        assert spi._session_factory.keywords["revoke"](2) == {"result": "synthetic"}
        assert calls == [[sys.executable, "-I", "-B", "-S", str(helper), "admit-programmable", "1"],
                         [sys.executable, "-I", "-B", "-S", str(helper), "revoke", "2"]]
    else:
        assert not calls


def test_spi_programmable_admission_cli_is_explicit(monkeypatch, capsys):
    """No legacy admit fallback; verify protocol-specific CLI dispatch."""
    import sys
    from pathlib import Path
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "scripts/z2"))
    import plasma_iic_site_admission as admission
    calls = []

    def admit(site, **kw):
        calls.append((site, kw))
        return {"result": "synthetic"}
    monkeypatch.setattr(admission, "admit", admit)
    assert admission.main(["admit-programmable", "1"], protocol="iic") == 2
    assert not calls
    assert admission.main(["admit-programmable", "2"], protocol="spi") == 0
    assert calls == [(2, {"protocol": "spi", "require_programmable": True})]
    assert "PLASMA_SPI_SITE_ADMISSION=" in capsys.readouterr().out
