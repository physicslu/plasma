from __future__ import annotations

from catalog_admission_expectations import manifest_count

import unittest
import json
import shutil
import csv
from pathlib import Path

from plasma_web.device_catalog import (
    DeviceCatalog,
    DeviceCatalogIntegrityError,
    DeviceCatalogRecord,
)
from catalog.qualification.openocd_software_qualification import (
    get_default_openocd_software_qualification_registry,
)
from catalog.qualification.programming_qualification import (
    ProgrammingQualificationRegistry,
    get_default_programming_qualification_registry,
)
from catalog.qualification.stm32f0_qualification import (
    Stm32F0QualificationProvider, PACKET, LOCK, REMAINING_PACKET,
    REMAINING_LOCK, ENGINE, ARTIFACTS,
)
from plasma_web.device_catalog import get_default_device_catalog


class _FakeProvider:
    reviewed_exact_keys = (("ExampleVendor", "EXAMPLE123"),)

    def lookup(self, manufacturer: str, exact_icpn: str):
        if (manufacturer, exact_icpn) == self.reviewed_exact_keys[0]:
            return {"software_state": "SUPPORTED"}
        return None

    def describe(self, manufacturer: str, exact_icpn: str):
        assert self.lookup(manufacturer, exact_icpn) is not None
        return {
            "software_state": "SUPPORTED",
            "reviewed": True,
            "provider": {
                "provider_id": "fake",
                "version": "1",
                "source_commit": "0" * 40,
                "runtime_id": "fake-1",
                "target_config": "target/fake.cfg",
                "flash_driver": "fake",
            },
            "operations": {"program": {"state": "SUPPORTED", "scope": "main_flash"}},
            "programming": {"programming_profile_id": "fake-v1"},
            "installed_runtime_attested": False,
            "hardware_runtime_ready": False,
            "physical_programming_qualified": False,
        }


def _record(*, admitted: bool) -> DeviceCatalogRecord:
    return DeviceCatalogRecord(
        vendor="ExampleVendor",
        family="Example",
        subfamily=None,
        plasma_series="Example",
        identifier="EXAMPLE123",
        identifier_kind="manufacturer_part_number",
        cpu_architectures=(),
        target_config="target/fake.cfg",
        openocd_distribution="fake",
        mapping_status="mapped",
        validation_status="unknown",
        catalog_origin="test",
        production_admitted=admitted,
    )


class ProgrammingQualificationRegistryTests(unittest.TestCase):
    def test_provider_requires_identified_exact_icpn(self):
        catalog = DeviceCatalog((_record(admitted=False),))
        with self.assertRaisesRegex(
            DeviceCatalogIntegrityError,
            "Programming Qualification lacks IDENTIFIED exact ICPN prerequisite",
        ):
            ProgrammingQualificationRegistry(catalog, (_FakeProvider(),))

    def test_canonical_projection_separates_visibility_from_execution(self):
        catalog = DeviceCatalog((_record(admitted=True),))
        registry = ProgrammingQualificationRegistry(catalog, (_FakeProvider(),))
        result = registry.describe("ExampleVendor", "EXAMPLE123")
        self.assertEqual(result["identity_state"], "IDENTIFIED")
        self.assertEqual(result["catalog_level"], 2)
        self.assertEqual(result["catalog_level_state"], "PROGRAMMABLE")
        self.assertEqual(result["state"], "SUPPORTED")
        self.assertTrue(result["selector_visible"])
        self.assertTrue(result["job_selectable"])
        self.assertFalse(result["execution_authorized"])
        self.assertFalse(result["hardware_runtime_ready"])
        self.assertFalse(result["physical_programming_qualified"])

    def test_default_registries_are_process_cached(self):
        provider_first = get_default_openocd_software_qualification_registry()
        provider_second = get_default_openocd_software_qualification_registry()
        self.assertIsNotNone(provider_first)
        self.assertIs(provider_first, provider_second)

        registry_first = get_default_programming_qualification_registry()
        registry_second = get_default_programming_qualification_registry()
        self.assertIs(registry_first, registry_second)
        self.assertIs(registry_first.summary, registry_first.summary)

    def test_default_registry_preserves_st_77_and_adds_f4_l2_without_downgrading_l3(self):
        registry = get_default_programming_qualification_registry()
        self.assertEqual(registry.summary["reviewed_exact_icpns"], 2380)
        self.assertEqual(registry.summary["catalog_level_2_programmable_exact_icpns"], 2380)
        self.assertEqual(registry.summary["catalog_level_3_verified_exact_icpns"], 77)
        self.assertEqual(registry.summary["catalog_level_3_direct_hil_exact_icpns"], 1)
        self.assertEqual(registry.summary["catalog_level_3_family_ready_exact_icpns"], 76)
        self.assertEqual(registry.summary["catalog_level_counts"], {"0": 165, "1": manifest_count() - 165 - 2303 - 77, "2": 2303, "3": 77})

        blue_pill = registry.describe("STMicroelectronics", "STM32F103C8T6")
        self.assertEqual(blue_pill["catalog_level"], 3)
        self.assertEqual(blue_pill["catalog_level_state"], "PLASMA_VERIFIED")
        self.assertTrue(blue_pill["ppu_ready"])
        self.assertEqual(blue_pill["ppu_readiness_source"], "DIRECT_HIL")
        self.assertIsNone(blue_pill["family_ready"])
        self.assertFalse(blue_pill["socket_ready"])
        self.assertFalse(blue_pill["execution_authorized"])
        self.assertFalse(blue_pill["hardware_runtime_ready"])
        self.assertEqual(
            registry.summary["selector_visibility_rule"],
            "CATALOG_LEVEL_1_OR_HIGHER",
        )
        self.assertEqual(
            registry.summary["job_picker_rule"],
            "CATALOG_LEVEL_2_OR_HIGHER",
        )

        st = registry.describe("STMicroelectronics", "STM32F103ZCT6")
        self.assertEqual(st["identity_state"], "IDENTIFIED")
        self.assertEqual(st["catalog_level"], 3)
        self.assertEqual(st["catalog_level_state"], "PLASMA_VERIFIED")
        self.assertEqual(st["ppu_readiness_source"], "FAMILY_DERIVED")
        self.assertEqual(st["verified_configurations"], [])
        self.assertEqual(st["state"], "SUPPORTED")
        self.assertTrue(st["selector_visible"])
        self.assertEqual(st["provider"]["provider_id"], "plasma-openocd")
        self.assertFalse(st["execution_authorized"])

        packaged = registry.describe("STMicroelectronics", "STM32F103RCY6TR")
        self.assertEqual(packaged["catalog_level"], 3)
        self.assertEqual(packaged["ppu_readiness_source"], "FAMILY_DERIVED")
        self.assertEqual(packaged["state"], "SUPPORTED")
        self.assertTrue(packaged["job_selectable"])
        self.assertEqual(packaged["programming"]["flash_geometry"]["main_flash_size_bytes"], 256 * 1024)
        self.assertFalse(packaged["execution_authorized"])

        routed = registry.describe("STMicroelectronics", "STM32F407VGT6")
        self.assertEqual(routed["identity_state"], "IDENTIFIED")
        self.assertEqual(routed["catalog_level"], 2)
        self.assertEqual(routed["catalog_level_state"], "PROGRAMMABLE")
        self.assertEqual(routed["state"], "SUPPORTED")
        self.assertTrue(routed["selector_visible"])
        self.assertTrue(routed["job_selectable"])
        self.assertIsNotNone(routed["provider"])

        h5_candidate = registry.describe("STMicroelectronics", "STM32H503CBT6")
        self.assertEqual(h5_candidate["identity_state"], "IDENTIFIED")
        self.assertEqual(h5_candidate["catalog_level"], 1)
        self.assertEqual(h5_candidate["catalog_level_state"], "PROGRAMMING_CANDIDATE")
        self.assertEqual(h5_candidate["state"], "CANDIDATE")
        self.assertEqual(h5_candidate["route_evidence"], "backend_candidate_registry")
        self.assertTrue(h5_candidate["selector_visible"])
        self.assertFalse(h5_candidate["job_selectable"])

        nxp = registry.describe("NXP", "MCXA132VFM")
        self.assertEqual(nxp["identity_state"], "IDENTIFIED")
        self.assertEqual(nxp["catalog_level"], 1)
        self.assertEqual(nxp["catalog_level_state"], "PROGRAMMING_CANDIDATE")
        self.assertEqual(nxp["state"], "CANDIDATE")
        self.assertTrue(nxp["selector_visible"])
        self.assertFalse(nxp["job_selectable"])
        self.assertIsNone(nxp["provider"])
        self.assertFalse(nxp["execution_authorized"])


if __name__ == "__main__":
    unittest.main()


def test_stm32f0_source_lock_and_exact_route_fail_closed(tmp_path: Path) -> None:
    """A forged packet or changed profile cannot silently extend F0 L2."""
    import pytest

    root = Path(__file__).resolve().parents[2]
    lock = json.loads((root / LOCK).read_text())
    remaining_lock = json.loads((root / REMAINING_LOCK).read_text())
    for rel in (PACKET, LOCK, REMAINING_PACKET, REMAINING_LOCK,
                "release/openocd-qualification/stm32f0-l1-inventory-20261201.json",
                ENGINE, ARTIFACTS, *lock["profiles"], *remaining_lock["profiles"]):
        dst = tmp_path / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / rel, dst)
    catalog = get_default_device_catalog()
    Stm32F0QualificationProvider(catalog, tmp_path)
    packet_path = tmp_path / PACKET
    packet = json.loads(packet_path.read_text())
    packet["records"][0]["swdio_pin"] = 99
    packet_path.write_text(json.dumps(packet))
    with pytest.raises(DeviceCatalogIntegrityError, match="packet bytes mismatch"):
        Stm32F0QualificationProvider(catalog, tmp_path)
    shutil.copy2(root / PACKET, packet_path)
    profile_path = tmp_path / next(iter(lock["profiles"]))
    profile_path.write_bytes(profile_path.read_bytes() + b" ")
    with pytest.raises(DeviceCatalogIntegrityError, match="profile bytes mismatch"):
        Stm32F0QualificationProvider(catalog, tmp_path)
    import hashlib
    shutil.copy2(root / next(iter(lock["profiles"])), profile_path)
    profile = json.loads(profile_path.read_text())
    profile["data"]["flash_size_read_fail_closed"] = False
    profile_path.write_text(json.dumps(profile))
    modified_lock = json.loads((tmp_path / LOCK).read_text())
    rel = next(iter(lock["profiles"]))
    modified_lock["profiles"][rel] = hashlib.sha256(profile_path.read_bytes()).hexdigest()
    (tmp_path / LOCK).write_text(json.dumps(modified_lock))
    with pytest.raises(DeviceCatalogIntegrityError, match="device ID/profile/geometry mismatch"):
        Stm32F0QualificationProvider(catalog, tmp_path)
    shutil.copy2(root / LOCK, tmp_path / LOCK)
    shutil.copy2(root / rel, profile_path)
    new_packet_path = tmp_path / REMAINING_PACKET
    new_packet = json.loads(new_packet_path.read_text())
    new_packet["records"][0]["swdio_pin"] = 99
    new_packet_path.write_text(json.dumps(new_packet))
    with pytest.raises(DeviceCatalogIntegrityError, match="remaining packet/source lock drift"):
        Stm32F0QualificationProvider(catalog, tmp_path)
    shutil.copy2(root / REMAINING_PACKET, new_packet_path)
    new_profile = tmp_path / next(path for path in remaining_lock["profiles"]
                                  if "/programming/" in path)
    profile = json.loads(new_profile.read_text())
    profile["data"]["electrical"]["npor_hold_low_until_vdd_stable"] = False
    new_profile.write_text(json.dumps(profile))
    with pytest.raises(DeviceCatalogIntegrityError, match="remaining profile bytes mismatch"):
        Stm32F0QualificationProvider(catalog, tmp_path)


def test_stm32f0_inventory_reconciles_every_canonical_exact_icpn() -> None:
    root = Path(__file__).resolve().parents[2]
    inventory = json.loads((root / "release/openocd-qualification/stm32f0-l1-inventory-20261201.json").read_text())
    catalog = list(csv.DictReader((root / inventory["source_catalog_path"]).open()))
    keys = {row["icpn"] for row in catalog}
    groups = inventory["groups"]
    grouped = [icpn for group in groups for icpn in group["exact_icpns"]]
    assert len(keys) == len(grouped) == 263
    assert set(grouped) == keys
    qualified = {icpn for group in groups for icpn in group["qualified_l2"]}
    retained = {icpn for group in groups for icpn in group["retained_l1"]}
    assert qualified.isdisjoint(retained) and qualified | retained == keys
    registry = get_default_programming_qualification_registry()
    assert all(registry.describe("STMicroelectronics", icpn)["catalog_level"] == 2
               for icpn in qualified)
    new_packet = json.loads((root / REMAINING_PACKET).read_text())
    promoted = {entry["icpn"] for entry in new_packet["records"]}
    blocked = {entry["icpn"] for entry in new_packet["blocked_candidates"]}
    assert promoted | blocked == retained and promoted.isdisjoint(blocked)
    assert all(registry.describe("STMicroelectronics", icpn)["catalog_level"] == 2
               for icpn in promoted)
    assert all(registry.describe("STMicroelectronics", icpn)["catalog_level"] == 1
               for icpn in blocked)
    assert inventory["after"] == {"L1": len(retained), "L2": len(qualified), "L3": 0}
    assert len(next(p for p in registry._providers
                    if isinstance(p, Stm32F0QualificationProvider)).reviewed_exact_keys) == 262
    for entry in new_packet["records"]:
        q = registry.describe("STMicroelectronics", entry["icpn"])
        electrical = q["programming"]["electrical"]
        if entry["icpn"][6:9] in {"038", "048", "058", "078", "098"}:
            assert electrical["vdd_programming_v"] == {"min": 1.656, "max": 1.944}
            assert electrical["npor_hold_low_until_vdd_stable"] is True
        else:
            assert electrical["vdd_programming_v"] == {"min": 2.4, "max": 3.6}
        assert electrical["swd_probe_level_must_match_supply"] is True
        assert electrical["swd_io_supply_v"] == (
            {"min": 1.65, "max": 3.6} if electrical["swd_io_supply"] == "VDDIO2"
            else electrical["vdd_programming_v"])


def test_stm32g0_four_batches_exact_source_qualification_and_negative_admission() -> None:
    from collections import Counter
    from plasma_web.catalog_product_projection import project_product_qualification
    from catalog.qualification.stm32g0_qualification import Stm32G0QualificationProvider

    root = Path(__file__).resolve().parents[2]
    packet = json.loads((root / "release/openocd-qualification/"
                         "plasma-openocd-5088-stm32g0-20261202-v1.json").read_text())
    catalog = get_default_device_catalog()
    provider = Stm32G0QualificationProvider(catalog, root)
    registry = get_default_programming_qualification_registry()
    qualified = {r["icpn"] for r in packet["records"]}
    blocked = {r["icpn"] for r in packet["blocked_candidates"]}
    assert len(qualified) == 308 and len(blocked) == 98 and not qualified & blocked
    assert Counter(r["batch"] for r in packet["records"]) == {
        "G0-B1": 102, "G0-B2": 62, "G0-B3": 87, "G0-B4": 57}
    assert Counter(r["batch"] for r in packet["blocked_candidates"]) == {"G0-B4": 98}
    assert set(provider.reviewed_exact_keys) == {("STMicroelectronics", x) for x in qualified}
    for icpn in qualified:
        q = registry.describe("STMicroelectronics", icpn)
        record = catalog.resolve("STMicroelectronics", icpn)
        assert project_product_qualification(record, q)["programming"] == q["programming"]
        assert q["catalog_level"] == 2 and q["state"] == "SUPPORTED"
        assert q["job_selectable"] and not q["execution_authorized"]
        assert all(q["operations"][name]["state"] == "SUPPORTED"
                   for name in ("probe", "erase", "program", "read", "verify"))
        assert q["programming"]["flash_geometry"]["program_unit_bytes"] == 8
    for icpn in blocked:
        q = registry.describe("STMicroelectronics", icpn)
        assert q["catalog_level"] == 1 and not q["job_selectable"]
        assert provider.lookup("STMicroelectronics", icpn) is None
    for icpn in ("STM32G0B1", "STM32G0B1CB", "STM32G0B1CBT6-NONEXISTENT"):
        assert registry.describe("STMicroelectronics", icpn)["catalog_level"] not in (2, 3)
    assert registry.summary["catalog_level_counts"] == {"0": 165, "1": manifest_count() - 165 - 2303 - 77,
                                                          "2": 2303, "3": 77}


def test_stm32f4_387_exact_sector_and_admission() -> None:
    from collections import Counter
    from plasma_web.catalog_product_projection import project_product_qualification
    from catalog.qualification.stm32f4_qualification import Stm32F4QualificationProvider

    root = Path(__file__).resolve().parents[2]
    packet = json.loads((root / "release/openocd-qualification/"
                         "plasma-openocd-5088-stm32f4-20261202-v1.json").read_text())
    catalog = get_default_device_catalog()
    provider = Stm32F4QualificationProvider(catalog, root)
    registry = get_default_programming_qualification_registry()
    assert len(provider.reviewed_exact_keys) == 387
    assert Counter(r["batch"] for r in packet["records"]) == {
        "F4-B1": 119, "F4-B2": 95, "F4-B3": 39, "F4-B4": 134}
    assert not packet["blocked_candidates"]
    for entry in packet["records"]:
        icpn = entry["icpn"]
        record = catalog.resolve("STMicroelectronics", icpn)
        q = registry.describe("STMicroelectronics", icpn)
        assert q["catalog_level"] == 2 and q["state"] == "SUPPORTED"
        assert q["job_selectable"] and not q["execution_authorized"]
        projected = project_product_qualification(record, q)["programming"]
        assert projected["programming_profile_id"] == q["programming"]["programming_profile_id"]
        assert projected["memory_geometry_profile_id"] == q["programming"]["memory_geometry_profile_id"]
        assert not q["physical_programming_qualified"]
        assert all(q["operations"][op]["state"] == "SUPPORTED"
                   for op in ("probe", "erase", "program", "read", "verify"))
        geometry = q["programming"]["flash_geometry"]
        assert geometry["erase_unit"] == "sector" and "page_count" not in geometry
        for variant in geometry["variants"]:
            if entry["device_class"] in ("f42x43x", "f469479"):
                assert variant["db1m"] == (1 if entry["flash_size_bytes"] == 1048576
                                               and variant["bank_mode"] == "dual" else
                                               0 if entry["flash_size_bytes"] <= 1048576 else None)
            else:
                assert variant["db1m"] is None
            address = 0x08000000
            for index, sector in enumerate(variant["sectors"]):
                assert int(sector["address"], 0) == address
                assert sector["logical_index"] == index
                assert sector["flash_cr_snb_bits"] == sector["hardware_sector_encoding"] << 3
                address += sector["size_bytes"]
            assert address == 0x08000000 + entry["flash_size_bytes"]
        if entry["device_class"] in ("f42x43x", "f469479") and entry["flash_size_bytes"] == 1048576:
            assert {v["bank_mode"] for v in geometry["variants"]} == {"single", "dual"}
        else:
            assert len(geometry["variants"]) == 1
    f413 = next(r for r in packet["records"] if r["flash_size_bytes"] == 1536 * 1024)
    sectors = registry.describe("STMicroelectronics", f413["icpn"])["programming"]["flash_geometry"]["variants"][0]["sectors"]
    assert len(sectors) == 16 and sectors[14]["protection_bit"] == sectors[15]["protection_bit"] == 14
    for icpn in ("STM32F412", "STM32F412ZG", "STM32F412ZGT6-NONEXISTENT"):
        assert registry.describe("STMicroelectronics", icpn)["catalog_level"] not in (2, 3)


def test_stm32f4_packet_profile_and_pin_lock_fail_closed(tmp_path: Path) -> None:
    import hashlib
    import pytest
    from catalog.qualification.stm32f4_qualification import (
        Stm32F4QualificationProvider, PACKET as F4_PACKET, LOCK as F4_LOCK,
        CATALOG as F4_CATALOG, MANIFEST as F4_MANIFEST,
        ENGINE as F4_ENGINE, ARTIFACTS as F4_ARTIFACTS,
    )

    root = Path(__file__).resolve().parents[2]
    lock = json.loads((root / F4_LOCK).read_text())
    for rel in (F4_PACKET, F4_LOCK, F4_CATALOG, F4_MANIFEST,
                F4_ENGINE, F4_ARTIFACTS, *lock["profiles"]):
        dest = tmp_path / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / rel, dest)
    catalog = get_default_device_catalog()
    Stm32F4QualificationProvider(catalog, tmp_path)
    path = tmp_path / F4_PACKET
    packet = json.loads(path.read_text())
    packet["records"][0]["swdio_pin"] = "999"
    path.write_text(json.dumps(packet))
    with pytest.raises(DeviceCatalogIntegrityError, match="qualification packet hash"):
        Stm32F4QualificationProvider(catalog, tmp_path)
    lock["qualification_packet"]["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    (tmp_path / F4_LOCK).write_text(json.dumps(lock))
    with pytest.raises(DeviceCatalogIntegrityError, match="exact identity/route/geometry/doc drift"):
        Stm32F4QualificationProvider(catalog, tmp_path)
    for field, value in (("device_id", "0x000"), ("flash_size_bytes", 999999)):
        bad = json.loads((root / F4_PACKET).read_text())
        bad["records"][0][field] = value
        path.write_text(json.dumps(bad))
        lock["qualification_packet"]["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        (tmp_path / F4_LOCK).write_text(json.dumps(lock))
        with pytest.raises(DeviceCatalogIntegrityError, match="exact identity/route/geometry/doc drift"):
            Stm32F4QualificationProvider(catalog, tmp_path)
    shutil.copy2(root / F4_PACKET, path)
    lock["qualification_packet"]["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    (tmp_path / F4_LOCK).write_text(json.dumps(lock))
    profile = tmp_path / next(p for p in lock["profiles"] if "/memory-geometry/" in p)
    profile.write_bytes(profile.read_bytes() + b" ")
    with pytest.raises(DeviceCatalogIntegrityError, match="profile hash"):
        Stm32F4QualificationProvider(catalog, tmp_path)
    shutil.copy2(root / profile.relative_to(tmp_path), profile)
    programming = tmp_path / next(p for p in lock["profiles"] if "f42x43x-flash" in p)
    bad_profile = json.loads(programming.read_text())
    bad_profile["data"]["allowed_bank_modes"] = ["single"]
    programming.write_text(json.dumps(bad_profile))
    lock["profiles"][str(programming.relative_to(tmp_path))] = hashlib.sha256(programming.read_bytes()).hexdigest()
    (tmp_path / F4_LOCK).write_text(json.dumps(lock))
    with pytest.raises(DeviceCatalogIntegrityError, match="programming class"):
        Stm32F4QualificationProvider(catalog, tmp_path)


def test_stm32g0_packet_profile_and_official_source_lock_fail_closed(tmp_path: Path) -> None:
    import pytest
    from catalog.qualification.stm32g0_qualification import (
        Stm32G0QualificationProvider, PACKET, LOCK, CATALOG, MANIFEST,
        DEVICE_BASIC, ENGINE, ARTIFACTS,
    )
    import shutil

    root = Path(__file__).resolve().parents[2]
    lock = json.loads((root / LOCK).read_text())
    for rel in (PACKET, LOCK, CATALOG, MANIFEST, DEVICE_BASIC, ENGINE,
                ARTIFACTS, *lock["profiles"]):
        dest = tmp_path / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / rel, dest)
    catalog = get_default_device_catalog()
    Stm32G0QualificationProvider(catalog, tmp_path)
    path = tmp_path / PACKET
    original = path.read_bytes()
    packet = json.loads(original)
    packet["records"][0]["swdio_pin"] = 999
    path.write_text(json.dumps(packet))
    with pytest.raises(DeviceCatalogIntegrityError, match="packet bytes mismatch"):
        Stm32G0QualificationProvider(catalog, tmp_path)
    import hashlib
    forged_lock = json.loads((tmp_path / LOCK).read_text())
    forged_lock["qualification_packet"]["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    (tmp_path / LOCK).write_text(json.dumps(forged_lock))
    with pytest.raises(DeviceCatalogIntegrityError, match="exact identity/route/geometry drift"):
        Stm32G0QualificationProvider(catalog, tmp_path)
    shutil.copy2(root / LOCK, tmp_path / LOCK)
    path.write_bytes(original)
    profile_path = tmp_path / next(p for p in lock["profiles"] if "/programming/" in p)
    profile_path.write_bytes(profile_path.read_bytes() + b" ")
    with pytest.raises(DeviceCatalogIntegrityError, match="profile bytes mismatch"):
        Stm32G0QualificationProvider(catalog, tmp_path)
    shutil.copy2(root / profile_path.relative_to(tmp_path), profile_path)
    lock_path = tmp_path / LOCK
    mutated = json.loads(lock_path.read_text())
    mutated["official_document_sha256"]["RM0444"] = "0" * 64
    lock_path.write_text(json.dumps(mutated))
    with pytest.raises(DeviceCatalogIntegrityError, match="official evidence drift"):
        Stm32G0QualificationProvider(catalog, tmp_path)

def _data_f2_provider(catalog, root):
    from catalog.qualification.data_qualification import load_qualification_family
    return load_qualification_family(
        catalog, root, "STMicroelectronics", "STM32F2", "stmicroelectronics/stm32f2.json")


def _copy_f2_inputs(root, target):
    from catalog.qualification.data_qualification import ARTIFACTS, CATALOG_MANIFEST, DIRECTORY, ENGINE
    rel = DIRECTORY / "stmicroelectronics/stm32f2.json"
    rules = json.loads((root / rel).read_text())
    packet, lock, source = (rules[key] for key in ("packet", "lock", "catalog"))
    profiles = json.loads((root / lock).read_text())["profiles"]
    for name in (rel, packet, lock, source, CATALOG_MANIFEST, ENGINE, ARTIFACTS, *profiles):
        dest = target / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / name, dest)
    return packet, lock, source


def test_stm32f2_105_exact_single_bank_and_product_projection() -> None:
    from collections import Counter
    from plasma_web.catalog_product_projection import project_product_qualification
    from catalog.qualification.data_qualification import DIRECTORY

    root = Path(__file__).resolve().parents[2]
    rules = json.loads((root / DIRECTORY / "stmicroelectronics/stm32f2.json").read_text())
    packet = json.loads((root / rules["packet"]).read_text())
    catalog = get_default_device_catalog()
    provider = _data_f2_provider(catalog, root)
    registry = get_default_programming_qualification_registry()
    assert len(provider.reviewed_exact_keys) == 105
    assert Counter(r["flash_size_bytes"] // 1024 for r in packet["records"]) == {
        128: 5, 256: 20, 512: 31, 768: 11, 1024: 38}
    for entry in packet["records"]:
        record = catalog.resolve("STMicroelectronics", entry["icpn"])
        q = registry.describe(record.vendor, record.identifier)
        assert q["catalog_level"] == 2 and q["state"] == "SUPPORTED"
        assert q["job_selectable"] and not q["execution_authorized"]
        assert not q["ppu_ready"] and not q["socket_ready"]
        assert project_product_qualification(record, q)["programming"] == q["programming"]
        geometry = q["programming"]["flash_geometry"]
        assert geometry["main_flash_size_bytes"] == entry["flash_size_bytes"]
        assert len(geometry["variants"]) == 1
        variant = geometry["variants"][0]
        assert variant["bank_mode"] == "single" and variant["db1m"] is None
        sectors = variant["sectors"]
        assert len(sectors) == {128: 5, 256: 6, 512: 8, 768: 10, 1024: 12}[entry["flash_size_bytes"] // 1024]
        address = 0x08000000
        for index, sector in enumerate(sectors):
            assert sector["bank"] == 1 and sector["logical_index"] == index
            assert int(sector["address"], 0) == address
            assert sector["hardware_sector_encoding"] == sector["protection_bit"] == index
            assert sector["flash_cr_snb_bits"] == index << 3
            address += sector["size_bytes"]
        assert address == 0x08000000 + entry["flash_size_bytes"]
    for icpn in ("STM32F205", "STM32F205RB", "STM32F205RBT6-NONEXISTENT"):
        assert registry.describe("STMicroelectronics", icpn)["catalog_level"] not in (2, 3)


def test_stm32f2_packet_and_official_source_lock_fail_closed(tmp_path: Path) -> None:
    import hashlib
    import pytest
    root = Path(__file__).resolve().parents[2]
    packet_path, lock_path, _ = _copy_f2_inputs(root, tmp_path)
    lock = json.loads((root / lock_path).read_text())
    catalog = get_default_device_catalog()
    _data_f2_provider(catalog, tmp_path)
    path = tmp_path / packet_path
    for field, value in (("swdio_pin", "999"), ("device_id", "0x000"),
                         ("flash_size_bytes", 999999)):
        bad = json.loads((root / packet_path).read_text())
        bad["records"][0][field] = value
        path.write_text(json.dumps(bad))
        lock["qualification_packet"]["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        (tmp_path / lock_path).write_text(json.dumps(lock))
        with pytest.raises(DeviceCatalogIntegrityError, match="exact identity/route/geometry/doc drift"):
            _data_f2_provider(catalog, tmp_path)
    bad = json.loads((root / packet_path).read_text())
    bad["official_documents"]["pm0059"]["pdf_sha256"] = "0" * 64
    path.write_text(json.dumps(bad))
    lock["qualification_packet"]["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    lock["official_document_sha256"]["pm0059"] = "0" * 64
    (tmp_path / lock_path).write_text(json.dumps(lock))
    with pytest.raises(DeviceCatalogIntegrityError, match="official document hash lock"):
        _data_f2_provider(catalog, tmp_path)


def test_dq_data_only_family_and_exact_admission(tmp_path: Path) -> None:
    """Isolated fixture restores existing reviewed data; never admits a new Product row."""
    import csv
    import hashlib
    import pytest
    from catalog.qualification.data_qualification import (
        CATALOG_MANIFEST, DIRECTORY, MANIFEST, load_qualification_providers,
    )
    from plasma_web.device_catalog import DeviceCatalog, DeviceCatalogIntegrityError

    root = Path(__file__).resolve().parents[2]
    packet_rel, lock_rel, source_rel = _copy_f2_inputs(root, tmp_path)
    rules_rel = DIRECTORY / "stmicroelectronics/stm32f2.json"
    index_rel = MANIFEST
    index_entry = next(entry for entry in json.loads((root / index_rel).read_text())["families"]
                       if entry["family"] == "STM32F2")

    def write(path, value):
        (tmp_path / path).write_text(json.dumps(value), encoding="utf-8")

    # The real Catalog loader sees only this Family in the isolated fixture.
    manifest = json.loads((tmp_path / CATALOG_MANIFEST).read_text())
    own = next(row for row in manifest["sources"] if row["family"] == "STM32F2")
    manifest["sources"] = [own]
    write(CATALOG_MANIFEST, manifest)
    current = DeviceCatalog.from_manifest(tmp_path / CATALOG_MANIFEST)
    write(index_rel, {"schema_version": 1, "families": []})
    assert load_qualification_providers(current, tmp_path) == ()
    write(index_rel, {"schema_version": 1, "families": [index_entry]})
    (full,) = load_qualification_providers(current, tmp_path)
    assert len(full.reviewed_exact_keys) == 105

    packet = json.loads((tmp_path / packet_rel).read_text())
    omitted = packet["records"].pop()
    part = ("STMicroelectronics", omitted["icpn"])
    with (tmp_path / source_rel).open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        columns = reader.fieldnames
        rows = [row for row in reader if row["icpn"] != part[1]]
    with (tmp_path / source_rel).open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)
    raw = (tmp_path / source_rel).read_bytes()
    own.update(row_count=len(rows), sha256=hashlib.sha256(raw).hexdigest(),
               git_blob_sha=hashlib.sha1(f"blob {len(raw)}\0".encode() + raw,
                                         usedforsecurity=False).hexdigest())
    write(CATALOG_MANIFEST, manifest)
    packet["canonical_catalog_sha256"] = own["sha256"]
    write(packet_rel, packet)
    lock = json.loads((tmp_path / lock_rel).read_text())
    lock["qualification_packet"]["sha256"] = hashlib.sha256((tmp_path / packet_rel).read_bytes()).hexdigest()
    write(lock_rel, lock)
    rules = json.loads((tmp_path / rules_rel).read_text())
    rules["batch_sizes"][omitted["batch"]] -= 1
    write(rules_rel, rules)
    reduced = DeviceCatalog.from_manifest(tmp_path / CATALOG_MANIFEST)
    (without,) = load_qualification_providers(reduced, tmp_path)
    assert set(full.reviewed_exact_keys) - set(without.reviewed_exact_keys) == {part}
    assert without.lookup(*part) is None
    assert all(full.describe(*key) == without.describe(*key) for key in without.reviewed_exact_keys)
    assert full.describe(*part)["software_state"] == "SUPPORTED"

    write(index_rel, {"schema_version": 1, "families": [index_entry, index_entry]})
    with pytest.raises(DeviceCatalogIntegrityError, match="duplicate qualification family"):
        load_qualification_providers(reduced, tmp_path)


def test_stm32f3_reviewed_cohorts_exact_admission() -> None:
    from catalog.qualification.stm32f3_qualification import Stm32F3QualificationProvider, PACKET
    root = Path(__file__).resolve().parents[2]
    catalog = get_default_device_catalog()
    provider = Stm32F3QualificationProvider(root, catalog)
    registry = get_default_programming_qualification_registry()
    records = json.loads((root / PACKET).read_text())["records"]
    assert len(provider.reviewed_exact_keys) == 192
    for record in records:
        key = record["icpn"]
        reviewed = (record["cohort"] in {"STM32F301", "STM32F302_low", "STM32F302_mid", "STM32F303_mid", "STM32F373", "STM32F303_low", "STM32F303_high", "STM32F302_high", "STM32F328", "STM32F358", "STM32F398", "STM32F318", "STM32F378", "STM32F334"})
        result = registry.describe("STMicroelectronics", key)
        assert result["catalog_level"] == (2 if reviewed else 1)
        assert result["job_selectable"] == reviewed
        assert not result["execution_authorized"]
        assert not result["physical_programming_qualified"]
        if reviewed:
            assert result["programming"]["flash_geometry"]["main_flash_size_bytes"] == record["flash_size_bytes"]
            assert result["programming"]["flash_geometry"]["erase_unit_bytes"] == 2048
        else:
            assert provider.lookup("STMicroelectronics", key) is None


def test_stm32f7_published_exact_source_only_result() -> None:
    from catalog.qualification.stm32f7_qualification import PACKET
    from software.python.tests.product_catalog_fixture import product_qualification

    # Production source applicability belongs to the verified Publisher.
    # Check the result against the independently enumerated exact cohort here;
    # keep the raw byte-lock rejection cases in the staging tests.
    root = Path(__file__).resolve().parents[2]
    records = json.loads((root / PACKET).read_text())["records"]
    assert len({entry["icpn"] for entry in records}) == len(records) == 173
    for entry in records:
        proof = product_qualification("STMicroelectronics", entry["icpn"])
        assert proof["catalog_level"] == 2 and proof["job_selectable"]
        assert not proof["execution_authorized"] and not proof["physical_programming_qualified"]
        geometry = proof["programming"]["flash_geometry"]
        assert geometry["main_flash_size_bytes"] == entry["flash_size_bytes"]
        if entry["batch"] == "F7-B3" and entry["flash_size_bytes"] == 1024 * 1024:
            assert [v["ndbank"] for v in geometry["variants"]] == [1]

def test_stm32l4_bounded_exact_dispositions_and_product_projection(tmp_path):
    import pytest
    from plasma_web.catalog_product_projection import project_product_qualification
    from catalog.qualification.programming_qualification import (
        _Stm32L4QualificationProvider, _L4_PACKET, _L4_CATALOG, _L4_ENGINE, _L4_ARTIFACTS,
    )
    root = Path(__file__).resolve().parents[2]
    packet = json.loads((root / _L4_PACKET).read_text())
    catalog = get_default_device_catalog()
    provider = _Stm32L4QualificationProvider(catalog, root)
    registry = get_default_programming_qualification_registry()
    assert len(provider.reviewed_exact_keys) == 196
    for e in packet["records"]:
        icpn = e["icpn"]
        q = registry.describe("STMicroelectronics", icpn)
        ok = e["catalog_promotion_authorized"]
        assert q["catalog_level"] == (2 if ok else 1)
        assert q["job_selectable"] is ok
        assert not q["execution_authorized"] and not q["physical_programming_qualified"]
        assert not q["installed_runtime_attested"] and not q["hardware_runtime_ready"]
        assert not q["ppu_ready"] and not q["socket_ready"]
        if ok:
            p = q["programming"]
            g = p["flash_geometry"]
            assert g["erase_unit_bytes"] == 2048 and g["program_unit_bytes"] == 8
            assert g["main_flash_size_bytes"] == int(e["flash_size"].split()[0]) * 1024
            assert "target_sram_loader" in p["blocked_operations"]
            assert any("WORKAREASIZE=0" in x for x in p["backend_constraints"])
            assert project_product_qualification(catalog.resolve("STMicroelectronics", icpn), q)["programming"] == p
        else:
            assert e["l2_review_reasons"] and provider.lookup("STMicroelectronics", icpn) is None
    assert provider.lookup("STMicroelectronics", "STM32L412") is None
    assert provider.lookup("Other vendor", packet["records"][0]["icpn"]) is None
    for rel in (_L4_PACKET, _L4_CATALOG, _L4_ENGINE, _L4_ARTIFACTS, *packet["reviewed_profiles"]):
        dest = tmp_path / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / rel, dest)
    _Stm32L4QualificationProvider(catalog, tmp_path)
    f = tmp_path / _L4_PACKET
    original = f.read_bytes()
    tampered = json.loads(original)
    tampered["records"][0]["reviewed_rev_ids"].append("0x2001")
    f.write_text(json.dumps(tampered))
    with pytest.raises(DeviceCatalogIntegrityError, match="source lock drift"):
        _Stm32L4QualificationProvider(catalog, tmp_path)
    f.write_bytes(original)
    prof = tmp_path / next(iter(packet["reviewed_profiles"]))
    prof.write_bytes(prof.read_bytes() + b" ")
    with pytest.raises(DeviceCatalogIntegrityError, match="source lock drift"):
        _Stm32L4QualificationProvider(catalog, tmp_path)


def test_stm32h7_normal_operation_exact_boundary():
    from catalog.qualification.programming_qualification import _H7_AUDIT, _H7_B2
    root = Path(__file__).resolve().parents[2]
    audit = json.loads((root / _H7_AUDIT).read_text())
    original = {x["icpn"] for x in audit["normal_operation_qualification_20261209"]["records"]}
    b2 = json.loads((root / _H7_B2).read_text())["normal_operation_qualification"]
    additional = {x["icpn"] for x in b2["records"]}
    assert len(original) == 17 and len(additional) == 34 and not original & additional
    reviewed = original | additional
    registry = get_default_programming_qualification_registry()
    import csv
    with (root / audit["catalog"]["path"]).open() as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 205 and len(reviewed) == 51
    for row in rows:
        q = registry.describe("STMicroelectronics", row["icpn"])
        ok = row["icpn"] in reviewed
        assert q["catalog_level"] == (2 if ok else 1)
        assert q["job_selectable"] is ok
        assert not q["execution_authorized"] and not q["physical_programming_qualified"]
        assert not q["installed_runtime_attested"] and not q["hardware_runtime_ready"]
        if ok:
            g = q["programming"]["flash_geometry"]
            assert g["erase_unit_bytes"] == 131072 and g["program_unit_bytes"] == 32
            assert g["main_flash_size_bytes"] == int(row["flash_size"].split()[0]) * 1024
            variants = g["variants"]
            assert len(variants) == 1 and variants[0]["bank_mode"] == "single"
            sectors = variants[0]["sectors"]
            assert len(sectors) == g["main_flash_size_bytes"] // 131072
            for i, sector in enumerate(sectors):
                assert sector == {"address": f"0x{0x08000000 + i * 131072:08X}",
                                  "size_bytes": 131072, "bank": 1, "logical_index": i,
                                  "hardware_sector_encoding": i, "flash_cr_snb_bits": i << 8,
                                  "protection_bit": i}
            assert "target_sram_loader" in q["programming"]["blocked_operations"]
            if row["icpn"] in additional:
                assert q["programming"]["programming_profile_id"] == b2["profile_id"]
                assert all(c in q["programming"]["backend_constraints"] for c in b2["additional_constraints"])
            else:
                assert q["programming"]["programming_profile_id"] == "stm32h7-483-direct-x64-v1"
                assert not any(c in q["programming"]["backend_constraints"] for c in b2["additional_constraints"])


def test_catalog_qualification_family_isolation(tmp_path: Path) -> None:
    """An unrelated manifest update must not invalidate a reviewed provider."""
    import pytest
    from catalog.qualification.stm32f4_qualification import Stm32F4QualificationProvider
    from catalog.qualification.stm32g0_qualification import Stm32G0QualificationProvider
    from catalog.qualification import stm32f4_qualification as f4
    from catalog.qualification import stm32g0_qualification as g0
    root = Path(__file__).resolve().parents[2]
    catalog = get_default_device_catalog()
    for mod, cls, family in ((None, _data_f2_provider, "STM32F2"),
                             (f4, Stm32F4QualificationProvider, "STM32F4"),
                             (g0, Stm32G0QualificationProvider, "STM32G0")):
        target = tmp_path / family
        from catalog.qualification.data_qualification import CATALOG_MANIFEST
        if mod is None:
            _copy_f2_inputs(root, target)
        else:
            lock = json.loads((root / mod.LOCK).read_text())
            files = (mod.PACKET, mod.LOCK, mod.CATALOG, mod.MANIFEST,
                     mod.ENGINE, mod.ARTIFACTS, *lock["profiles"])
            if hasattr(mod, "DEVICE_BASIC"):
                files += (mod.DEVICE_BASIC,)
            for rel in files:
                dest = target / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(root / rel, dest)
        before = cls(catalog, target)
        manifest_path = target / CATALOG_MANIFEST
        manifest = json.loads(manifest_path.read_text())
        own = next(s for s in manifest["sources"] if s["family"] == family)
        other = next(s for s in manifest["sources"] if s["manufacturer"] == "NXP")
        # Simulate an unrelated admitted source changing. Global validation is
        # exercised separately by DeviceCatalog.from_manifest, not bypassed.
        other["row_count"] += 1
        other["sha256"] = "a" * 64
        other["git_blob_sha"] = "b" * 40
        manifest_path.write_text(json.dumps(manifest))
        after = cls(catalog, target)
        assert before.reviewed_exact_keys == after.reviewed_exact_keys
        for key in before.reviewed_exact_keys:
            assert before.describe(*key) == after.describe(*key)
        original = dict(own)
        for field, value in (("sha256", "0" * 64), ("git_blob_sha", "0" * 40),
                             ("row_count", own["row_count"] + 1), ("path", "../other.csv")):
            own[field] = value
            manifest_path.write_text(json.dumps(manifest))
            with pytest.raises(DeviceCatalogIntegrityError, match="qualification family source drift"):
                cls(catalog, target)
            own.update(original)
        manifest["sources"].append(dict(own))
        manifest_path.write_text(json.dumps(manifest))
        with pytest.raises(DeviceCatalogIntegrityError, match="ambiguous family source"):
            cls(catalog, target)
        manifest["sources"].pop()
        manifest["sources"].remove(own)
        manifest_path.write_text(json.dumps(manifest))
        with pytest.raises(DeviceCatalogIntegrityError, match="missing or ambiguous family source"):
            cls(catalog, target)


def test_stm32h7_b2_source_lock_tamper(tmp_path: Path) -> None:
    import pytest
    from catalog.qualification.programming_qualification import (
        _Stm32H7QualificationProvider, _H7_AUDIT, _H7_B2, _H7_CATALOG, _L4_ENGINE, _L4_ARTIFACTS,
    )
    from plasma_web.device_catalog import DeviceCatalogIntegrityError
    root = Path(__file__).resolve().parents[2]
    for rel in (_H7_AUDIT, _H7_B2, _H7_CATALOG, _L4_ENGINE, _L4_ARTIFACTS):
        dest = tmp_path / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / rel, dest)
    catalog = get_default_device_catalog()
    provider = _Stm32H7QualificationProvider(catalog, tmp_path)
    assert len(provider.reviewed_exact_keys) == 51
    packet = tmp_path / _H7_B2
    packet.write_bytes(packet.read_bytes() + b" ")
    with pytest.raises(DeviceCatalogIntegrityError, match="STM32H7 source lock drift"):
        _Stm32H7QualificationProvider(catalog, tmp_path)
