"""Exact source-backed Catalog identity and bounded source-only L2; not an OpenOCD execution test."""
import csv
import hashlib
import json
import unittest
from pathlib import Path

from plasma_web.device_catalog import get_default_device_catalog
from catalog_admission_expectations import qualification_rows
from catalog.qualification.openocd_provider_registry import get_default_openocd_provider_registry
from catalog.qualification.programming_qualification import get_default_programming_qualification_registry

ROOT = Path(__file__).resolve().parents[2]
RESEARCH = ROOT / "data/device-catalog/research"
PIN = "5088db4c9154ca833c6d558381074b33672e127a"


class TestNxpS32k144L1Admission(unittest.TestCase):
    def test_exact_identity_route_and_bounded_l2(self):
        packet = json.loads((RESEARCH / "nxp-s32k144-26-l1-source-review-v1.json").read_bytes())
        self.assertEqual(packet["source_commit"], PIN)
        self.assertEqual(packet["target_cfg"], "tcl/target/s32k.cfg")
        self.assertEqual(packet["helper"], "tcl/target/swj-dp.tcl")
        self.assertEqual(packet["driver"], "src/flash/nor/kinetis.c")
        data = packet["rows"]
        self.assertEqual(len(data), 26)
        expected = {r["icpn"]: r for r in data}
        self.assertEqual(len(expected), 26)
        self.assertEqual(len({r["nxp_12nc"] for r in data}), 26)
        catalog = get_default_device_catalog()
        by_icpn = {r.identifier: r for r in catalog.records if (r.vendor, r.family) == ("NXP", "S32K144")}
        self.assertEqual(set(by_icpn), set(expected))
        registry = get_default_programming_qualification_registry()
        provider = get_default_openocd_provider_registry()
        for r in qualification_rows(by_icpn.values()):
            key = r.identifier
            with self.subTest(icpn=key):
                e = expected[key]
                self.assertEqual(r.base_device, e["base_device"])
                self.assertEqual(r.package, e["package"])
                self.assertEqual(int(r.pin_count), e["pin_count"])
                self.assertEqual(r.flash_size, f'{e["flash_kib"]} KiB')
                self.assertIn(e["nxp_12nc"], r.source_reference)
                self.assertIn(e["exact_material_url"], r.source_reference)
                self.assertEqual(e["sector_kib"], 4)
                self.assertEqual((e["sim_sdid_match"], e["sim_sdid_mask"]), ("0x14400000", "0xFFF00000"))
                self.assertTrue(all(PIN in loc for loc in e["source_driver_locations"]))
                self.assertEqual(r.target_config, packet["target_cfg"])
                route = provider.describe("NXP", key)
                self.assertTrue(route)
                self.assertEqual(route[0]["source_commit"], PIN)
                self.assertFalse(route[0]["executable"])
                q = registry.describe("NXP", key)
                self.assertEqual(q["catalog_level"], 2)
                self.assertTrue(q["selector_visible"])
                self.assertTrue(q["job_selectable"])
                self.assertFalse(q["execution_authorized"])
                self.assertFalse(q["physical_programming_qualified"] or q["installed_runtime_attested"])
                self.assertEqual(q["registry_id"], "plasma-openocd-nxp-s32k144-5088-v1")
                self.assertEqual(set(q["operations"]), {"probe", "erase", "program", "read", "verify"})
                programming = q["programming"]
                geom = programming["flash_geometry"]
                self.assertEqual((geom["erase_unit_bytes"], geom["program_unit_bytes"]), (4096, 16))
                self.assertEqual((geom["main_flash_start"], geom["main_flash_size_bytes"]), ("0x00001000", 508 * 1024))
                self.assertEqual(len(geom["variants"][0]["sectors"]), 127)
                self.assertEqual(geom["variants"][0]["sectors"][0]["logical_index"], 1)
                self.assertIn("reset-default 24 MHz", programming["blocked_operations"])
        for unknown in ("S32K144", "FS32K144HAT0MLFT_UNVERIFIED"):
            self.assertEqual(registry.describe("NXP", unknown)["identity_state"], "NOT_IDENTIFIED")

    def test_source_lock_and_next_family_fail_closed(self):
        from unittest.mock import patch
        from catalog.qualification import programming_qualification as mod
        from plasma_web.device_catalog import DeviceCatalogIntegrityError

        catalog = get_default_device_catalog()
        reg = get_default_programming_qualification_registry()
        provider = mod._NxpS32k144SourceOnlyProvider(catalog, ROOT)
        unrelated = [r for r in catalog.records
                     if (r.vendor, r.family) == ("NXP", "S32K146")]
        self.assertEqual(len(unrelated), 22)
        for row in unrelated:
            with self.subTest(icpn=row.identifier):
                self.assertIsNone(provider.lookup("NXP", row.identifier))
                self.assertEqual(provider.describe("NXP", row.identifier),
                                 {"software_state": "UNKNOWN", "reviewed": False})
                qualified = reg.describe("NXP", row.identifier)
                self.assertEqual(qualified["catalog_level"], 2)
                self.assertEqual(qualified["registry_id"],
                                 "plasma-openocd-nxp-s32k146-5088-v1")
                self.assertFalse(qualified["execution_authorized"])
        with patch.object(mod, "_S32K144_BLOB", "0" * 40):
            with self.assertRaisesRegex(DeviceCatalogIntegrityError, "S32K144 source lock drift"):
                mod._NxpS32k144SourceOnlyProvider(get_default_device_catalog(), ROOT)

    def test_manifest_hashes_the_published_exact_source(self):
        source = RESEARCH / "nxp-s32k144-26-commercial-l1-v1.csv"
        raw = source.read_bytes()
        manifest = json.loads((RESEARCH.parent / "production/icpn-v1-manifest.json").read_bytes())
        entry, = [s for s in manifest["sources"] if (s["manufacturer"], s["family"]) == ("NXP", "S32K144")]
        self.assertEqual(entry["row_count"], 26)
        self.assertEqual(entry["sha256"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(entry["git_blob_sha"], hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest())
        with source.open(newline="") as f:
            self.assertEqual(len(list(csv.DictReader(f))), 26)


if __name__ == "__main__":
    unittest.main()
