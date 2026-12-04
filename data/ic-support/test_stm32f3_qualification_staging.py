#!/usr/bin/env python3
"""Host-only regression for STM32F3 staging and non-admission boundary."""
import importlib.util
import json
import shutil
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location(
    "stm32f3_qualification", ROOT / "software/python/plasma_web/stm32f3_qualification.py")
q = importlib.util.module_from_spec(spec)
spec.loader.exec_module(q)


class Stm32F3StagingTests(unittest.TestCase):
    def test_only_reviewed_cohort_admitted(self):
        provider = q.Stm32F3QualificationProvider(ROOT)
        self.assertEqual(len(provider.reviewed_exact_keys), 192)
        packet = q.load(ROOT, q.PACKET)
        for record in packet["records"]:
            key = record["icpn"]
            with self.subTest(key=key):
                reviewed = (record["cohort"] in {"STM32F301", "STM32F302_low", "STM32F302_mid", "STM32F303_mid", "STM32F373", "STM32F303_low", "STM32F303_high", "STM32F302_high", "STM32F328", "STM32F358", "STM32F398", "STM32F318", "STM32F378", "STM32F334"})
                self.assertEqual(provider.lookup(q.VENDOR, key) is not None, reviewed)
                self.assertEqual(provider.describe(q.VENDOR, key)["software_state"],
                                 "SUPPORTED" if reviewed else "CANDIDATE")
                evidence = provider.candidate_evidence(q.VENDOR, key)
                self.assertEqual(evidence["geometry_candidate"]["main_flash_size_bytes"],
                                 record["flash_size_bytes"])
                self.assertEqual(evidence["admission"], "REVIEWED_SOURCE_ONLY" if reviewed
                                 else "BLOCKED_PENDING_TECHNICAL_REVIEW")
                self.assertEqual(provider.describe(q.VENDOR, key)["reviewed"], reviewed)
                if reviewed:
                    result = provider.lookup(q.VENDOR, key)
                    self.assertEqual(result["programming"]["flash_geometry"]["erase_unit_bytes"], 2048)
                    self.assertFalse(result["physical_programming_qualified"])
        self.assertIsNone(provider.candidate_evidence(q.VENDOR, "STM32F301C6"))
        self.assertIsNone(provider.candidate_evidence("Other vendor", packet["records"][0]["icpn"]))

    def test_geometry_and_invalid_capacity(self):
        for kib in q.SIZES:
            g = q.geometry(kib * 1024)
            self.assertEqual(g["page_count"] * g["erase_unit_bytes"], kib * 1024)
        for size in (0, -2048, 1024, 1024 * 1024, 16384.0):
            with self.subTest(size=size), self.assertRaises(q.QualificationError):
                q.geometry(size)

    def test_cohort_specific_routes_not_interchangeable(self):
        provider = q.Stm32F3QualificationProvider(ROOT)
        packet = q.load(ROOT, q.PACKET)
        for cohort, expected in (("STM32F301", ["B3", "A1"]),
                                 ("STM32F303_low", ["C2", "A1"])):
            record = next(r for r in packet["records"] if r["cohort"] == cohort
                          and r["package"] == "WLCSP/49")
            evidence = provider.candidate_evidence(q.VENDOR, record["icpn"])
            self.assertEqual(evidence["pin_route_candidate"], expected)
            self.assertIsNotNone(provider.lookup(q.VENDOR, record["icpn"]))

    def test_f302_high_ufbga_route_is_not_wlcsp(self):
        provider = q.Stm32F3QualificationProvider(ROOT)
        for key in ("STM32F302VDH6", "STM32F302VEH6"):
            evidence = provider.candidate_evidence(q.VENDOR, key)
            self.assertEqual(evidence["pin_route_candidate"], ["A11", "A10"])
            self.assertIsNotNone(provider.lookup(q.VENDOR, key))

    def test_low_voltage_requires_distinct_electrical_scope(self):
        provider = q.Stm32F3QualificationProvider(ROOT)
        for key in ("STM32F328C8T6", "STM32F358CCT6", "STM32F358RCT6",
                    "STM32F358VCT6", "STM32F398VET6"):
            with self.subTest(icpn=key):
                result = provider.lookup(q.VENDOR, key)
                electrical = result["programming"]["electrical"]
                self.assertEqual(electrical["vdd_programming_v"], {"min": 1.656, "max": 1.944})
                self.assertEqual(electrical["swd_io_supply_v"], electrical["vdd_programming_v"])
                self.assertTrue(electrical["npor_hold_low_until_vdd_stable"])
                self.assertEqual(electrical["swd_io_supply"], "VDD")
                self.assertFalse(result["hardware_runtime_ready"])
                self.assertFalse(result["physical_programming_qualified"])
        standard = provider.lookup(q.VENDOR, "STM32F302C6T6")["programming"]["electrical"]
        self.assertEqual(standard["vdd_programming_v"], {"min": 2.4, "max": 3.6})
        self.assertFalse(standard.get("npor_hold_low_until_vdd_stable", False))

    def test_f318_f378_low_voltage_and_package_constraints(self):
        provider = q.Stm32F3QualificationProvider(ROOT)
        for key, pins, npor in (
            ("STM32F318C8Y6TR", ["B3", "A1"], "WLCSP49=G3"),
            ("STM32F318K8U6", ["23", "24"], "UFQFPN32=30"),
            ("STM32F378RCY6TR", ["C4", "A1"], "WLCSP66=G2"),
            ("STM32F378VCH6", ["A11", "A10"], "UFBGA100=L6"),
        ):
            with self.subTest(icpn=key):
                result = provider.lookup(q.VENDOR, key)
                self.assertEqual(provider.candidate_evidence(q.VENDOR, key)["pin_route_candidate"], pins)
                self.assertTrue(result["programming"]["electrical"]["npor_hold_low_until_vdd_stable"])
                self.assertTrue(any(npor in c for c in result["programming"]["backend_constraints"]))
                self.assertFalse(result["physical_programming_qualified"])
        result = provider.lookup(q.VENDOR, "STM32F378VCT6")
        self.assertTrue(any("VDDSD3 before or simultaneous" in c for c in result["programming"]["backend_constraints"]))

    def test_f373_ufbga_density_correction(self):
        provider = q.Stm32F3QualificationProvider(ROOT)
        for key, size in (("STM32F373V8H6", 65536), ("STM32F373VBH6", 131072)):
            with self.subTest(icpn=key):
                self.assertEqual(provider.candidate_evidence(q.VENDOR, key)["pin_route_candidate"], ["A11", "A10"])
                result = provider.lookup(q.VENDOR, key)
                self.assertEqual(result["programming"]["flash_geometry"]["main_flash_size_bytes"], size)
                self.assertFalse(result["physical_programming_qualified"])

    def test_f334_same_die_revision_and_exact_candidates(self):
        provider = q.Stm32F3QualificationProvider(ROOT)
        lock = q.load(ROOT, q.LOCK)
        records = [r for r in q.load(ROOT, q.PACKET)["records"] if r["cohort"] == "STM32F334"]
        group = lock["reviewed_cohorts"]["STM32F334"]
        self.assertEqual(len(records), 24)
        self.assertEqual(group["reviewed_rev_ids"], ["0x1001"])
        self.assertEqual(lock["blocked_cohorts"], {})
        self.assertEqual(set(lock["supplemental_review"]["f334_pcn"]["facts"]["covered_exact_icpns"]),
                         {r["icpn"] for r in records})
        for record in records:
            key = record["icpn"]
            with self.subTest(icpn=key):
                result = provider.lookup(q.VENDOR, key)
                self.assertIsNotNone(result)
                self.assertEqual(result["software_state"], "SUPPORTED")
                self.assertEqual(result["programming"]["flash_geometry"]["main_flash_size_bytes"],
                                 record["flash_size_bytes"])
                self.assertEqual(provider.candidate_evidence(q.VENDOR, key)["pin_route_candidate"],
                                 group["pin_routes"][record["package"]])
                self.assertFalse(result["physical_programming_qualified"])
                self.assertFalse(result["hardware_runtime_ready"])
        self.assertIsNone(provider.lookup(q.VENDOR, "STM32F334C8"))
        self.assertEqual(q.geometry(16384)["page_count"], 8)

    def test_supplemental_review_records_no_unobserved_raw_byte_hashes(self):
        lock = q.load(ROOT, q.LOCK)
        reviewed = lock["supplemental_review"]
        self.assertEqual(reviewed["um1786"]["facts"]["STM32F318"], "0x439")
        self.assertEqual(reviewed["um1786"]["facts"]["STM32F378"], "0x432")
        self.assertEqual(reviewed["f373_correction"]["facts"]["supported_flash_kib"], [64, 128, 256])
        for source in reviewed.values():
            self.assertEqual(source["integrity"], "reviewed_facts_only_raw_bytes_not_attested")
            self.assertNotIn("sha256", source)

    def test_lock_tamper_rejected(self):
        paths = (q.PACKET, q.LOCK, q.CATALOG, "release/plasma-openocd-engine.json",
                 "release/plasma-openocd-engine-artifacts.json", *q.REVIEWED_PROFILE_BLOBS)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for path in paths:
                dst = root / path
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / path, dst)
            original = q.load(root, q.LOCK)
            for key, value in (("reviewed_exact_keys", [[q.VENDOR, "STM32F301C6T6"]]),
                               ("status", "partial_reviewed_source_only"),
                               ("official_document_sha256", {}),
                               ("geometry_candidates", [])):
                with self.subTest(key=key):
                    changed = dict(original)
                    changed[key] = value
                    (root / q.LOCK).write_text(json.dumps(changed), encoding="utf-8")
                    with self.assertRaises(q.QualificationError):
                        q.Stm32F3QualificationProvider(root)
            changed = json.loads(json.dumps(original))
            changed["reviewed_cohorts"]["STM32F334"]["reviewed_rev_ids"] = ["0x1000", "0x1001"]
            (root / q.LOCK).write_text(json.dumps(changed), encoding="utf-8")
            with self.assertRaises(q.QualificationError):
                q.Stm32F3QualificationProvider(root)
            (root / q.LOCK).write_text(json.dumps(original), encoding="utf-8")
            with (root / q.PACKET).open("a", encoding="utf-8") as fh:
                fh.write(" ")
            with self.assertRaises(q.QualificationError):
                q.Stm32F3QualificationProvider(root)


if __name__ == "__main__":
    unittest.main(verbosity=2)
