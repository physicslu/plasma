#!/usr/bin/env python3
"""STM32G4 exact source-only qualification and configuration boundaries."""
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / path) for path in (".", "software/python", "controller/storage/src", "software/mock/src")]
from plasma_web.device_catalog import DeviceCatalogIntegrityError, get_default_device_catalog
from catalog.qualification.stm32g4_qualification import (
    Stm32G4QualificationProvider, PACKET, CATALOG, ENGINE, ARTIFACTS, VENDOR, flash_geometry,
)


class Stm32G4QualificationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = get_default_device_catalog()
        cls.provider = Stm32G4QualificationProvider(cls.catalog, ROOT)
        cls.packet = json.loads((ROOT / PACKET).read_text())

    def test_all_exact_candidates_and_boundaries(self):
        self.assertEqual(len(self.provider.reviewed_exact_keys), 273)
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
                self.assertIn("bank_swap", proof["programming"]["blocked_operations"])
                self.assertIn("bank_mode_change", proof["programming"]["blocked_operations"])
        self.assertIsNone(self.provider.lookup(VENDOR, "STM32G422IE"))
        self.assertIsNone(self.provider.lookup("Other vendor", self.packet["records"][0]["icpn"]))

    def test_page_modes_and_holes(self):
        for size in (128, 256, 512):
            single, dual = flash_geometry("0x469", size * 1024)["variants"]
            self.assertEqual(single["erase_unit_bytes"], 4096)
            self.assertEqual(dual["erase_unit_bytes"], 2048)
            self.assertEqual(dual["banks"][1]["start"], "0x08040000")
            self.assertEqual(dual["banks"][0]["size_bytes"], size * 512)
            self.assertEqual(dual["banks"][1]["first_page_index"], size // 4)
        self.assertEqual(flash_geometry("0x468", 32768)["page_count"], 16)
        with self.assertRaises(DeviceCatalogIntegrityError):
            flash_geometry("0x468", 262144)

    def test_tamper_and_unreviewed_revision_rejected(self):
        paths = (PACKET, CATALOG, ENGINE, ARTIFACTS, *self.packet["reviewed_profiles"])
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for path in paths:
                target = root / path
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / path, target)
            Stm32G4QualificationProvider(self.catalog, root)
            original = (root / PACKET).read_bytes()
            changed = json.loads(original)
            changed["device_classes"]["0x468"]["reviewed_rev_ids"].append("0x1001")
            (root / PACKET).write_text(json.dumps(changed))
            with self.assertRaises(DeviceCatalogIntegrityError):
                Stm32G4QualificationProvider(self.catalog, root)
            (root / PACKET).write_bytes(original)
            path = next(iter(self.packet["reviewed_profiles"]))
            with (root / path).open("ab") as f:
                f.write(b" ")
            with self.assertRaises(DeviceCatalogIntegrityError):
                Stm32G4QualificationProvider(self.catalog, root)


if __name__ == "__main__":
    unittest.main(verbosity=2)
