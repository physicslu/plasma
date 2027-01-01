"""L3 host-only regression: independent PPU/Site and Socket routes.

Synthetic records exercise schema/derivation only; they are not physical HIL.
The production default is separately authenticated against preserved receipts.
"""
from __future__ import annotations

from catalog_admission_expectations import accepted_level_counts

import hashlib
import json
from copy import deepcopy
from pathlib import Path

import pytest

from plasma_web.device_catalog import DeviceCatalog, DeviceCatalogIntegrityError, DeviceCatalogRecord
from catalog.qualification.physical_compatibility import (
    PhysicalCompatibilityRegistry,
    get_default_physical_compatibility_registry,
)
from catalog.qualification.family_ready import FamilyReadyRegistry, get_default_family_ready_registry
from catalog.qualification.programming_qualification import (
    ProgrammingQualificationRegistry,
)
from plasma_web.device_catalog import get_default_device_catalog


class _FakeProvider:
    reviewed_exact_keys = (("ExampleVendor", "EXAMPLE123"),)

    def __init__(self, state: str = "SUPPORTED") -> None:
        self.state = state

    def lookup(self, manufacturer: str, icpn: str):
        return {"software_state": self.state} if (manufacturer, icpn) in self.reviewed_exact_keys else None

    def describe(self, manufacturer: str, icpn: str):
        return {
            "software_state": self.state,
            "reviewed": True,
            "provider": {"provider_id": "fake", "version": "1"},
            "operations": {},
            "programming": None,
        }


def _fake_catalog() -> DeviceCatalog:
    return DeviceCatalog((DeviceCatalogRecord(
        vendor="ExampleVendor", family="Example", subfamily=None, plasma_series="Example",
        identifier="EXAMPLE123", identifier_kind="manufacturer_part_number",
        cpu_architectures=(), target_config="target/fake.cfg", openocd_distribution="fake",
        mapping_status="mapped", validation_status="unknown", catalog_origin="test",
        production_admitted=True, package="LQFP", pin_count="48",
    ),))


def _synthetic(kind: str) -> dict:
    # The only physical receipt used by the released L3 record is real; these
    # modified identities are never loaded into the production registry.
    real = get_default_physical_compatibility_registry().verified_for(
        "STMicroelectronics", "STM32F103C8T6"
    )[0]
    record = deepcopy(real)
    record["configuration_id"] = f"synthetic-{kind.lower()}-v1"
    record["identity"]["manufacturer"] = "ExampleVendor"
    record["identity"]["icpn"] = "EXAMPLE123"
    record["engine"]["provider_id"] = "fake"
    record["engine"]["provider_version"] = "1"
    record["verification_type"] = kind
    # Synthetic references: a record after the first one must name its FPGA
    # evidence and its own receipt.
    record["provenance"].update(fpga_state="synthetic/fpga-state.json", fpga_state_sha256="0" * 64)
    record["evidence"] = [{"path": f"synthetic/{kind}.json",
                           "sha256": hashlib.sha256(kind.encode()).hexdigest()}]
    if kind == "SOCKET_ADAPTER":
        record["connection_mode"] = "SOCKET_ADAPTER"
        record["socket"] = {"model": "synthetic-test-fixture", "revision": "test-v1"}
    return record


@pytest.mark.parametrize("kinds,ppu,socket", [
    (("PPU_SITE",), True, False),
    (("SOCKET_ADAPTER",), False, True),
    (("PPU_SITE", "SOCKET_ADAPTER"), True, True),
])
def test_l3_routes_independently_promote_exact_icpn_once(kinds, ppu, socket):
    physical = PhysicalCompatibilityRegistry([_synthetic(kind) for kind in kinds])
    registry = ProgrammingQualificationRegistry(
        _fake_catalog(), (_FakeProvider(),), physical_compatibility=physical,
    )
    record = registry.describe("ExampleVendor", "EXAMPLE123")
    assert record["state"] == "SUPPORTED"
    assert record["catalog_level"] == 3
    assert record["catalog_level_state"] == "PLASMA_VERIFIED"
    assert record["ppu_ready"] is ppu
    assert record["socket_ready"] is socket
    assert len(record["verified_configurations"]) == len(kinds)
    assert registry.summary["catalog_level_counts"]["3"] == 1
    assert registry.summary["catalog_level_counts"]["2"] == 0
    assert record["execution_authorized"] is False


def test_l3_cannot_promote_without_supported_l2_or_admitted_identity():
    physical = PhysicalCompatibilityRegistry([_synthetic("PPU_SITE")])
    with pytest.raises(DeviceCatalogIntegrityError, match="requires SUPPORTED L2 provider"):
        ProgrammingQualificationRegistry(
            _fake_catalog(), (_FakeProvider("BLOCKED"),), physical_compatibility=physical,
        )
    with pytest.raises(DeviceCatalogIntegrityError, match="lacks admitted exact ICPN"):
        ProgrammingQualificationRegistry(
            DeviceCatalog(()), (), physical_compatibility=physical,
        )


def test_direct_wire_never_claims_unbuilt_socket():
    record = _synthetic("PPU_SITE")
    record["socket"] = {"model": "unbuilt", "revision": "v0"}
    with pytest.raises(DeviceCatalogIntegrityError, match="must not claim a Socket"):
        PhysicalCompatibilityRegistry([record])


def test_independent_voltage_current_measurement_and_harness_revision_are_optional():
    record = deepcopy(get_default_physical_compatibility_registry().verified_for(
        "STMicroelectronics", "STM32F103C8T6"
    )[0])
    record.pop("electrical_measurement")
    record.pop("physical_wiring_revision")
    physical = PhysicalCompatibilityRegistry(
        [record], root=Path(__file__).resolve().parents[2],
    )
    assert physical.verified_for("STMicroelectronics", "STM32F103C8T6")[0]["result"] == "PASSED"

    synthetic = _synthetic("PPU_SITE")
    synthetic.pop("electrical_measurement")
    synthetic.pop("physical_wiring_revision")
    registry = ProgrammingQualificationRegistry(
        _fake_catalog(), (_FakeProvider(),),
        physical_compatibility=PhysicalCompatibilityRegistry([synthetic]),
    )
    assert registry.describe("ExampleVendor", "EXAMPLE123")["catalog_level"] == 3


def test_socket_fixture_requires_model_and_revision():
    record = _synthetic("SOCKET_ADAPTER")
    record["socket"]["revision"] = ""
    with pytest.raises(DeviceCatalogIntegrityError, match="versioned fixture"):
        PhysicalCompatibilityRegistry([record])


def test_direct_wire_physical_receipt_cannot_be_relabelled_socket_ready():
    record = deepcopy(get_default_physical_compatibility_registry().verified_for(
        "STMicroelectronics", "STM32F103C8T6"
    )[0])
    record["verification_type"] = "SOCKET_ADAPTER"
    record["connection_mode"] = "SOCKET_ADAPTER"
    record["socket"] = {"model": "hypothetical-unbuilt-socket", "revision": "test-v1"}
    with pytest.raises(DeviceCatalogIntegrityError, match="Socket fixture identity"):
        PhysicalCompatibilityRegistry([record], root=Path(__file__).resolve().parents[2])


# Append only: a new combination adds an ID at the end, the ones before never change.
BLUE_PILL_L3 = [
    "st-stm32f103c8t6-z2-site2-direct-swd-unified-20261130-v2",
    "st-stm32f103c8t6-z2-site1-direct-swd-wait-fix-20261230",
    "st-stm32f103c8t6-z2-site2-direct-swd-wait-fix-20261230",
]


def test_default_l3_receipts_are_hashed_and_replay_checked():
    physical = get_default_physical_compatibility_registry()
    records = physical.verified_for("STMicroelectronics", "STM32F103C8T6")
    assert [r["configuration_id"] for r in records] == BLUE_PILL_L3
    record = records[0]
    assert record["verification_type"] == "PPU_SITE"
    assert record["connection_mode"] == "DIRECT_WIRE"
    assert record["socket"] is None
    assert record["ppu_site"]["site_id"] == 2
    assert record["electrical_measurement"] == "NOT_TESTED"
    assert record["physical_wiring_revision"] == "NOT_RECORDED"
    assert len(record["evidence"]) == 1
    # ADR-0011: the L3 configuration is bound to the Unified engine it ran on.
    assert record["engine"]["provider_id"] == "plasma-openocd"
    assert record["engine"]["engine_id"] == "0.12.0+dev-5088db4c9154-34adfdc96611923b"

    repo = Path(__file__).resolve().parents[2]
    damaged = deepcopy(record)
    damaged["evidence"][0]["sha256"] = "0" * 64
    with pytest.raises(DeviceCatalogIntegrityError, match="evidence SHA256 mismatch"):
        PhysicalCompatibilityRegistry([damaged], root=repo)

    for field, value in (("device_id", "ppu-device-incorrect"),):
        wrong = deepcopy(record)
        wrong["ppu_site"][field] = value
        with pytest.raises(DeviceCatalogIntegrityError, match="engine selection/runtime/device"):
            PhysicalCompatibilityRegistry([wrong], root=repo)
    for field in ("openocd_binary_sha256", "engine_id", "runtime_sha"):
        wrong = deepcopy(record)
        wrong["engine"][field] = "0" * 40
        with pytest.raises(DeviceCatalogIntegrityError, match="engine selection/runtime/device"):
            PhysicalCompatibilityRegistry([wrong], root=repo)
    wrong = deepcopy(record)
    wrong["engine"]["target_config"] = "target/stm32f4x.cfg"
    with pytest.raises(DeviceCatalogIntegrityError, match="receipt identity, readback"):
        PhysicalCompatibilityRegistry([wrong], root=repo)


def test_l3_rejects_readback_or_safe_off_spoof_even_with_matching_digest(tmp_path):
    repo = Path(__file__).resolve().parents[2]
    record = deepcopy(get_default_physical_compatibility_registry().verified_for(
        "STMicroelectronics", "STM32F103C8T6"
    )[0])
    source = repo / record["evidence"][0]["path"]
    selection = json.loads((repo / record["provenance"]["engine_selection"]).read_text())
    for rel in (record["provenance"]["engine_selection"], record["provenance"]["batch"],
                selection["extracted_from"]["path"]):
        copy_to = tmp_path / rel
        copy_to.parent.mkdir(parents=True, exist_ok=True)
        copy_to.write_bytes((repo / rel).read_bytes())
    for mutate in (lambda r: r.update(safe_off=False),
                   lambda r: r.update(safe_off_state="UNVERIFIED"),
                   lambda r: r.update(readback_sha256="0" * 64),
                   lambda r: r.update(attempts=2)):
        payload = json.loads(source.read_text(encoding="utf-8"))
        mutate(payload["receipt"])
        destination = tmp_path / "docs" / "evidence" / "modified.json"
        destination.parent.mkdir(parents=True, exist_ok=True)
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        destination.write_bytes(raw)
        spoofed = deepcopy(record)
        spoofed["evidence"] = [{"path": "docs/evidence/modified.json",
                                "sha256": hashlib.sha256(raw).hexdigest()}]
        with pytest.raises(DeviceCatalogIntegrityError, match="receipt identity, readback"):
            PhysicalCompatibilityRegistry([spoofed], root=tmp_path)


def _family_groups() -> list[dict]:
    root = Path(__file__).resolve().parents[2]
    payload = json.loads((root / "release/physical-compatibility/l3-family-ready-v2.json")
                         .read_text(encoding="utf-8"))
    assert payload["schema"] == "plasma.catalog.l3-family-ready.v1"
    return payload["family_groups"]


def _real_family_registry(groups: list[dict]) -> ProgrammingQualificationRegistry:
    from catalog.catalog_engineering_repository import _accepted_identity_digest, _read_accepted_results
    from plasma_web.device_catalog import default_catalog_manifest_path

    catalog = get_default_device_catalog()
    physical = get_default_physical_compatibility_registry()
    family = FamilyReadyRegistry(groups, root=Path(__file__).resolve().parents[2])
    approved = _read_accepted_results(default_catalog_manifest_path(), catalog)
    exacts = {}
    for key in family.exact_keys | physical.exact_keys:
        entry = approved.get(key)
        if entry is None:
            continue
        record = catalog.resolve(*key)
        _, _, identity, proof, qualification = entry
        if record is not None and qualification["catalog_level"] >= 2:
            assert identity == _accepted_identity_digest(record)
            assert proof["data"] and proof["binding"] == qualification["registry_id"]
            assert qualification["execution_authorized"] is False
            exacts[(record.vendor, record.identifier)] = {
                **qualification, "software_state": qualification["state"],
            }

    class ReviewedSoftware:
        reviewed_exact_keys = tuple(exacts)

        def lookup(self, manufacturer, icpn):
            return exacts.get((manufacturer, icpn))

        def describe(self, manufacturer, icpn):
            return exacts[(manufacturer, icpn)]

    scoped = DeviceCatalog(
        (record for key in family.exact_keys | physical.exact_keys
         if (record := catalog.resolve(*key)) is not None),
        status="production",
    )
    return ProgrammingQualificationRegistry(scoped, (ReviewedSoftware(),),
                                            physical_compatibility=physical, family_ready=family)


def test_l3_exact_family_allowlist_77_once_and_separate_hil_from_inference():
    from software.python.tests.product_catalog_fixture import product_level_counts, product_qualification
    families = get_default_family_ready_registry()
    assert len(families.exact_keys) == 76
    assert product_level_counts() == accepted_level_counts()
    assert product_level_counts()["3"] == 1 + len(families.exact_keys)

    blue_pill = product_qualification("STMicroelectronics", "STM32F103C8T6")
    assert blue_pill["ppu_readiness_source"] == "DIRECT_HIL"
    assert blue_pill["family_ready"] is None
    assert [c["configuration_id"] for c in blue_pill["verified_configurations"]] == BLUE_PILL_L3
    assert blue_pill["socket_ready"] is False

    for vendor, icpn in families.exact_keys:
        qualification = product_qualification("STMicroelectronics", icpn.upper())
        assert qualification["state"] == "SUPPORTED"
        assert qualification["catalog_level"] == 3
        assert qualification["ppu_ready"] and not qualification["socket_ready"]
        assert qualification["ppu_readiness_source"] == "FAMILY_DERIVED"
        assert qualification["verified_configurations"] == []
        assert qualification["family_ready"]["evidence_origin"] == "FAMILY_DERIVED"
        assert qualification["execution_authorized"] is False
        assert qualification["hardware_runtime_ready"] is False
        assert qualification["family_ready"]["provider"]["target_config"] == "tcl/target/stm32f1x.cfg"
        assert (qualification["family_ready"]["erase_unit_bytes"]
                == qualification["programming"]["flash_geometry"]["erase_unit_bytes"])

    assert product_qualification("STMicroelectronics", "STM32F103C8T6TR")["family_ready"]["erase_unit_bytes"] == 1024
    assert product_qualification("STMicroelectronics", "STM32F103ZCT6")["family_ready"]["erase_unit_bytes"] == 2048
    unknown = product_qualification("STMicroelectronics", "STM32F103RBH6R")
    assert unknown["catalog_level"] == 1
    assert not unknown["ppu_ready"]
    assert unknown["family_ready"] is None


def test_family_ready_fails_closed_on_unreviewed_exact_icpn_and_wrong_geometry():
    groups = _family_groups()
    groups[0]["profiles"][0]["exact_icpns"].append("STM32F103RBH6R")
    with pytest.raises(DeviceCatalogIntegrityError, match="requires one reviewed L2 Provider"):
        _real_family_registry(groups)

    groups = _family_groups()
    groups[0]["profiles"][0]["erase_unit_bytes"] = 2048
    with pytest.raises(DeviceCatalogIntegrityError, match="Flash geometry or OpenOCD source lock drift"):
        _real_family_registry(groups)

    groups = _family_groups()
    groups[0]["profiles"][0]["exact_icpns"].append("STM32F103NOTREAL")
    with pytest.raises(DeviceCatalogIntegrityError, match="lacks admitted exact ICPN"):
        _real_family_registry(groups)


def test_family_ready_requires_guide_source_lock_and_true_direct_hil_anchor():
    groups = _family_groups()
    groups[0]["guide"]["source_lock_sha256"] = "0" * 64
    with pytest.raises(DeviceCatalogIntegrityError, match="source lock drift"):
        _real_family_registry(groups)

    groups = _family_groups()
    groups[0]["anchor_configuration_id"] = "fake-no-physical-hil"
    with pytest.raises(DeviceCatalogIntegrityError, match="anchor lacks a unique direct PPU HIL PASS"):
        _real_family_registry(groups)

    groups = _family_groups()
    groups[0]["profiles"][0]["exact_icpns"].append("STM32F103C8T6")
    with pytest.raises(DeviceCatalogIntegrityError, match="no fake/duplicate direct HIL"):
        _real_family_registry(groups)
