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
