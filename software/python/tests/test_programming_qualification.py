from __future__ import annotations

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
from plasma_web.openocd_software_qualification import (
    get_default_openocd_software_qualification_registry,
)
from plasma_web.programming_qualification import (
    ProgrammingQualificationRegistry,
    get_default_programming_qualification_registry,
)
from plasma_web.stm32f0_qualification import (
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

    def test_default_registry_preserves_st_77_and_adds_12_l2_without_downgrading_l3(self):
        registry = get_default_programming_qualification_registry()
        self.assertEqual(registry.summary["reviewed_exact_icpns"], 845)
        self.assertEqual(registry.summary["catalog_level_2_programmable_exact_icpns"], 844)
        self.assertEqual(registry.summary["catalog_level_3_verified_exact_icpns"], 77)
        self.assertEqual(registry.summary["catalog_level_3_direct_hil_exact_icpns"], 1)
        self.assertEqual(registry.summary["catalog_level_3_family_ready_exact_icpns"], 76)
        self.assertEqual(registry.summary["catalog_level_counts"], {"0": 204, "1": 4837, "2": 767, "3": 77})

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
        self.assertEqual(routed["catalog_level"], 1)
        self.assertEqual(routed["catalog_level_state"], "PROGRAMMING_CANDIDATE")
        self.assertEqual(routed["state"], "UNKNOWN")
        self.assertTrue(routed["selector_visible"])
        self.assertFalse(routed["job_selectable"])
        self.assertIsNone(routed["provider"])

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

    root = Path(__file__).resolve().parents[3]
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
    root = Path(__file__).resolve().parents[3]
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
    from plasma_web.stm32g0_qualification import Stm32G0QualificationProvider

    root = Path(__file__).resolve().parents[3]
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
    assert registry.summary["catalog_level_counts"] == {"0": 204, "1": 4837,
                                                          "2": 767, "3": 77}


def test_stm32g0_packet_profile_and_official_source_lock_fail_closed(tmp_path: Path) -> None:
    import pytest
    from plasma_web.stm32g0_qualification import (
        Stm32G0QualificationProvider, PACKET, LOCK, CATALOG, MANIFEST,
        DEVICE_BASIC, ENGINE, ARTIFACTS,
    )
    import shutil

    root = Path(__file__).resolve().parents[3]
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
