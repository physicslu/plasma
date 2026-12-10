"""Batch integration acceptance for 19 NXP research cohorts.

Exact cohort tests independently check original evidence and route boundaries.
This check covers the union and the net-new identity count, not an executor.
"""
import unittest
from catalog_admission_expectations import nxp_lpc111x_l2_keys
from plasma_web.device_catalog import get_default_device_catalog
from catalog.qualification.programming_qualification import get_default_programming_qualification_registry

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
        registry = get_default_programming_qualification_registry()
        rows = [r for r in catalog.records if r.vendor == "NXP" and r.family in COHORTS]
        for family, count in COHORTS.items():
            self.assertEqual(sum(r.family == family for r in rows), count, family)
        self.assertEqual(len(rows), 787)
        self.assertEqual(len({r.identifier for r in rows}), 787)
        self.assertEqual(sum(r.identifier == "LPC11U24FHI33/301Y" for r in rows), 1)
        for row in rows:
            q = registry.describe("NXP", row.identifier)
            promoted = (
                (row.family == "LPC111X" and row.identifier in nxp_lpc111x_l2_keys())
                or row.family in {"LPC11UXX", "LPC11U2X", "S32K144", "S32K146"}
                or (row.family == "K10" and row.base_device in {"K10DX32M5", "K10DX64M5", "K10DX128M5"})
                or (row.family == "K10" and row.pin_count == "144" and row.base_device in
                    {"K10DX128M10", "K10DX256M10", "K10DN512M10"})
            )
            self.assertEqual(q["catalog_level"], 2 if promoted else 1, row.identifier)
            self.assertTrue(q["selector_visible"], row.identifier)
            self.assertIs(q["job_selectable"], promoted, row.identifier)
            self.assertFalse(q["execution_authorized"], row.identifier)

if __name__ == "__main__":
    unittest.main()
