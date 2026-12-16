from __future__ import annotations

import unittest


from catalog.qualification.catalog_promotion_framework import (
    BACKEND_CANDIDATE_NOT_PROVIDER_QUALIFIED,
    EVIDENCE_BACKEND_CANDIDATE_ROUTE,
    get_default_catalog_promotion_framework,
)
from plasma_web.device_catalog import get_default_device_catalog
from catalog_admission_expectations import accepted_results
from software.python.tests.product_catalog_fixture import product_qualification, product_snapshot


class MicrochipSAML1XOfficialL1Tests(unittest.TestCase):
    def test_accepted_saml1x_route_projects_to_non_executable_l1(self):
        accepted = accepted_results()
        owner = "catalog/qualification/microchip_saml1x_route_evidence.py"
        rows = [
            row for row in get_default_device_catalog().records
            if row.vendor == "Microchip" and row.family == "SAML1X"
            and accepted[("microchip", row.identifier.casefold())][3]["binding"].partition("@")[0] == owner
        ]
        self.assertTrue(rows)
        observer = get_default_catalog_promotion_framework()
        for row in rows:
            with self.subTest(icpn=row.identifier):
                q = product_qualification(row.vendor, row.identifier)
                self.assertEqual(q["catalog_level"], 1)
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

    def test_legacy_unadmitted_research_icpns_remain_out_of_product(self):
        for suffix in (
            "ATSAML10D16A-MZTVAO", "ATSAML10E16A-MZTVAO",
            "ATSAML10E16A-MZVAO", "ATSAML11E16A-MZTVAO",
        ):
            with self.subTest(icpn=suffix):
                self.assertNotIn(("microchip", suffix.casefold()), product_snapshot().qualifications)
