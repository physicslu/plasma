"""Host-only, negative-safe admission of 119 MCX A exact commercial ICPNs."""
from __future__ import annotations

from dataclasses import replace
import unittest

from plasma_web.device_catalog import DeviceCatalog, DeviceCatalogIntegrityError, get_default_device_catalog
from catalog.qualification.nxp_mcxa_route_evidence import (
    A18X_RM_SHA256, A18X_RM_URL, COHORT_SHA256, PROCESSORS_SHA256, WORKFLOW_SHA256,
    admitted_nxp_mcxa_official_programming_routes,
)
from catalog.qualification.programming_qualification import get_default_programming_qualification_registry


class McxaRouteEvidenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.catalog = get_default_device_catalog()

    def test_existing_routes_and_eight_exact_a18_orders_are_l1_only(self) -> None:
        routes = admitted_nxp_mcxa_official_programming_routes(self.catalog)
        registry = get_default_programming_qualification_registry()
        mcxa = [r for r in self.catalog.records
                if r.vendor == "NXP" and r.family == "MCX" and r.identifier.startswith("MCXA")]
        a18 = {"MCXA185VLH", "MCXA185VLL", "MCXA185VLQ", "MCXA185VPN",
               "MCXA186VLH", "MCXA186VLL", "MCXA186VLQ", "MCXA186VPN"}
        seen = set()
        self.assertEqual(len(mcxa), 119)
        self.assertEqual(len(WORKFLOW_SHA256), 64)
        self.assertEqual(len(PROCESSORS_SHA256), 64)
        self.assertEqual(len(COHORT_SHA256), 64)
        for row in mcxa:
            evidence = routes.lookup(row)
            self.assertIsNotNone(evidence)
            if row.identifier in a18:
                seen.add(row.identifier)
                self.assertEqual(evidence["route_source_url"], A18X_RM_URL)
                self.assertEqual(evidence["route_source_sha256"], A18X_RM_SHA256)
                self.assertEqual(evidence["applicability"], "EXACT_ICPN")
                self.assertIn("LPUART ISP", evidence["applicability_source"])
            else:
                self.assertEqual(evidence["route_source_sha256"], WORKFLOW_SHA256)
                self.assertEqual(evidence["applicability"], "VERIFIED_FAMILY")
            q = registry.describe("NXP", row.identifier)
            self.assertEqual(q["catalog_level"], 1)
            self.assertEqual(q["state"], "CANDIDATE")
            self.assertTrue(q["selector_visible"])
            self.assertFalse(q["job_selectable"])
            self.assertFalse(q["execution_authorized"])
            self.assertFalse(q["hardware_runtime_ready"])
        self.assertEqual(seen, a18)
        self.assertEqual(registry.describe("NXP", "K32L2A31VLH1A")["catalog_level"], 0)

    def test_source_and_cohort_tampering_fail_closed(self) -> None:
        base = list(self.catalog.records)
        target = next(i for i, row in enumerate(base) if row.identifier == "MCXA132VFM")
        row = base[target]
        for change in (
            {"source_authority": "https://example.invalid/part/MCXA132VFM"},
            {"source_reference": "unreviewed page"},
            {"base_device": "MCXA132"},
            {"target_config": "tcl/target/unreviewed.cfg"},
            {"mapping_status": "mapped"},
        ):
            with self.subTest(change=change):
                tampered = list(base)
                tampered[target] = replace(row, **change)
                catalog = DeviceCatalog(tampered, status="production")
                with self.assertRaises(DeviceCatalogIntegrityError):
                    admitted_nxp_mcxa_official_programming_routes(catalog)
        a18idx = next(i for i, row in enumerate(base) if row.identifier == "MCXA185VLH")
        tampered = list(base)
        tampered[a18idx] = replace(base[a18idx], source_reference="unreviewed page")
        with self.assertRaisesRegex(DeviceCatalogIntegrityError, "unproven identity/route"):
            admitted_nxp_mcxa_official_programming_routes(DeviceCatalog(tampered, status="production"))
        trimmed = [r for r in base if r.identifier != "MCXA132VFM"]
        with self.assertRaisesRegex(DeviceCatalogIntegrityError, "119 exact"):
            admitted_nxp_mcxa_official_programming_routes(DeviceCatalog(trimmed, status="production"))


if __name__ == "__main__":
    unittest.main()
