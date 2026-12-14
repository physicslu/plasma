from __future__ import annotations

from catalog_admission_expectations import nxp_lpc111x_l2_keys, manifest_count, nxp_l1_count

import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from catalog.catalog_engineering_repository import publish_product_catalog
from plasma_web.device_catalog import default_catalog_manifest_path
from catalog.qualification.programming_qualification import get_default_programming_qualification_registry
from plasma_web.device_catalog import get_default_device_catalog
from plasma_web.legacy_device_selector import _device_search_payload
from catalog.qualification.nxp_manufacturer_device_evidence import (
    EVIDENCE_RELATIVE_PATH,
    NXPManufacturerDeviceEvidence,
    NXPManufacturerDeviceEvidenceError,
    _root,
    get_default_nxp_manufacturer_device_evidence,
)


class NXPManufacturerDeviceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.catalog = get_default_device_catalog()
        cls.evidence = get_default_nxp_manufacturer_device_evidence()
        cls.nxp = [r for r in cls.catalog.records if r.vendor == "NXP"]
        cls.new = [r for r in cls.nxp if r.family in {"MCX", "K32L2"}]
        # Offline test fixture: runtime Selector always consumes a qualified SQLite revision.
        cls._sqlite_temporary = tempfile.TemporaryDirectory(prefix="plasma-selector-regression-")
        cls.addClassCleanup(cls._sqlite_temporary.cleanup)
        database = Path(cls._sqlite_temporary.name) / "catalog.sqlite3"
        publish_product_catalog(default_catalog_manifest_path(), database, actor="catalog-test")
        cls._sqlite_environment = patch.dict(os.environ, {"PLASMA_CATALOG_SQLITE_DB": str(database)})
        cls._sqlite_environment.start()
        cls.addClassCleanup(cls._sqlite_environment.stop)

    def test_bounded_212_admitted_exact_and_source_verified(self) -> None:
        self.assertEqual(self.catalog.size, manifest_count())
        self.assertEqual(self.evidence.size, 212)
        self.assertEqual(len(self.nxp), manifest_count("NXP"))
        self.assertEqual(len(self.new), 212)
        self.assertEqual(sum(r.family == "MCX" for r in self.new), 196)
        self.assertEqual(sum(r.family == "K32L2" for r in self.new), 16)
        payloads = [self.evidence.resolve_exact(r) for r in self.new]
        self.assertTrue(all(p is not None for p in payloads))
        self.assertEqual(sum(p["operating_vdd_v"] is not None for p in payloads), 208)
        self.assertEqual(sum(p["operating_vdd_v"] is None for p in payloads), 4)
        for p in payloads:
            self.assertEqual(p["status"], "manufacturer_device_partial_evidence")
            self.assertEqual(p["manufacturer"], "NXP")
            self.assertIn(p["family"], {"MCX", "K32L2"})
            self.assertEqual(p["base_device"], p["icpn"])
            self.assertEqual(p["evidence"]["exact_url"],
                             "https://www.nxp.com/part/" + p["icpn"])
            self.assertTrue(p["ram_size"].endswith(" kB"))
            self.assertIn("io_supply", p["unknown_fields"])
            self.assertIn("vdda", p["unknown_fields"])
            self.assertIsNone(p["io_supply_v"])
            self.assertIsNone(p["vdda_v"])
            self.assertFalse(p["manufacturer_device_full_profile_complete"])
            self.assertFalse(p["programming_profile_authority"])
            self.assertFalse(p["hardware_runtime_ready"])
            self.assertFalse(p["physical_programming_qualified"])

    def test_existing_st_and_kl25_are_not_silently_assigned_nxp_metadata(self) -> None:
        self.assertIsNone(self.evidence.resolve_exact(
            self.catalog.resolve("NXP", "MKL25Z128VFM4")))
        st = next(r for r in self.catalog.records if r.vendor == "STMicroelectronics")
        self.assertIsNone(self.evidence.resolve_exact(st))

    def test_metadata_cannot_cross_exact_catalog_identity_or_route(self) -> None:
        record = self.new[0]
        with self.assertRaisesRegex(NXPManufacturerDeviceEvidenceError, "Package|package"):
            self.evidence.resolve_exact(replace(record, package="FAKE"))
        with self.assertRaisesRegex(NXPManufacturerDeviceEvidenceError, "backend route"):
            self.evidence.resolve_exact(replace(record, target_config="tcl/target/fictional.cfg"))
        with self.assertRaisesRegex(NXPManufacturerDeviceEvidenceError, "not a Production"):
            self.evidence.resolve_exact(replace(record, production_admitted=False))
        with self.assertRaisesRegex(NXPManufacturerDeviceEvidenceError, "source_authority"):
            self.evidence.resolve_exact(replace(record, source_authority="https://bad.example/"))

    def test_evidence_tampering_fails_closed_before_any_lookup(self) -> None:
        original = (_root() / EVIDENCE_RELATIVE_PATH).read_bytes()
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "evidence.csv"
            path.write_bytes(original.replace(b"K32L2A31VLH1A", b"K32L2A31VLH1B", 1))
            with self.assertRaisesRegex(NXPManufacturerDeviceEvidenceError, "Git blob changed"):
                NXPManufacturerDeviceEvidence.from_file(path)

    def test_customer_selector_hides_nxp_level0_and_keeps_level1_routes(self) -> None:
        payload = _device_search_payload("NXP", 100)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["levels"], [1, 2, 3])
        self.assertLess(payload["catalog_size"], self.catalog.size)
        self.assertEqual(payload["total_count"], nxp_l1_count())
        self.assertEqual(len(payload["results"]), 100)
        for item in payload["results"]:
            record = self.catalog.resolve("NXP", item["identifier"])
            self.assertIsNotNone(record)
            self.assertEqual(item["family"], record.family)
            promoted = item["identifier"] in nxp_lpc111x_l2_keys()
            self.assertEqual(item["catalog_level"], 2 if promoted else 1)
            self.assertEqual(item["catalog_level_state"], "PROGRAMMABLE" if promoted else "PROGRAMMING_CANDIDATE")
            self.assertIs(item["job_selectable"], promoted)
            if item["family"] == "MCX":
                self.assertEqual(item["nxp_manufacturer_device_profile"]["icpn"], item["identifier"])
                self.assertFalse(item["nxp_manufacturer_device_profile"]["programming_profile_authority"])
            else:
                self.assertIsNone(item["nxp_manufacturer_device_profile"])
            self.assertIsNone(item["selected_profile"])
            self.assertEqual(item["physical_validation"]["ppu_status"], "no_evidence")

        # The 212 MCX/K32L2 exact identities remain admitted; only the
        # reviewed 119 MCX A and 31 MCX N route candidates enter L1, not K32L2.
        self.assertEqual(sum(r.family in {"MCX", "K32L2"} for r in self.nxp), 212)

    def test_historical_discovery_still_requires_independent_admission(self) -> None:
        from catalog.catalog_engineering_repository import (
            _accepted_identity_digest, _read_accepted_results, _validate_exact_identity_source,
        )
        from catalog.qualification.backend_source_reference import load_pinned_upstream
        from catalog.qualification.data_qualification import locked_csv
        from plasma_web.device_catalog import DeviceCatalogIntegrityError

        root = _root()
        candidates = locked_csv(root, "data/device-catalog/research/nxp-new-148-active-discovery-v5.csv",
                                "6dd73128a55cf1fef70c75fdb02059d0d6429cfa")
        self.assertEqual(len(candidates), 148)
        accepted = _read_accepted_results(default_catalog_manifest_path(), self.catalog)
        engine = load_pinned_upstream(root)
        self.assertIsNotNone(engine)
        for exact, candidate in candidates.items():
            with self.subTest(exact=exact):
                self.assertEqual(candidate["production_catalog_authorized"], "false")
                self.assertEqual(candidate["programming_profile_qualified"], "false")
                current = self.catalog.resolve("NXP", exact)
                result = accepted.get(("nxp", exact.casefold()))
                if result is None:
                    self.assertIsNone(current)
                    continue
                self.assertIsNotNone(current)
                self.assertEqual(result[:3], (exact, current.family.casefold(),
                                              _accepted_identity_digest(current)))
                _validate_exact_identity_source(current, None, {"nxp.com"}, set(), engine)
                self.assertTrue(current.mapping_status == "mapped" or result[3]["binding"])
                self.assertGreaterEqual(result[4]["catalog_level"], 1)
                self.assertIs(result[4]["execution_authorized"], False)

        witness = self.catalog.resolve("NXP", "LPC822M101JDH20J")
        _validate_exact_identity_source(witness, None, {"nxp.com"}, set(), engine)
        with self.assertRaisesRegex(DeviceCatalogIntegrityError, "manufacturer identity"):
            _validate_exact_identity_source(replace(witness, source_reference=""), None,
                                            {"nxp.com"}, set(), engine)
        with self.assertRaisesRegex(DeviceCatalogIntegrityError, "version-pinned route"):
            wrong_pin = witness.source_reference.replace(engine["source_commit"], "0" * 40)
            _validate_exact_identity_source(replace(witness, source_reference=wrong_pin), None,
                                            {"nxp.com"}, set(), engine)


if __name__ == "__main__":
    unittest.main()
