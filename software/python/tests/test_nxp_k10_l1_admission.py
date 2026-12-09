from dataclasses import replace
from pathlib import Path
import csv
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from plasma_web.catalog_sqlite_repository import CatalogSqliteShadowRepository
from plasma_web.device_catalog import DeviceCatalog, DeviceCatalogIntegrityError, default_catalog_manifest_path, get_default_device_catalog
from plasma_web.legacy_device_selector import _device_search_payload
from plasma_web.nxp_k10_route_evidence import PROVIDER_ID, admitted_nxp_k10_programming_routes
from plasma_web.programming_qualification import get_default_programming_qualification_registry


class K10L1AdmissionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = get_default_device_catalog()
        cls.qual = get_default_programming_qualification_registry()
        manifest = default_catalog_manifest_path()
        with (manifest.parent / "../research/nxp-k10-64-commercial-l1-v1.csv").open() as source:
            cls.expected = {r["icpn"] for r in csv.DictReader(source)}
        cls.rows = [r for r in cls.catalog.records if (r.vendor, r.family) == ("NXP", "K10")]
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        db = Path(temporary.name) / "selector.sqlite3"
        CatalogSqliteShadowRepository(db).import_verified_manifest(manifest, qualification_registry=cls.qual)
        env = patch.dict(os.environ, {"PLASMA_CATALOG_SQLITE_DB": str(db)})
        env.start()
        cls.addClassCleanup(env.stop)

    def test_l1_pemicro_remains_separate_from_exact_source_only_l2(self):
        self.assertEqual(len(self.expected), 64)
        self.assertEqual({r.identifier for r in self.rows}, self.expected)
        self.assertEqual(len({r.base_device for r in self.rows}), 14)
        routes = admitted_nxp_k10_programming_routes(self.catalog)
        for row in self.rows:
            q = self.qual.describe("NXP", row.identifier)
            e = routes.lookup(row)
            self.assertEqual(row.mapping_status, "no_mapping")
            self.assertFalse(row.target_config)
            self.assertEqual(e["provider_id"], PROVIDER_ID)
            self.assertIn(".arp", e["applicability_source"])
            self.assertFalse(e["executable"])
            promoted = row.base_device in {"K10DX32M5", "K10DX64M5", "K10DX128M5"}
            self.assertEqual(q["catalog_level"], 2 if promoted else 1)
            self.assertEqual(q["catalog_level_state"], "PROGRAMMABLE" if promoted else "PROGRAMMING_CANDIDATE")
            self.assertEqual(q["state"], "SUPPORTED" if promoted else "CANDIDATE")
            self.assertTrue(q["selector_visible"])
            self.assertEqual(q["job_selectable"], promoted)
            if promoted:
                self.assertEqual(q["provider"]["target_config"], "tcl/target/kx.cfg")
                self.assertEqual(q["registry_id"], "plasma-openocd-nxp-k10-m50-dx-5088-v1")
                self.assertEqual(set(q["operations"]), {"probe", "erase", "program", "read", "verify"})
                self.assertFalse(q["installed_runtime_attested"] or q["physical_programming_qualified"])
                g = q["programming"]["flash_geometry"]
                self.assertEqual((g["main_flash_start"], g["erase_unit_bytes"], g["program_unit_bytes"]),
                                 ("0x00000800", 1024, 4))
                ss, = g["variants"]
                self.assertEqual(ss["bank_mode"], "single")
                self.assertEqual([s["logical_index"] for s in ss["sectors"]],
                                 list(range(2, int(row.flash_size.split()[0]))))
                self.assertEqual(g["main_flash_size_bytes"], int(row.flash_size.split()[0]) * 1024 - 2048)
                self.assertIn("4N86B", " ".join(q["programming"]["backend_constraints"]))
            self.assertFalse(q["execution_authorized"])

    def test_public_selector_round_trip_and_exact_job_filter(self):
        observed = set()
        for offset in (0,):
            found = _device_search_payload("NXP K10", 100, offset)
            self.assertEqual(found["total_count"], 64)
            for item in found["results"]:
                row = self.catalog.resolve("NXP", item["identifier"])
                promoted = row.base_device in {"K10DX32M5", "K10DX64M5", "K10DX128M5"}
                self.assertEqual(item["catalog_level"], 2 if promoted else 1)
                self.assertEqual(item["job_selectable"], promoted)
                observed.add(item["identifier"])
        self.assertEqual(observed, self.expected)
        self.assertEqual(_device_search_payload("NXP K10", 100, levels=(2, 3))["total_count"], 15)

    def test_qualification_source_lock_and_exact_exclusions(self):
        from plasma_web import programming_qualification as mod
        root = default_catalog_manifest_path().parents[3]
        doc = json.loads((root / mod._K10DX_PACKET).read_text())
        self.assertEqual(len(doc["rows"]), 15)
        self.assertTrue(doc["scope"]["flexram_ordinary_ready_required"])
        self.assertFalse(doc["execution_authorized"] or doc["physical_programming_qualified"])
        self.assertEqual(self.qual.describe("NXP", "MK10DN128VFM5")["catalog_level"], 1)
        self.assertNotEqual(self.qual.describe("NXP", "MK10DX128M5")["catalog_level"], 2)
        with patch.object(mod, "_K10DX_PACKET_BLOB", "0" * 40):
            with self.assertRaisesRegex(DeviceCatalogIntegrityError, "K10 M50 DX source lock drift"):
                mod._NxpK10M50DxSourceOnlyProvider(self.catalog, root)

    def test_drop_duplicate_tamper_fail_closed(self):
        for records in (
            self.rows[:-1],
            [*self.rows[:-1], self.rows[0]],
            [replace(self.rows[0], package="unreviewed"), *self.rows[1:]],
            [replace(self.rows[0], flash_size="4096 KiB"), *self.rows[1:]],
            [replace(self.rows[0], target_config="target/not-verified.cfg"), *self.rows[1:]],
        ):
            with self.assertRaises(DeviceCatalogIntegrityError):
                admitted_nxp_k10_programming_routes(DeviceCatalog(records, status="production"))


if __name__ == "__main__":
    unittest.main()
