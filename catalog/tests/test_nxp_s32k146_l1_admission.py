"""Exact source-backed Catalog L1 only; not an OpenOCD execution test."""
import csv
import hashlib
import json
import unittest
from pathlib import Path

from plasma_web.device_catalog import get_default_device_catalog
from catalog.qualification.openocd_provider_registry import get_default_openocd_provider_registry
from catalog.qualification.programming_qualification import get_default_programming_qualification_registry

ROOT = Path(__file__).resolve().parents[2]
RESEARCH = ROOT / "data/device-catalog/research"
PIN = "5088db4c9154ca833c6d558381074b33672e127a"


class TestNxpS32k146L1Admission(unittest.TestCase):
    def test_exact_identity_route_and_l1_only(self):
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
        for key, r in by_icpn.items():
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
                self.assertEqual(q["catalog_level"], 1)
                self.assertTrue(q["selector_visible"])
                self.assertFalse(q["job_selectable"])
                self.assertFalse(q["execution_authorized"])
        for unknown in ("S32K146", "FS32K146HAT0MLHT_UNVERIFIED"):
            self.assertEqual(registry.describe("NXP", unknown)["identity_state"], "NOT_IDENTIFIED")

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
