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


class TestNxpLpc11uxxL1Admission(unittest.TestCase):
    def test_exact_identity_route_and_l1_only(self):
        packet = json.loads((RESEARCH / "nxp-lpc11uxx-22-l1-source-review-v1.json").read_bytes())
        self.assertEqual(packet["source_commit"], PIN)
        self.assertEqual(packet["target_cfg"], "tcl/target/lpc11xx.cfg")
        self.assertEqual(packet["helper"], "tcl/target/lpc1xxx.cfg")
        self.assertEqual(packet["transport_helper"], "tcl/target/swj-dp.tcl")
        self.assertEqual(packet["driver"], "src/flash/nor/lpc2000.c")
        data = packet["rows"]
        self.assertEqual(len(data), 22)
        expected = {r["icpn"]: r for r in data}
        self.assertEqual(len(expected), 22)
        self.assertEqual(len({r["nxp_12nc"] for r in data}), 22)
        catalog = get_default_device_catalog()
        by_icpn = {r.identifier: r for r in catalog.records if r.vendor == "NXP" and r.family in {"LPC11UXX", "LPC11U2X"} and r.identifier != "LPC11U24FHI33/301Y"}
        self.assertEqual(set(by_icpn), set(expected))
        registry = get_default_programming_qualification_registry()
        provider = get_default_openocd_provider_registry()
        for key, r in by_icpn.items():
            with self.subTest(icpn=key):
                e = expected[key]
                self.assertEqual(r.family, e["family"])
                self.assertEqual(r.base_device, e["base_device"])
                self.assertEqual(r.package, e["package"])
                self.assertEqual(int(r.pin_count), e["pin_count"])
                self.assertEqual(r.flash_size, f'{e["flash_kib"]} KiB')
                self.assertIn(e["nxp_12nc"], r.source_reference)
                self.assertIn(e["exact_material_url"], r.source_reference)
                self.assertEqual(e["sector_kib"], 4)
                self.assertTrue(e["part_ids"] and all(len(i) == 10 for i in e["part_ids"]))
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
        for unknown in ("LPC11UXX", "LPC11U24FBD48/301,UNVERIFIED"):
            self.assertEqual(registry.describe("NXP", unknown)["identity_state"], "NOT_IDENTIFIED")

    def test_manifest_hashes_the_published_exact_source(self):
        manifest = json.loads((RESEARCH.parent / "production/icpn-v1-manifest.json").read_bytes())
        for family, name, count in (
            ("LPC11UXX", "nxp-lpc11uxx-16-commercial-l1-v1.csv", 16),
            ("LPC11U2X", "nxp-lpc11u2x-7-commercial-l1-v1.csv", 7),
        ):
            source = RESEARCH / name
            raw = source.read_bytes()
            entry, = [s for s in manifest["sources"] if s["path"] == "../research/" + name]
            self.assertEqual((entry["manufacturer"], entry["family"], entry["row_count"]), ("NXP",family,count))
            self.assertEqual(entry["sha256"], hashlib.sha256(raw).hexdigest())
            self.assertEqual(entry["git_blob_sha"], hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest())
            with source.open(newline="") as f:
                self.assertEqual(len(list(csv.DictReader(f))), count)
            if family == "LPC11U2X":
                historical = (RESEARCH / "nxp-lpc11u24-1-commercial-l1-v1.csv").read_bytes()
                self.assertTrue(raw.startswith(historical))


if __name__ == "__main__":
    unittest.main()
