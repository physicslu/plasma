"""Exact source-backed Catalog admission; not an OpenOCD execution test.

The level is the accepted Git result of each ICPN: a level in the Product
without that result fails, an accepted step to a higher level does not (#1808).
"""
import csv
import hashlib
import json
import unittest
from pathlib import Path

from plasma_web.device_catalog import get_default_device_catalog
from catalog.qualification.openocd_provider_registry import get_default_openocd_provider_registry
from catalog_admission_expectations import accepted_level
from software.python.tests.product_catalog_fixture import product_qualification, product_snapshot

ROOT = Path(__file__).resolve().parents[2]
RESEARCH = ROOT / "data/device-catalog/research"
PIN = "5088db4c9154ca833c6d558381074b33672e127a"


class TestNxpS32k148L1Admission(unittest.TestCase):
    def test_exact_identity_route_and_accepted_level(self):
        packet = json.loads((RESEARCH / "nxp-s32k148-19-l1-source-review-v1.json").read_bytes())
        self.assertEqual(packet["source_commit"], PIN)
        self.assertEqual(packet["target_cfg"], "tcl/target/s32k.cfg")
        self.assertEqual(packet["helper"], "tcl/target/swj-dp.tcl")
        self.assertEqual(packet["driver"], "src/flash/nor/kinetis.c")
        self.assertEqual(packet["ordinary_pflash"], dict(size_kib=1536, erase_sector_kib=4, blocks=3, start="0x00000000", end_inclusive="0x0017FFFF"))
        self.assertEqual(packet["excluded_flexnvm_kib"], 512)
        data = packet["rows"]
        self.assertEqual(len(data), 19)
        expected = {r["icpn"]: r for r in data}
        self.assertEqual(len(expected), 19)
        self.assertEqual(len({r["nxp_12nc"] for r in data}), 19)
        catalog = get_default_device_catalog()
        by_icpn = {r.identifier: r for r in catalog.records if (r.vendor, r.family) == ("NXP", "S32K148")}
        self.assertEqual(set(by_icpn), set(expected))

        provider = get_default_openocd_provider_registry()
        for r in by_icpn.values():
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
                self.assertEqual((e["sim_sdid_match"], e["sim_sdid_mask"]), ("0x14800000", "0xFFF00000"))
                self.assertTrue(all(PIN in loc for loc in e["source_driver_locations"]))
                self.assertEqual(r.target_config, packet["target_cfg"])
                route = provider.describe("NXP", key)
                self.assertTrue(route)
                self.assertEqual(route[0]["source_commit"], PIN)
                self.assertFalse(route[0]["executable"])
                q = product_qualification("NXP", key)
                level = accepted_level("NXP", key)
                self.assertGreaterEqual(level, 1)
                self.assertEqual(q["catalog_level"], level)
                self.assertTrue(q["selector_visible"])
                self.assertEqual(q["job_selectable"], level >= 2)
                self.assertFalse(q["execution_authorized"])
        for unknown in ("S32K148", "FS32K148HAT0MLQT_UNVERIFIED"):
            self.assertNotIn(("nxp", unknown.casefold()), product_snapshot().qualifications)

    def test_manifest_hashes_the_published_exact_source(self):
        source = RESEARCH / "nxp-s32k148-19-commercial-l1-v1.csv"
        raw = source.read_bytes()
        manifest = json.loads((RESEARCH.parent / "production/icpn-v1-manifest.json").read_bytes())
        entry, = [s for s in manifest["sources"] if (s["manufacturer"], s["family"]) == ("NXP", "S32K148")]
        self.assertEqual(entry["row_count"], 19)
        self.assertEqual(entry["sha256"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(entry["git_blob_sha"], hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest())
        with source.open(newline="") as f:
            self.assertEqual(len(list(csv.DictReader(f))), 19)


if __name__ == "__main__":
    unittest.main()
