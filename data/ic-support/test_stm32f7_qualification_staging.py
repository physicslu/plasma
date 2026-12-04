#!/usr/bin/env python3
"""Exact F7 candidate inventory and source boundary; not L2 admission."""
import csv
import hashlib
import json
import re
import unittest
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACKET = ROOT / "data/ic-support/research/stm32f7-qualification-candidates-v1.json"


class Stm32F7CandidateTests(unittest.TestCase):
    def test_exact_inventory_and_pinned_pin_sources(self):
        packet = json.loads(PACKET.read_text())
        raw = (ROOT / packet["catalog_path"]).read_bytes()
        digest = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
        self.assertEqual(digest, packet["catalog_blob_sha1"])
        with (ROOT / packet["catalog_path"]).open(newline="") as fh:
            source = {r["icpn"]: r for r in csv.DictReader(fh)}
        records = packet["records"]
        self.assertEqual(len(records), 173)
        self.assertEqual(len({r["icpn"] for r in records}), 173)
        self.assertEqual(set(source), {r["icpn"] for r in records})
        self.assertEqual(Counter(r["batch"] for r in records),
                         {"F7-B1": 53, "F7-B2": 54, "F7-B3": 66})
        files = packet["manufacturer_pin_source"]["files"]
        self.assertEqual(len(files), 82)
        self.assertEqual(set(files), {r["pin_source"] for r in records})
        for r in records:
            with self.subTest(icpn=r["icpn"]):
                row = source[r["icpn"]]
                for key in ("series", "base_device", "package", "source_reference", "option_suffix"):
                    self.assertEqual(r[key], row[key])
                self.assertEqual(r["pin_count"], int(row["pin_count"]))
                self.assertEqual(r["flash_size_bytes"], int(row["flash_size"].split()[0]) * 1024)
                self.assertEqual(r["target_config"], "tcl/target/stm32f7x.cfg")
                self.assertEqual(row["openocd_target_config"], r["target_config"])
                self.assertRegex(files[r["pin_source"]]["git_blob_sha1"], r"^[0-9a-f]{40}$")
                pattern = Path(r["pin_source"]).stem
                pattern = re.sub(r"\(([A-Z0-9])-([A-Z0-9])\)", r"[\1-\2]", pattern)
                pattern = re.sub(r"x$", "[0-9]", pattern)
                self.assertIsNotNone(re.fullmatch(pattern + "(?:TR)?", r["icpn"]))

    def test_source_review_not_promotion(self):
        packet = json.loads(PACKET.read_text())
        self.assertEqual(packet["status"], "candidate_review_pending")
        self.assertEqual(packet["non_claims"], {
            "physical_programming_qualified": False,
            "runtime_execution_authorized": False,
            "l2_promoted": False,
        })
        self.assertTrue(packet["pending_reviews"])
        self.assertEqual(packet["provider"]["source_commit"],
                         "5088db4c9154ca833c6d558381074b33672e127a")


if __name__ == "__main__":
    unittest.main(verbosity=2)
