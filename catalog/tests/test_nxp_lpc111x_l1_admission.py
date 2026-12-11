"""Exact identity and bounded source-only L2; not an OpenOCD execution test."""
import csv
from catalog_admission_expectations import qualification_rows, nxp_lpc111x_initial_l2_keys, nxp_lpc111x_l2_keys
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


class TestNxpLpc111xL1Admission(unittest.TestCase):
    def test_exact_identity_route_and_l1_only(self):
        packet = json.loads((RESEARCH / "nxp-lpc111x-81-l1-source-review-v1.json").read_bytes())
        self.assertEqual(packet["source_commit"], PIN)
        self.assertEqual(packet["target_cfg"], "tcl/target/lpc11xx.cfg")
        self.assertEqual(packet["helper"], "tcl/target/lpc1xxx.cfg")
        self.assertEqual(packet["transport_helper"], "tcl/target/swj-dp.tcl")
        self.assertEqual(packet["driver"], "src/flash/nor/lpc2000.c")
        data = packet["rows"]
        self.assertEqual(len(data), 81)
        expected = {r["icpn"]: r for r in data}
        self.assertEqual(len(expected), 81)
        self.assertEqual(len({r["nxp_12nc"] for r in data}), 81)
        catalog = get_default_device_catalog()
        by_icpn = {r.identifier: r for r in catalog.records if (r.vendor, r.family) == ("NXP", "LPC111X")}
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
                self.assertTrue(e["part_ids"] and all(len(i) == 10 for i in e["part_ids"]))
                self.assertTrue(all(PIN in loc for loc in e["source_driver_locations"]))
                self.assertEqual(r.target_config, packet["target_cfg"])
                route = provider.describe("NXP", key)
                self.assertTrue(route)
                self.assertEqual(route[0]["source_commit"], PIN)
                self.assertFalse(route[0]["executable"])
                q = registry.describe("NXP", key)
                expected_level = 2 if key in nxp_lpc111x_l2_keys() else 1
                self.assertEqual(q["catalog_level"], expected_level)
                self.assertTrue(q["selector_visible"])
                self.assertIs(q["job_selectable"], expected_level == 2)
                self.assertFalse(q["execution_authorized"])
        for unknown in ("LPC1114", "LPC1112FBD48/101,UNVERIFIED"):
            self.assertEqual(registry.describe("NXP", unknown)["identity_state"], "NOT_IDENTIFIED")

    def test_l2_review_retains_exact_cohorts_fail_closed(self):
        review = json.loads((RESEARCH / "nxp-lpc111x-47-l2-review-v1.json").read_bytes())
        original = (RESEARCH / "nxp-lpc111x-81-l1-source-review-v1.json").read_bytes()
        self.assertEqual(hashlib.sha1(f"blob {len(original)}\0".encode() + original).hexdigest(), review["l1_packet_blob"])
        source_rows = {r["icpn"]: r for r in json.loads(original)["rows"]}
        self.assertEqual(review["engine_source"], PIN)
        self.assertEqual(len(review["rows"]), 81)
        self.assertEqual({r["icpn"] for r in review["rows"]}, set(source_rows))
        self.assertEqual(review["promoted"], 0)
        self.assertFalse(review["execution_authorized"])
        self.assertFalse(review["physical_programming_qualified"])
        self.assertEqual(set(review["blockers"]), {f"B{i:02}" for i in range(1, 8)})
        self.assertTrue(review["blockers"]["B05"].startswith("BLOCKED:"))
        registry = get_default_programming_qualification_registry()
        counts = {}
        for row in review["rows"]:
            expected = source_rows[row["icpn"]]
            for field in ("nxp_12nc", "base_device", "package", "pin_count", "flash_kib", "part_ids"):
                self.assertEqual(row[field], expected[field])
            xl = any(part_id.startswith("0x000") for part_id in expected["part_ids"])
            self.assertEqual(row["scope"], "XL_EXCLUDED" if xl else "NON_XL_REVIEW")
            if not xl:
                counts[row["flash_kib"]] = counts.get(row["flash_kib"], 0) + 1
                self.assertIn("B05", row["blockers"])
            self.assertEqual(row["disposition"], "RETAIN_L1")
            q = registry.describe("NXP", row["icpn"])
            promoted = row["icpn"] in nxp_lpc111x_l2_keys()
            self.assertEqual(q["catalog_level"], 2 if promoted else 1)
            self.assertIs(q["job_selectable"], promoted)
            self.assertFalse(q["execution_authorized"])
        self.assertEqual(counts, {4: 2, 8: 7, 16: 15, 24: 10, 32: 13})
        self.assertEqual(sum(counts.values()), 47)
        self.assertEqual({g["flash_kib"]: g["sectors"] for g in review["geometry"]}, {4: 1, 8: 2, 16: 4, 24: 6, 32: 8})

    def test_recalibrated_review_official_id_crosswalk(self):
        review = json.loads((RESEARCH / "nxp-lpc111x-47-l2-review-v2.json").read_bytes())
        original = json.loads((RESEARCH / "nxp-lpc111x-81-l1-source-review-v1.json").read_bytes())
        expected = {r["icpn"]: r for r in original["rows"] if not any(i.startswith("0x000") for i in r["part_ids"])}
        self.assertEqual(len(review["rows"]), 47)
        self.assertEqual({r["icpn"] for r in review["rows"]}, set(expected))
        self.assertEqual(sum(r["official_id_match"] for r in review["rows"]), 46)
        iap_only, = [r for r in review["rows"] if not r["official_id_match"]]
        self.assertEqual(iap_only["icpn"], "LPC1112FHI33/102,5")
        self.assertEqual(iap_only["official_iap_part_ids"], iap_only["part_ids"])
        self.assertEqual(iap_only["official_iap_part_id_source"]["table"], 387)
        self.assertEqual(iap_only["official_iap_part_id_source"]["page"], 432)
        self.assertIn("DIRECT_DEVICE_ID_REGISTER_MAPPING_NOT_LISTED_IAP_ID_CONFIRMED", iap_only["l2_gaps"])
        self.assertIn("PIN_OVERVIEW_EXACT_BASE_NOT_LISTED", iap_only["l2_gaps"])
        self.assertEqual(review["promoted"], 44)
        self.assertEqual(set(review["reviewed_exact_keys"]), nxp_lpc111x_initial_l2_keys())
        self.assertFalse(review["execution_authorized"])
        self.assertFalse(review["physical_programming_qualified"])
        registry = get_default_programming_qualification_registry()
        for row in review["rows"]:
            self.assertEqual(row["part_ids"], expected[row["icpn"]]["part_ids"])
            self.assertEqual(row["official_id_match"], row["official_register_part_ids"] == row["part_ids"])
            historical = row["icpn"] in nxp_lpc111x_initial_l2_keys()
            self.assertEqual(row["disposition"], "SUPPORTED_SOURCE_ONLY" if historical else "RETAIN_L1")
            self.assertIs(bool(row["l2_gaps"]), not historical)
            promoted = row["icpn"] in nxp_lpc111x_l2_keys()
            q = registry.describe("NXP", row["icpn"])
            self.assertEqual(q["catalog_level"], 2 if promoted else 1)
            self.assertIs(q["job_selectable"], promoted)
            self.assertFalse(q["execution_authorized"])
            self.assertFalse(q["physical_programming_qualified"])
            self.assertFalse(q["installed_runtime_attested"])
            if promoted:
                self.assertEqual(q["provider"]["source_commit"], PIN)
                self.assertEqual(q["provider"]["flash_driver"], "lpc2000")
                self.assertEqual(set(q["operations"]), {"probe", "erase", "program", "read", "verify"})
                self.assertTrue(all(op["state"] == "SUPPORTED" for op in q["operations"].values()))
                geometry = q["programming"]["flash_geometry"]
                self.assertEqual(geometry["main_flash_size_bytes"], row["flash_kib"] * 1024)
                self.assertEqual(geometry["erase_unit_bytes"], 4096)
                self.assertEqual(geometry["program_unit_bytes"], 256)
                self.assertEqual(len(geometry["variants"][0]["sectors"]), row["flash_kib"] // 4)

    def test_supplement_preserves_34_xl_and_physical_admission(self):
        from unittest.mock import patch
        from catalog.qualification import data_qualification as mod
        from plasma_web.device_catalog import DeviceCatalogIntegrityError
        delta = json.loads((RESEARCH / "nxp-lpc111x-remaining-l2-source-only-v1.json").read_bytes())
        supp = nxp_lpc111x_l2_keys() - nxp_lpc111x_initial_l2_keys()
        self.assertEqual({r["icpn"] for r in delta["rows"]}, supp)
        self.assertEqual((delta["promoted"], delta["xl_retained"]), (3, 34))
        registry = get_default_programming_qualification_registry()
        for row in delta["rows"]:
            with self.subTest(icpn=row["icpn"]):
                e = registry.describe("NXP", row["icpn"])
                self.assertEqual(e["catalog_level"], 2)
                self.assertTrue(e["job_selectable"])
                self.assertFalse(e["execution_authorized"] or e["installed_runtime_attested"])
                self.assertFalse(e["physical_programming_qualified"] or e["verified_configurations"])
                self.assertEqual(row["official_iap_part_ids"], row["part_ids"])
                s = row["working_sram"]
                self.assertEqual(s["highest_normal_allocation_end_exclusive"], 692)
                self.assertLessEqual(s["highest_normal_allocation_end_exclusive"], s["rom_tail_start"])
                self.assertIn("CMD54", str(e["programming"]["backend_constraints"]))
        for row in delta["xl_rows"]:
            self.assertEqual(row["disposition"], "RETAIN_L1_ROM1")
            e = registry.describe("NXP", row["icpn"])
            self.assertEqual(e["catalog_level"], 1)
            self.assertFalse(e["job_selectable"])
        read = Path.read_bytes
        descriptor = "nxp/lpc111x.json"

        def wrong_supplement_digest(path):
            raw = read(path)
            if path != ROOT / mod.DIRECTORY / descriptor:
                return raw
            obj = json.loads(raw)
            obj["supplement_blob"] = "0" * 40
            return json.dumps(obj).encode()

        with patch.object(Path, "read_bytes", wrong_supplement_digest):
            with self.assertRaisesRegex(DeviceCatalogIntegrityError, "source lock drift"):
                mod.load_qualification_family(
                    get_default_device_catalog(), ROOT, "NXP", "LPC111X", descriptor)

    def test_manifest_hashes_the_published_exact_source(self):
        source = RESEARCH / "nxp-lpc111x-81-commercial-l1-v1.csv"
        raw = source.read_bytes()
        manifest = json.loads((RESEARCH.parent / "production/icpn-v1-manifest.json").read_bytes())
        entry, = [s for s in manifest["sources"] if (s["manufacturer"], s["family"]) == ("NXP", "LPC111X")]
        self.assertEqual(entry["row_count"], 81)
        self.assertEqual(entry["sha256"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(entry["git_blob_sha"], hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest())
        with source.open(newline="") as f:
            self.assertEqual(len(list(csv.DictReader(f))), 81)


if __name__ == "__main__":
    unittest.main()
