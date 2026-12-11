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


class TestNxpS32k146L1Admission(unittest.TestCase):
    def test_exact_identity_route_and_bounded_l2(self):
        packet = json.loads((RESEARCH / "nxp-s32k146-22-l1-source-review-v1.json").read_bytes())
        self.assertEqual(packet["source_commit"], PIN)
        self.assertEqual(packet["target_cfg"], "tcl/target/s32k.cfg")
        self.assertEqual(packet["helper"], "tcl/target/swj-dp.tcl")
        self.assertEqual(packet["driver"], "src/flash/nor/kinetis.c")
        data = packet["rows"]
        self.assertEqual(len(data), 22)
        expected = {r["icpn"]: r for r in data}
        self.assertEqual(len(expected), 22)
        self.assertEqual(len({r["nxp_12nc"] for r in data}), 22)
        catalog = get_default_device_catalog()
        by_icpn = {r.identifier: r for r in catalog.records if (r.vendor, r.family) == ("NXP", "S32K146")}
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
                self.assertEqual((e["sim_sdid_match"], e["sim_sdid_mask"]), ("0x14600000", "0xFFF00000"))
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
                self.assertEqual(q["registry_id"], "plasma-openocd-nxp-s32k146-5088-v1")
                self.assertEqual(set(q["operations"]), {"probe", "erase", "program", "read", "verify"})
                programming = q["programming"]
                geom = programming["flash_geometry"]
                self.assertEqual((geom["erase_unit_bytes"], geom["program_unit_bytes"]), (4096, 16))
                self.assertEqual((geom["main_flash_start"], geom["main_flash_size_bytes"]), ("0x00001000", 1020 * 1024))
                variante, = geom["variants"]
                self.assertEqual(variante["bank_mode"], "dual")
                sectors = variante["sectors"]
                self.assertEqual(len(sectors), 255)
                self.assertEqual(sectors[0]["logical_index"], 1)
                self.assertEqual((sectors[126]["address"], sectors[126]["bank"]), ("0x0007F000", 1))
                self.assertEqual((sectors[127]["address"], sectors[127]["bank"], sectors[127]["logical_index"]),
                                 ("0x00080000", 2, 0))
                self.assertEqual(sectors[-1]["address"], "0x000FF000")
                self.assertIn("reset-default 24 MHz", programming["blocked_operations"])
        for unknown in ("S32K146", "FS32K146HAT0MLHT_UNVERIFIED"):
            self.assertEqual(registry.describe("NXP", unknown)["identity_state"], "NOT_IDENTIFIED")

    def test_sim_sdid_package_field_matches_nxp_register_table(self):
        packet = json.loads((RESEARCH / "nxp-s32k146-22-l2-source-only-v1.json").read_bytes())
        expected = {"LQFP64": 0b0011, "LQFP100": 0b0100, "LQFP144": 0b0110, "LBGA100": 0b1000}
        for row in packet["rows"]:
            with self.subTest(icpn=row["icpn"]):
                self.assertEqual(row["revision"]["package_field"], expected[row["package"]])
                self.assertNotEqual(row["revision"]["package_field"], 0b0101)

    def test_source_lock_and_next_family_fail_closed(self):
        from unittest.mock import patch
        from catalog.qualification import programming_qualification as mod
        from plasma_web.device_catalog import DeviceCatalogIntegrityError

        reg = get_default_programming_qualification_registry()
        unrelated, *_ = [r for r in get_default_device_catalog().records
                         if (r.vendor, r.family) == ("NXP", "S32K148")]
        self.assertEqual(reg.describe("NXP", unrelated.identifier)["catalog_level"], 1)
        with patch.object(mod, "_S32K146_BLOB", "0" * 40):
            with self.assertRaisesRegex(DeviceCatalogIntegrityError, "S32K146 source lock drift"):
                mod._NxpS32k146SourceOnlyProvider(get_default_device_catalog(), ROOT)

    def test_manifest_hashes_the_published_exact_source(self):
        source = RESEARCH / "nxp-s32k146-22-commercial-l1-v1.csv"
        raw = source.read_bytes()
        manifest = json.loads((RESEARCH.parent / "production/icpn-v1-manifest.json").read_bytes())
        entry, = [s for s in manifest["sources"] if (s["manufacturer"], s["family"]) == ("NXP", "S32K146")]
        self.assertEqual(entry["row_count"], 22)
        self.assertEqual(entry["sha256"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(entry["git_blob_sha"], hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest())
        with source.open(newline="") as f:
            self.assertEqual(len(list(csv.DictReader(f))), 22)


if __name__ == "__main__":
    unittest.main()
