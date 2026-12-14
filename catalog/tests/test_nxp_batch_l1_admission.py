"""Batch integration acceptance for 19 NXP research cohorts.

Exact cohort tests independently check original evidence and route boundaries.
This check covers the union and the net-new identity count, not an executor.
"""
import unittest
from catalog_admission_expectations import manifest_count, nxp_lpc111x_l2_keys
from plasma_web.device_catalog import get_default_device_catalog
from software.python.tests.product_catalog_fixture import product_qualification

COHORTS = {
    "S12G": 159,
    "LPC111X": 81,
    "MPC5604B": 56,
    "S12P": 54,
    "S12XS": 50,
    "K10": 64,
    "MPC5602B": 36,
    "MPC5603B": 34,
    "MPC5746C": 34,
    "MPC5748G": 32,
    "S32K144": 26,
    "MPC5607B": 23,
    "MPC5605BK": 23,
    "S32K146": 22,
    "LPC11U2X": 7,
    "LPC11UXX": 16,
    "S32K148": 19,
    "MPC5606BK": 18,
    "MPC5602D": 17,
    "MPC5604C": 16
}

class NxpBatchL1AdmissionTests(unittest.TestCase):
    def test_exact_cohort_union_and_no_execution(self):
        catalog = get_default_device_catalog()

        rows = [r for r in catalog.records if r.vendor == "NXP" and r.family in COHORTS]
        for family, count in COHORTS.items():
            self.assertEqual(sum(r.family == family for r in rows), count, family)
        self.assertEqual(len(rows), 787)
        self.assertEqual(len({r.identifier for r in rows}), 787)
        self.assertEqual(sum(r.identifier == "LPC11U24FHI33/301Y" for r in rows), 1)
        for row in rows:
            q = product_qualification("NXP", row.identifier)
            promoted = (
                (row.family == "LPC111X" and row.identifier in nxp_lpc111x_l2_keys())
                or row.family in {"LPC11UXX", "LPC11U2X", "S32K144", "S32K146"}
                or (row.family == "K10" and row.base_device in {"K10DX32M5", "K10DX64M5", "K10DX128M5"})
                or (row.family == "K10" and row.identifier == "MK10DN512VLL10")
                or (row.family == "K10" and row.pin_count == "144" and row.base_device in
                    {"K10DX128M10", "K10DX256M10", "K10DN512M10"})
            )
            self.assertGreaterEqual(q["catalog_level"], 2 if promoted else 1, row.identifier)
            self.assertTrue(q["selector_visible"], row.identifier)
            self.assertIs(q["job_selectable"], q["catalog_level"] >= 2, row.identifier)
            self.assertFalse(q["execution_authorized"], row.identifier)

    def test_integrated_nxp_exact_level_reconciliation(self):
        import csv
        import json
        from collections import Counter
        from pathlib import Path
        from catalog_admission_expectations import nxp_lpc111x_initial_l2_keys
        from catalog.qualification.catalog_promotion_framework import get_default_catalog_promotion_framework

        research = Path(__file__).resolve().parents[2] / "data/device-catalog/research"
        packets = (
            ("nxp-kl25-12-l2-source-only-v1.json", 12),
            ("nxp-lpc111x-remaining-l2-source-only-v1.json", 3),
            ("nxp-lpc11ux-22-l2-source-only-v1.json", 22),
            ("nxp-s32k144-26-l2-source-only-v1.json", 26),
            ("nxp-s32k146-22-l2-source-only-v1.json", 22),
            ("nxp-lpc81x-7-l2-source-only-v1.json", 7),
            ("nxp-lpc11u24-1-l2-source-only-v1.json", 1),
            ("nxp-k10-m50-dx-15-l2-source-only-v1.json", 15),
            ("nxp-k10-m100-144pin-6-l2-source-only-v1.json", 6),
        )
        promoted = set()
        for filename, count in packets:
            packet = json.loads((research / filename).read_text())
            rows = packet.get("rows", [packet])
            if count == 7:
                rows = [row for row in rows if row["disposition"] == "SUPPORTED_SOURCE_ONLY"]
            keys = {row.get("exact_icpn", row.get("icpn")) for row in rows}
            self.assertNotIn(None, keys, filename)
            self.assertEqual(len(keys), count, filename)
            self.assertFalse(promoted & keys, filename)
            promoted.update(keys)
        self.assertEqual(len(promoted), 114)  # Historical #1741 batch, unchanged.
        later_packet = json.loads((research / "nxp-k10-m100-100pin-1-l2-source-only-v1.json").read_bytes())
        later = {row["exact_icpn"] for row in later_packet["rows"]}
        self.assertEqual(later, {"MK10DN512VLL10"})
        self.assertFalse(later & promoted)
        initial = nxp_lpc111x_initial_l2_keys()
        self.assertEqual(len(initial), 44)
        self.assertFalse(initial & promoted)
        with (research / "nxp-mpc5747c-15-commercial-l1-v1.csv").open(newline="") as source:
            new_l1 = {row["icpn"] for row in csv.DictReader(source)}
        self.assertEqual(len(new_l1), 15)  # Historical #1741 L1 batch, unchanged.
        with (research / "nxp-8-lpc82x-official-phase1-observations-v1.csv").open(newline="") as source:
            lpc82x_l1 = {row["icpn"] for row in csv.DictReader(source)}
        self.assertEqual(len(lpc82x_l1), 8)
        self.assertFalse(new_l1 & lpc82x_l1)
        new_l1 |= lpc82x_l1
        self.assertFalse(new_l1 & (initial | promoted | later))
        catalog = get_default_device_catalog()
        self.assertLessEqual(lpc82x_l1, {row.identifier for row in catalog.records
                                         if row.vendor == "NXP" and row.family == "LPC82X"})

        actual = set()
        counts = Counter()
        for row in catalog.records:
            if row.vendor != "NXP":
                continue
            q = product_qualification("NXP", row.identifier)
            counts[q["catalog_level"]] += 1
            if q["catalog_level"] == 2:
                actual.add(row.identifier)
            if row.identifier in promoted | new_l1 | later:
                self.assertFalse(q["execution_authorized"], row.identifier)
                self.assertFalse(q["physical_programming_qualified"], row.identifier)
                self.assertGreaterEqual(q["catalog_level"], 1 if row.identifier in new_l1 else 2)
        self.assertLessEqual(initial | promoted | later, actual)
        self.assertEqual(sum(counts.values()), manifest_count("NXP"))
        report = get_default_catalog_promotion_framework().report
        self.assertEqual(report["catalog_level_counts"]["3"], 77)

if __name__ == "__main__":
    unittest.main()
