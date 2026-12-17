"""SAM C/D/R 666 exact ICPN L1 admission via pinned at91samd DID DEVSEL.

Cohort SAM_AT91SAMD_EXACT_SEED_666 (SAMC 429, SAMD 208, SAMR 29): official
Microchip MCP exact identity plus an explicit named part entry in the pinned
OpenOCD 0.12.0 at91samd.c driver table (evidence_grade=EXACT_TABLE).
L1 PROGRAMMING_CANDIDATE only: no L2, no executable mapping, no Job use.
"""
from __future__ import annotations

import unittest

from catalog.qualification.catalog_promotion_framework import (
    BACKEND_CANDIDATE_NOT_PROVIDER_QUALIFIED,
    EVIDENCE_BACKEND_CANDIDATE_ROUTE,
    get_default_catalog_promotion_framework,
)
from plasma_web.device_catalog import get_default_device_catalog
from catalog.qualification.microchip_phase1_admission_guard import (
    SAM_AT91SAMD_COHORTS,
    SAM_AT91SAMD_DRIVER_BLOB,
    admitted_microchip_phase1_count,
)
from catalog.qualification.microchip_sam_at91samd_route_evidence import (
    SAM_AT91SAMD_BASE_DEVSEL,
    admitted_sam_at91samd_openocd_devsel_routes,
)
from software.python.tests.product_catalog_fixture import product_qualification, product_snapshot


class MicrochipSamAt91samd666L1Tests(unittest.TestCase):
    def test_source_pinned_mcp_identity_with_exact_devsel_is_l1(self):
        catalog = get_default_device_catalog()
        self.assertEqual(admitted_microchip_phase1_count(catalog), 1681)
        rows = [r for r in catalog.records
                if r.vendor == "Microchip" and r.family in SAM_AT91SAMD_COHORTS]
        self.assertEqual(len(rows), 666)
        for family, (count, base_count, _digest) in SAM_AT91SAMD_COHORTS.items():
            fam = [r for r in rows if r.family == family]
            self.assertEqual(len(fam), count)
            self.assertEqual(len({r.base_device for r in fam}), base_count)
        self.assertEqual(len(SAM_AT91SAMD_BASE_DEVSEL), 69)
        self.assertEqual({r.base_device for r in rows}, set(SAM_AT91SAMD_BASE_DEVSEL))
        candidates = admitted_sam_at91samd_openocd_devsel_routes(catalog)
        observer = get_default_catalog_promotion_framework()
        for row in rows:
            with self.subTest(icpn=row.identifier):
                item = candidates.lookup(row)
                self.assertIsNotNone(item)
                self.assertEqual(item["route_kind"], "DRIVER")
                self.assertEqual(item["target_config_source_path"], "src/flash/nor/at91samd.c")
                self.assertEqual(item["target_config_git_blob"], SAM_AT91SAMD_DRIVER_BLOB)
                self.assertEqual(item["applicability"], "VERIFIED_BASE_DEVICE")
                self.assertIn("evidence_grade=EXACT_TABLE", item["applicability_source"])
                self.assertFalse(item["executable"])
                self.assertFalse(item["production_binding_authorized"])
                self.assertFalse(item["physical_programming_qualified"])
                q = product_qualification(row.vendor, row.identifier)
                self.assertEqual(q["catalog_level"], 1)
                self.assertEqual(q["catalog_level_state"], "PROGRAMMING_CANDIDATE")
                self.assertEqual(q["state"], "CANDIDATE")
                self.assertTrue(q["selector_visible"])
                self.assertFalse(q["job_selectable"])
                self.assertFalse(q["execution_authorized"])
                self.assertIsNone(q["provider"])
                report = observer.observe(row)
                self.assertEqual(report["promotion_evidence_class"],
                                 EVIDENCE_BACKEND_CANDIDATE_ROUTE)
                self.assertEqual(report["promotion_blocker"],
                                 BACKEND_CANDIDATE_NOT_PROVIDER_QUALIFIED)
        summary = next(x for x in observer.report["manufacturers"]
                       if x["manufacturer"] == "Microchip")
        self.assertEqual(summary["catalog_level_counts"],
                         {"0": 0, "1": 1681, "2": 0, "3": 0})
        self.assertEqual(summary["job_selectable_exact_icpns"], 0)

    def test_unadmitted_neighbours_remain_out_of_product(self):
        # ATSAMR21E19A has no pinned at91samd DID entry (probe fails closed);
        # SAML21/GENERIC_DECODE M7 rows are separate cohorts, not admitted here.
        for icpn in ("ATSAMR21E19A-MFT", "ATSAMR21E19A-MF"):
            with self.subTest(icpn=icpn):
                self.assertNotIn(("microchip", icpn.casefold()),
                                 product_snapshot().qualifications)


if __name__ == "__main__":
    unittest.main()
