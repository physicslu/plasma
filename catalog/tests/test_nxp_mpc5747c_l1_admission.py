from dataclasses import replace
from pathlib import Path
import csv
import os
import tempfile
import unittest
from unittest.mock import patch

from catalog_admission_expectations import qualification_rows
from catalog.catalog_engineering_repository import publish_product_catalog
from plasma_web.device_catalog import DeviceCatalog, DeviceCatalogIntegrityError, default_catalog_manifest_path, get_default_device_catalog
from plasma_web.legacy_device_selector import _device_search_payload
from catalog.qualification.programming_qualification import (
    admitted_nxp_mpc5747c_programming_routes,
    get_default_programming_qualification_registry,
)

PROVIDER_ID = "pemicro-progppcnexus-qorivva-jtag-research"


class MPC5747CL1AdmissionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = get_default_device_catalog()
        cls.qual = get_default_programming_qualification_registry()
        manifest = default_catalog_manifest_path()
        with (manifest.parent / "../research/nxp-mpc5747c-15-commercial-l1-v1.csv").open() as source:
            cls.expected = {r["icpn"] for r in csv.DictReader(source)}
        cls.rows = [r for r in cls.catalog.records if (r.vendor, r.family) == ("NXP", "MPC5747C")]
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        db = Path(temporary.name) / "selector.sqlite3"
        publish_product_catalog(manifest, db, actor="catalog-test")
        env = patch.dict(os.environ, {"PLASMA_CATALOG_SQLITE_DB": str(db)})
        env.start()
        cls.addClassCleanup(env.stop)

    def test_exact_programming_candidates_are_not_openocd_or_job_routes(self):
        self.assertEqual(len(self.expected), 15)
        self.assertEqual({r.identifier for r in self.rows}, self.expected)
        self.assertEqual(len({r.base_device for r in self.rows}), 1)
        routes = admitted_nxp_mpc5747c_programming_routes(self.catalog)
        for row in qualification_rows(self.rows):
            q = self.qual.describe("NXP", row.identifier)
            e = routes.lookup(row)
            self.assertEqual(row.mapping_status, "no_mapping")
            self.assertFalse(row.target_config)
            self.assertEqual(e["provider_id"], PROVIDER_ID)
            self.assertIn(".pcp", e["applicability_source"])
            self.assertFalse(e["executable"])
            self.assertEqual(q["catalog_level"], 1)
            self.assertEqual(q["catalog_level_state"], "PROGRAMMING_CANDIDATE")
            self.assertEqual(q["state"], "CANDIDATE")
            self.assertTrue(q["selector_visible"])
            self.assertFalse(q["job_selectable"])
            self.assertFalse(q["execution_authorized"])

    def test_public_selector_round_trip_and_job_filter_exclusion(self):
        observed = set()
        for offset in (0,):
            found = _device_search_payload("NXP MPC5747C", 100, offset)
            self.assertEqual(found["total_count"], 15)
            for item in found["results"]:
                self.assertEqual(item["catalog_level"], 1)
                self.assertFalse(item["job_selectable"])
                observed.add(item["identifier"])
        self.assertEqual(observed, self.expected)
        self.assertEqual(_device_search_payload("NXP MPC5747C", 100, levels=(2, 3))["total_count"], 0)

    def test_drop_duplicate_tamper_fail_closed(self):
        for records in (
            self.rows[:-1],
            [*self.rows[:-1], self.rows[0]],
            [replace(self.rows[0], package="unreviewed"), *self.rows[1:]],
            [replace(self.rows[0], flash_size="4096 KiB"), *self.rows[1:]],
            [replace(self.rows[0], target_config="target/not-verified.cfg"), *self.rows[1:]],
        ):
            with self.assertRaises(DeviceCatalogIntegrityError):
                admitted_nxp_mpc5747c_programming_routes(DeviceCatalog(records, status="production"))


if __name__ == "__main__":
    unittest.main()
