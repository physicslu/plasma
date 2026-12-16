"""Live Product checks for Exact PIC32MX ICPNs with an accepted route binding."""
import unittest

from catalog.qualification.catalog_promotion_framework import (
    BACKEND_CANDIDATE_NOT_PROVIDER_QUALIFIED,
    EVIDENCE_BACKEND_CANDIDATE_ROUTE,
    get_default_catalog_promotion_framework,
)
from catalog_admission_expectations import accepted_results
from plasma_web.device_catalog import get_default_device_catalog
from software.python.tests.product_catalog_fixture import product_qualification


class PIC32MXProductionL1AdmissionTests(unittest.TestCase):
    def test_exact_manifest_identities_promote_only_to_l1(self):
        accepted = accepted_results()
        owner = "catalog/qualification/microchip_pic32mx_route_evidence.py"
        rows = [
            row for row in get_default_device_catalog().records
            if row.vendor == "Microchip" and row.family == "PIC32MX"
            and accepted[("microchip", row.identifier.casefold())][3]["binding"].partition("@")[0] == owner
        ]
        self.assertTrue(rows)
        promotion = get_default_catalog_promotion_framework()
        for record in rows:
            with self.subTest(icpn=record.identifier):
                self.assertEqual(record.mapping_status, "no_mapping")
                self.assertFalse(record.target_config)
                q = product_qualification(record.vendor, record.identifier)
                self.assertEqual(q["catalog_level"], 1)
                self.assertEqual(q["catalog_level_state"], "PROGRAMMING_CANDIDATE")
                self.assertEqual(q["state"], "CANDIDATE")
                self.assertTrue(q["selector_visible"])
                self.assertFalse(q["job_selectable"])
                self.assertFalse(q["execution_authorized"])
                observed = promotion.observe(record)
                self.assertEqual(observed["promotion_evidence_class"],
                                 EVIDENCE_BACKEND_CANDIDATE_ROUTE)
                self.assertEqual(observed["promotion_blocker"],
                                 BACKEND_CANDIDATE_NOT_PROVIDER_QUALIFIED)
