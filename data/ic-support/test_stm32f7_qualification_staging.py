#!/usr/bin/env python3
"""STM32F7 exact source-only qualification and configuration boundaries."""
import json
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "software/python")]
from plasma_web.device_catalog import DeviceCatalogIntegrityError, get_default_device_catalog
from catalog.qualification.stm32f7_qualification import (
    Stm32F7QualificationProvider, PACKET, CATALOG, ENGINE, ARTIFACTS, VENDOR, sector_variants,
)


class Stm32F7QualificationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = get_default_device_catalog()
        cls.provider = Stm32F7QualificationProvider(cls.catalog, ROOT)
        cls.packet = json.loads((ROOT / PACKET).read_text())

    def test_all_exact_candidates_and_boundaries(self):
        self.assertEqual(len(self.provider.reviewed_exact_keys), 173)
        for entry in self.packet["records"]:
            key = entry["icpn"]
            with self.subTest(icpn=key):
                proof = self.provider.lookup(VENDOR, key)
                self.assertEqual(proof["software_state"], "SUPPORTED")
                self.assertFalse(proof["physical_programming_qualified"])
                self.assertFalse(proof["hardware_runtime_ready"])
                self.assertFalse(proof["installed_runtime_attested"])
                self.assertEqual(proof["programming"]["flash_geometry"]["main_flash_size_bytes"],
                                 entry["flash_size_bytes"])
                self.assertIn("itcm_alias_program", proof["programming"]["blocked_operations"])
                self.assertIn("bank_mode_change", proof["programming"]["blocked_operations"])
        self.assertIsNone(self.provider.lookup(VENDOR, "STM32F722IE"))
        self.assertIsNone(self.provider.lookup("Other vendor", self.packet["records"][0]["icpn"]))

    def test_value_line_and_sector_encoding(self):
        a, b = (sector_variants(batch, 64 * 1024)[0]["sectors"] for batch in ("F7-B1", "F7-B2"))
        self.assertEqual([s["size_bytes"] for s in a], [16384] * 4)
        self.assertEqual([s["size_bytes"] for s in b], [32768] * 2)
        single = sector_variants("F7-B3", 1024 * 1024)
        self.assertEqual([v["ndbank"] for v in single], [1])
        dual = sector_variants("F7-B3", 2 * 1024 * 1024)[1]
        self.assertEqual(dual["ndbank"], 0)
        self.assertEqual(len(dual["sectors"]), 24)
        self.assertEqual(dual["sectors"][12]["hardware_sector_encoding"], 16)
        self.assertEqual(dual["sectors"][12]["protection_bit"], 6)
        self.assertEqual(dual["sectors"][-1]["protection_bit"], 11)
        for batch, size in (("F7-B1", 1024 * 1024), ("F7-B3", 65536), ("F7-B2", 0)):
            with self.assertRaises(DeviceCatalogIntegrityError):
                sector_variants(batch, size)

    def test_tamper_and_unreviewed_revision_rejected(self):
        paths = (PACKET, CATALOG, ENGINE, ARTIFACTS, *self.packet["reviewed_profiles"])
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for path in paths:
                target = root / path
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / path, target)
            # setUpClass already validated these unchanged source inputs.
            # Require each deliberate mutation to reach its own source lock,
            # rather than replaying a known-good copy of the whole cohort.
            original = (root / PACKET).read_bytes()
            changed = json.loads(original)
            changed["device_classes"]["F7-B1"]["reviewed_rev_ids"].append("0x1001")
            (root / PACKET).write_text(json.dumps(changed))
            with self.assertRaisesRegex(
                DeviceCatalogIntegrityError, rf"^STM32F7 qualification: source lock drift: {re.escape(PACKET)}$"
            ):
                Stm32F7QualificationProvider(self.catalog, root)
            (root / PACKET).write_bytes(original)
            path = next(iter(self.packet["reviewed_profiles"]))
            with (root / path).open("ab") as f:
                f.write(b" ")
            with self.assertRaisesRegex(
                DeviceCatalogIntegrityError, rf"^STM32F7 qualification: source lock drift: {re.escape(path)}$"
            ):
                Stm32F7QualificationProvider(self.catalog, root)


if __name__ == "__main__":
    unittest.main(verbosity=2)
