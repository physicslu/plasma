from dataclasses import replace
from pathlib import Path
import os
import tempfile
import unittest
from unittest.mock import patch

from catalog_admission_expectations import (
    assert_frozen_l1_selector, copy_verified_selector_fixture, frozen_route_catalog,
)
from plasma_web.device_catalog import DeviceCatalog, DeviceCatalogIntegrityError
from catalog.qualification.programming_qualification import (
    admitted_nxp_mpc5747c_programming_routes,
)

PROVIDER_ID = "pemicro-progppcnexus-qorivva-jtag-research"
from software.python.tests.product_catalog_fixture import product_qualification


class MPC5747CL1AdmissionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = frozen_route_catalog("../research/nxp-mpc5747c-15-commercial-l1-v1.csv")
        cls.rows = list(cls.catalog.records)
        cls.expected = {row.identifier for row in cls.rows}
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        db = Path(temporary.name) / "selector.sqlite3"
        copy_verified_selector_fixture(db)
        env = patch.dict(os.environ, {"PLASMA_CATALOG_SQLITE_DB": str(db)})
        env.start()
        cls.addClassCleanup(env.stop)

    def test_exact_programming_candidates_are_not_openocd_or_job_routes(self):
        self.assertEqual(len(self.expected), 15)
        self.assertEqual({r.identifier for r in self.rows}, self.expected)
        self.assertEqual(len({r.base_device for r in self.rows}), 1)
        routes = admitted_nxp_mpc5747c_programming_routes(self.catalog)
        for row in self.rows:
            q = product_qualification("NXP", row.identifier)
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
        assert_frozen_l1_selector(self, "NXP MPC5747C", self.expected)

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
