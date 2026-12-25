"""Host-only EEPROM family tests: no hardware or production qualification."""
import pytest

from plasma_interfaces.axi_iic import IicMessage, IicTransportError, MAX_READ, MAX_WRITE
from plasma_interfaces.eeprom_24c import Eeprom24cProvider, EepromGeometry


# Representative geometry fixtures, not official ICPN qualification records.
# 1/2/4/8/16/32/64/128/256/512 Kbit, three addressing modes.
GEOMETRIES = (
    (128, 8, 1, 0), (256, 8, 1, 0), (512, 16, 1, 1),
    (1024, 16, 1, 2), (2048, 16, 1, 3), (4096, 32, 2, 0),
    (8192, 32, 2, 0), (16384, 64, 2, 0), (32768, 64, 2, 0),
    (65536, 128, 2, 0),
)


class FakeEeprom:
    def __init__(self, geometry):
        self.g = geometry
        self.memory = bytearray(b"\xff" * geometry.capacity_bytes)
        self.calls = []
        self.now = 0.0
        self.busy_until = 0.0

    def sleep(self, seconds):
        self.now += seconds

    def transfer(self, messages):
        assert self.now >= self.busy_until
        self.calls.append(messages)
        first = messages[0]
        assert first.address & ~((1 << self.g.bank_bits) - 1) == self.g.slave_address
        assert len(first.write) <= MAX_WRITE
        bank = first.address - self.g.slave_address
        word = int.from_bytes(first.write[:self.g.address_bytes], "big")
        offset = bank * (256 ** self.g.address_bytes) + word
        payload = first.write[self.g.address_bytes:]
        if len(messages) == 1:
            assert payload
            end = offset + len(payload)
            assert end <= len(self.memory)
            assert offset // self.g.page_size == (end - 1) // self.g.page_size
            self.memory[offset:end] = payload
            self.busy_until = self.now + self.g.write_cycle_max_ms / 1000
            return (b"",)
        assert not payload
        assert len(messages) == 2 and messages[1].address == first.address
        n = messages[1].read_length
        assert 0 < n <= MAX_READ
        assert word + n <= 256 ** self.g.address_bytes
        assert offset + n <= len(self.memory)
        return b"", bytes(self.memory[offset:offset+n])


def setup(geometry):
    fake = FakeEeprom(geometry)
    provider = Eeprom24cProvider(geometry, fake.transfer,
                                 clock=lambda: fake.now, sleep=fake.sleep)
    return provider, fake


@pytest.mark.parametrize("capacity,page,width,banks", GEOMETRIES)
def test_full_capacity_round_trip(capacity, page, width, banks):
    g = EepromGeometry(capacity, page, width, banks, 0x50, 5)
    provider, fake = setup(g)
    image = bytes((i * 17 + i // 256) % 256 for i in range(capacity))
    provider.program(0, image, deadline=100)
    assert fake.memory == image
    assert provider.verify(0, image, deadline=100) == image
    assert provider.read(capacity-1, 1, deadline=100) == image[-1:]


def test_banked_crossing_exact_wire_addresses():
    p, f = setup(EepromGeometry(512, 16, 1, 1, 0x52, 5))
    p.program(255, b"ABC", deadline=1)
    assert f.calls == [(IicMessage(0x52, write=b"\xffA"),),
                       (IicMessage(0x53, write=b"\x00BC"),)]
    f.calls.clear()
    assert p.read(255, 3, deadline=1) == b"ABC"
    assert f.calls == [(IicMessage(0x52, write=b"\xff"), IicMessage(0x52, read_length=1)),
                       (IicMessage(0x53, write=b"\x00"), IicMessage(0x53, read_length=2))]


def test_two_byte_big_endian_and_partial_page():
    p, f = setup(EepromGeometry(8192, 32, 2, 0, 0x50, 5))
    p.program(0x11f, bytes(range(15)), deadline=1)
    assert [m[0].write for m in f.calls] == [
        b"\x01\x1f\x00", b"\x01\x20" + bytes(range(1, 13)),
        b"\x01\x2c" + bytes(range(13, 15)),
    ]


def test_invalid_range_and_deadline_before_transfer():
    p, f = setup(EepromGeometry(256, 8, 1, 0, 0x50, 5))
    for offset, data in [(-1, b"a"), (255, b"ab"), (0, b"")]:
        with pytest.raises(ValueError, match="EEPROM_RANGE_INVALID"):
            p.program(offset, data, deadline=1)
    with pytest.raises(TimeoutError, match="EEPROM_DEADLINE"):
        p.program(0, b"a", deadline=0.004)
    assert not f.calls


@pytest.mark.parametrize("values", [(512,16,1,0,0x50,5), (512,16,1,1,0x51,5),
                                    (256,7,1,0,0x50,5), (256,8,1,0,0x50,0)])
def test_invalid_geometry(values):
    with pytest.raises(ValueError, match="EEPROM_GEOMETRY_INVALID"):
        EepromGeometry(*values)


def test_uncertain_transfer_is_not_retried():
    calls = []
    def fail(messages):
        calls.append(messages)
        raise IicTransportError("IIC_TIMEOUT", uncertain=True)
    p = Eeprom24cProvider(EepromGeometry(256,8,1,0,0x50,5), fail, clock=lambda: 0)
    with pytest.raises(IicTransportError) as e:
        p.program(0, b"x" * 16, deadline=1)
    assert e.value.uncertain and len(calls) == 1


def test_verify_mismatch_and_short_read():
    p, f = setup(EepromGeometry(256,8,1,0,0x50,5))
    with pytest.raises(ValueError, match="EEPROM_VERIFY_MISMATCH"):
        p.verify(0, b"a", deadline=1)
    p.transfer = lambda messages: (b"", b"")
    with pytest.raises(RuntimeError, match="EEPROM_READ_RESPONSE_INVALID"):
        p.read(0, 1, deadline=1)


def test_exact_datasheet_profile_bundle_binding_plan_and_provider():
    """Offline real OPF identity/plan + simulated IIC, not a managed Site Job."""
    from pathlib import Path
    from plasma_opf import bundle_v3 as b
    from plasma_opf.profile_v2 import (
        build_execution_plan, profile_from_resource_set, installed_capabilities,
    )
    path = Path(__file__).resolve().parents[3] / "examples/opf-at24c02c-host-only-route.json"
    route = b.load_route(path)
    assert route.flash_profile is None
    summary = route.summary()
    assert summary["site_interface"] is None and summary["memory_size"] == 256
    assert summary["memory_base"] == 0 and "target_config" not in summary
    with pytest.raises(b.BundleBuildError, match="ROUTE_SITE_INTERFACE_UNSUPPORTED"):
        _ = route.site_interface
    image = bytes(range(256))
    bundle = b.build_user_image_bundle(route, image)
    resource, asset = b.identity_from_archive(bundle.archive)
    assert resource == b.resource_set_descriptor(route)
    assert b"openocd" not in b.canonical_json(resource).lower()
    assert "target_config" not in resource["constraints"]
    assert "flash_base" not in resource["constraints"]
    profile = profile_from_resource_set(resource)
    caps = installed_capabilities(route.provider_id, (
        {"id": "programming", "operations": ["program", "verify"],
         "segmented": False, "finalizations": ["NO_RESET"]},
        {"id": "read", "operations": ["read"], "segmented": False,
         "finalizations": ["NO_RESET"]},
    ))
    binding = b.job_image_binding(resource, asset, ppu_id="host-test", site_id=1,
                                  operation="programming", operations=["program", "verify"])
    plan = build_execution_plan(profile, caps, job_id="host-eeprom-test",
                                job_binding=binding, asset_set_sha256=bundle.archive_sha256)
    assert plan.data["provider_id"] == "eeprom-24c"
    assert plan.data["target_finalization"]["requested"] == "NO_RESET"
    p, fake = setup(EepromGeometry(**plan.data["provider_settings"]))
    for step in plan.data["steps"]:
        for op in step["operations"]:
            if op == "program":
                p.program(binding["range"]["address"], image, deadline=1)
            elif op == "verify":
                assert p.verify(binding["range"]["address"], image, deadline=1) == image
            else:
                pytest.fail("unexpected operation")
    assert fake.memory == image
    with pytest.raises(b.BundleBuildError, match="JOB_OPERATION_NOT_IN_PROFILE"):
        b.job_image_binding(resource, ppu_id="host-test", site_id=1,
                            operation="programming", operations=["erase"], address=0, length=256)
    # Unaligned partial images are legitimate for EEPROM, unlike Flash.
    partial = b.image_asset_descriptor(resource, b"xy", load_address=7)
    assert b.job_image_binding(resource, partial, ppu_id="host-test", site_id=1,
                               operation="programming", operations=["program"])["range"] == {
                                   "address": 7, "length": 2}
    altered = dict(resource, constraints=dict(resource["constraints"], memory_size=257))
    with pytest.raises(b.BundleBuildError, match="RESOURCE_NEUTRAL_PROFILE_MISMATCH"):
        b.parse_resource_set(altered)


@pytest.mark.parametrize("fault", [None, "receipt", "program-hash", "unknown", "release", "wrong-provider"])
def test_neutral_profile_c3_worker_reuses_job_guard_and_receipt(tmp_path, monkeypatch, fault):
    """Existing C-3 Core with an explicitly injected simulated EEPROM adapter."""
    import base64
    import hashlib
    import json
    import os
    from pathlib import Path
    import sys
    import time
    from plasma_opf import bundle_v3 as b

    root = Path(__file__).resolve().parents[3]
    monkeypatch.syspath_prepend(str(root / "scripts"))
    import ppu_site_worker as worker

    route = b.load_route(root / "examples/opf-at24c02c-host-only-route.json")
    doc = route.programming_profile
    image = bytes(range(256))
    digest = hashlib.sha256(image).hexdigest()
    job = "eeprom-host-job"
    image_root = tmp_path / "images"
    image_root.mkdir()
    (image_root / (job + ".bin")).write_bytes(image)

    from contextlib import contextmanager
    from ppu_site_adapter_iic import IicEepromAdapter, IicJobSession

    fake = FakeEeprom(EepromGeometry(**doc["provider"]["settings"]))
    clock_start = time.monotonic()

    @contextmanager
    def session_factory(site, confirm_image):
        assert site == 1
        confirm_image()
        assert (tmp_path / "seals" / "site1.sealed").is_file()
        def transfer(messages):
            if fault == "unknown":
                raise IicTransportError("IIC_TIMEOUT", uncertain=True)
            return fake.transfer(messages)
        session = IicJobSession(transfer)
        yield session
        session.release_verified = fault != "release"

    class Adapter(IicEepromAdapter):
        calls = 0

        def run(self, *args, **kwargs):
            self.calls += 1
            result = super().run(*args, **kwargs)
            if fault == "receipt":
                result["steps"]["verify"]["readback_sha256"] = "0" * 64
            if fault == "program-hash":
                result["steps"]["program"]["image_sha256"] = "0" * 64
            return result

    adapter = Adapter(driver_abi="host-only-iic:1", session_factory=session_factory,
                      identity=lambda: {"host_only": True},
                      startup_sealed_sites=lambda: set(),
                      clock=lambda: clock_start + fake.now, sleep=fake.sleep)
    # A separate legacy adapter remains the default; neutral jobs choose the
    # exact registered IIC binding without loading or using an OpenOCD engine.
    from ppu_site_worker_service import NotReadyAdapter, build
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    core, control, transport = build(run_dir, tmp_path, adapter=NotReadyAdapter("NO_OPENOCD"),
                                     provider_adapters=(adapter,), runtime_pid=os.getpid,
                                     lease_verifier=lambda j, kind: j == job,
                                     control_gid=os.getgid(), transport_gid=os.getgid())
    core.image_root = image_root

    def call(op, **fields):
        return core.handle({"protocol": worker.PROTOCOL, "op": op, **fields},
                           (os.getpid(), os.getuid(), os.getgid()), "control")

    wire = {"asset_set_sha256": "a" * 64, "provider_package": route.provider_id,
            "profile_package": route.profile_id, "descriptor_sha256": "b" * 64,
            "options_schema_sha256": "c" * 64, "options_sha256": "d" * 64,
            "operation": "programming", "operations": ["program", "verify"],
            "site_id": 1, "transport": "fpga", "driver_abi": "host-only-iic:1",
            "fpga_package": None, "max_image_bytes": 256}
    if fault == "wrong-provider":
        wire["driver_abi"] = "wrong:1"
    opened = call("open_job_session", job_id=job, sites=[1], max_runtime_s=10,
                  provider_route=wire, profile=doc, deadline_monotonic=time.monotonic() + 5)
    if fault == "wrong-provider":
        assert opened == {"ok": False, "error": "PROVIDER_ADAPTER_MISMATCH"}
        assert adapter.calls == 0
        return
    assert opened["ok"], opened
    assert call("status")["result"]["provider_adapters"][0]["provider_package"] == "eeprom-24c"
    sid = opened["result"]["session_id"]
    bound = call("bind_image", session_id=sid, image_sha256=digest,
                 image_size=len(image), load_address=0)
    assert bound["ok"] and "target_config" not in bound["result"]
    assert "erase_length" not in bound["result"]
    result = call("run", session_id=sid, site=1, operation="programming")
    assert adapter.calls == 1
    if fault is None:
        assert result["ok"] and result["result"]["result"] == "PASS"
        assert result["result"]["adapter"] == adapter.name
        assert result["result"]["steps"]["program"]["image_sha256"] == digest
    else:
        assert not result["ok"] and result["error"].startswith("OUTCOME_UNKNOWN_SITE_SEALED:")
    closed = call("close_session", session_id=sid)
    assert closed["ok"]
    assert closed["result"]["sealed_sites"] == ([] if fault is None else [1])



@pytest.mark.parametrize("requested_hz", [None, 400_000, 1_000_000])
def test_neutral_runtime_active_bundle_to_real_c3_socket(tmp_path, requested_hz):
    """Existing C-3 socket, binding and executor; only IIC hardware simulated."""
    import asyncio
    from contextlib import contextmanager
    import os
    from pathlib import Path
    import sys
    import tempfile
    import time
    from plasma_core.errors import PlasmaError
    from plasma_interfaces.site_worker_c3 import SiteWorkerControlClient
    from plasma_opf import bundle_v3 as b, profile_v2
    from .test_ofe1b_resource_reuse_job_image import stage_bundle

    if not sys.platform.startswith("linux"):
        pytest.skip("Linux SO_PEERCRED")
    root = Path(__file__).resolve().parents[3]
    import ppu_asset_set
    import ppu_site_worker as worker
    from ppu_site_worker_service import NotReadyAdapter
    from ppu_site_adapter_iic import IicEepromAdapter, IicJobSession
    from ppu_opf_site_session import execute_neutral_memory

    import json
    original = root / "examples/opf-at24c02c-host-only-route.json"
    route_doc = json.loads(original.read_text())
    settings = route_doc["profile"]["programming_profile"]["provider"]["settings"]
    geometry = EepromGeometry(**settings)
    if requested_hz is not None:
        settings["iic_clock_hz"] = requested_hz
    candidate = tmp_path / original.name
    candidate.write_text(json.dumps(route_doc))
    route = b.load_route(candidate)
    image = bytes(range(256))
    built = b.build_user_image_bundle(route, image)
    resource = b.resource_set_descriptor(route)
    fake = FakeEeprom(geometry)
    clock_start = time.monotonic()
    identity = {"status": "IMAGE", "image_id": "host-only",
                "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                "firmware_sha256": "a" * 64}

    @contextmanager
    def session(site, *, confirm_image, requested_hz=100_000):
        assert site == 1
        confirm_image()
        assert requested_hz == (route.programming_profile["provider"]["settings"].get("iic_clock_hz", 100_000))
        s = IicJobSession(fake.transfer)
        yield s
        s.release_verified = True

    adapter = IicEepromAdapter(driver_abi="host-only-iic:1", session_factory=session,
                               identity=lambda: identity, startup_sealed_sites=lambda: set(),
                               platform=route.target,
                               clock=lambda: clock_start + fake.now, sleep=fake.sleep)
    caps = profile_v2.installed_capabilities(route.provider_id, adapter.execution_procedures)
    with tempfile.TemporaryDirectory(prefix="ip3b-") as directory:
        folder = Path(directory)
        stage_bundle(folder, built)
        active = ppu_asset_set.read_active(folder)
        core = worker.SiteWorkerCore(NotReadyAdapter("NO_OPENOCD"),
                                    provider_adapters=(adapter,), runtime_pid=os.getpid,
                                    lease_verifier=lambda job, kind: job in ("eeprom-pv", "eeprom-read"),
                                    seal_dir=folder / "seals", image_root=folder / "images")
        server = worker.SiteWorkerServer(core, folder / "control.sock", role="control")
        server.start()
        client = SiteWorkerControlClient(server.socket_path)

        async def run_job(operation, job, data):
            asset = b.image_asset_descriptor(resource, data) if data else None
            binding = b.job_image_binding(resource, asset, ppu_id="host-test", site_id=1,
                                          operation=operation,
                                          operations=["program", "verify"] if data else None,
                                          address=None if data else 0, length=None if data else 256)
            echo = {**binding, "asset_set_sha256": built.archive_sha256, "generation": 1,
                    "job_binding_sha256": b.sha256_hex(b.canonical_json(binding)),
                    **profile_v2.managed_execution_identity(
                        resource, caps, job_id=job, job_binding=binding,
                        asset_set_sha256=built.archive_sha256, target_finalization="NO_RESET")}
            kwargs = dict(product_root=folder, active_asset_set=active, job_id=job, site_id=1,
                          target=route.icpn, operation=operation, image=data,
                          image_root=folder / "images", job_deadline_monotonic=time.monotonic()+10,
                          job_timeout_s=10)
            with pytest.raises(PlasmaError, match="NEUTRAL_EXECUTION_PLAN_MISMATCH"):
                await execute_neutral_memory(client, **kwargs,
                    job_binding={**echo, "execution_plan_sha256": "0" * 64})
            assert not client.call("status")["sessions"]
            return await execute_neutral_memory(client, **kwargs, job_binding=echo)

        try:
            result = asyncio.run(run_job("programming", "eeprom-pv", image))
            assert result["result"] == "PASS" and result["safe_off"]
            assert result["opf_provider_package"] == route.provider_id
            assert fake.memory == image
            read = asyncio.run(run_job("read", "eeprom-read", b""))
            assert read["data"] == image and read["safe_off"]
            assert not client.call("status")["sessions"]
            assert not list((folder / "seals").glob("*.sealed"))
            assert not list((folder / "images").glob("*.bin"))
        finally:
            server.close()


def test_manager_to_ppu_neutral_eeprom_receipt(tmp_path):
    """Real Manager plan/run/receipt, Gateway, SiteManager, Runtime and C-3.

    Reuse the established in-process REST/protocol fixture. Bootstrap
    observation and EEPROM electrical transport are synthetic; no hardware
    or deployment and no simulated OpenOCD process may execute a Job.
    """
    import asyncio
    import base64
    from contextlib import contextmanager
    import json
    from pathlib import Path
    import sys
    import time
    from plasma_opf import bundle_v3 as b
    from .test_c3_rest_flash_cycle import Stack, run, short_tmp
    from .test_bundle_programming_workflow import (
        ALIAS, TEST_BATCH, FakeCoordinator, FakeGateway, make, plan_run,
    )
    from ppu_site_adapter_iic import IicEepromAdapter, IicJobSession
    from ppu_site_worker_service import NotReadyAdapter

    if not sys.platform.startswith("linux"):
        pytest.skip("Linux C-3 contract")
    root = Path(__file__).resolve().parents[3]
    route_path = root / "examples/opf-at24c02c-host-only-route.json"
    route = b.load_route(route_path)
    image = bytes(range(256))
    built = b.build_user_image_bundle(route, image)
    routes_root = tmp_path / "routes"
    routes_root.mkdir()
    (routes_root / route_path.name).write_bytes(route_path.read_bytes())
    fake = FakeEeprom(EepromGeometry(**route.programming_profile["provider"]["settings"]))
    identity = {"status": "IMAGE", "image_id": "host-only-universal",
                "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                "firmware_sha256": "a" * 64}
    sessions = []

    @contextmanager
    def session(site, confirm_image):
        assert site == 2
        confirm_image()
        sessions.append(site)
        s = IicJobSession(fake.transfer)
        yield s
        s.release_verified = True

    async def scenario():
        clock_start = time.monotonic()
        adapter = IicEepromAdapter(
            driver_abi="host-only-iic:1", session_factory=session,
            identity=lambda: identity, startup_sealed_sites=lambda: set(),
            platform=route.target, clock=lambda: clock_start + fake.now, sleep=fake.sleep)
        with short_tmp() as directory:
            async with Stack(Path(directory), site_target=route.icpn,
                             adapter=NotReadyAdapter("NO_OPENOCD"),
                             provider_adapters=(adapter,),
                             bundle_options={"programming_bundle": built}) as stack:
                loop = asyncio.get_running_loop()
                active = stack.manager._resolve_active_resources()
                coord = FakeCoordinator(active_sha=active["asset_set_sha256"])

                class Relay(FakeGateway):
                    def relay(self, method, path, *, headers, body, timeout_s, max_response_bytes):
                        if method == "POST" and path == "/api/jobs":
                            self.posts.append(json.loads(body))
                        pending = asyncio.run_coroutine_threadsafe(
                            stack.api(method, path, json.loads(body) if body else None), loop)
                        status, payload = pending.result(timeout=20)
                        if isinstance(payload, bytes):
                            return status, {"Content-Type": "application/octet-stream"}, payload
                        return self._resp(status, payload)

                relay = Relay(image=image, coordinator=coord)
                workflow, _, _ = make(tmp_path, coordinator=coord, gateway=relay)
                workflow.routes_root = routes_root
                body = {"site_id": 2, "icpn": route.icpn, "operations": ["program", "verify"],
                        "image_base64": base64.b64encode(image).decode()}
                planned, result = await asyncio.to_thread(plan_run, workflow, body)
                assert result["outcome"] == "PASS", result
                assert planned["route"]["site_interface"] is None
                receipt = result["receipt"]
                assert receipt["safe_off"] is True
                assert receipt["expected_execution_plan_sha256"] == receipt["observed_execution_plan_sha256"]
                assert receipt["readback_sha256"] == b.sha256_hex(image)
                assert set(receipt["observed_steps"]) == {"program", "verify"}
                assert fake.memory == image and sessions == [2]
                assert len(relay.posts) == 1 and not stack.sim.argvs
                assert not stack.core._sessions
                await asyncio.to_thread(workflow.end_batch_resource, ALIAS, TEST_BATCH)
                assert not { "B1_create", "B2", "B3" } & set(coord.calls)

    run(scenario())


@pytest.mark.parametrize("bad", [0, 400_001, 3_400_000, True, "1000000"])
def test_iic_profile_refuses_invalid_rate_before_session(monkeypatch, bad):
    import json
    import threading
    import time
    from pathlib import Path
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "scripts"))
    from ppu_site_adapter_iic import IicEepromAdapter
    from ppu_site_worker import FlashRange, MemoryProfile, TransportDenied
    example = Path(__file__).resolve().parents[3] / "examples/opf-at24c02c-host-only-route.json"
    doc = json.loads(example.read_text())["profile"]["programming_profile"]
    doc["provider"]["settings"]["iic_clock_hz"] = bad
    profile = MemoryProfile("HOST-ONLY", 0, 256, ("read",), json.dumps(doc).encode())
    def forbidden(*args, **kwargs):
        pytest.fail("invalid clock reached hardware session factory")
    adapter = IicEepromAdapter(driver_abi="host-only-iic:1", session_factory=forbidden,
                               identity=lambda: {}, startup_sealed_sites=lambda: set())
    with pytest.raises(TransportDenied, match="IIC_CLOCK_RATE_UNSUPPORTED"):
        adapter.run(1, "read", deadline=time.monotonic()+1, cancel=threading.Event(),
                    flash_range=FlashRange(profile, "read", 0, 1))
