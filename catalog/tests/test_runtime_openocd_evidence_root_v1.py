"""Installed-wheel regression for ST H5/C5 source-only display metadata.

Requires canonical full checkout in normal tests; tests never touch PPU/HIL.
Production exact ICPNs and software execution policy stay independent.
"""
from __future__ import annotations

from catalog_admission_expectations import (
    copy_verified_selector_fixture, mapped_count, nxp_l1_count, nxp_lpc111x_l2_keys,
)

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import catalog.qualification.nxp_manufacturer_device_evidence as evidence_module
from plasma_web.device_catalog import DEVICE_CATALOG_MANIFEST_ENV, DeviceCatalogIntegrityError, get_default_device_catalog
from plasma_web.legacy_device_selector import _device_search_payload
from software.python.tests.product_catalog_fixture import product_level_counts
from catalog.qualification.backend_candidate_registry import (
    ROOT as CANDIDATE_ROOT,
    get_default_backend_candidate_registry,
)
from catalog.qualification.backend_source_reference import (
    ROOT as SOURCE_ROOT,
    default_pinned_upstream,
)
from catalog.qualification.openocd_provider_registry import (
    ROOT as PROVIDER_ROOT,
    get_default_openocd_provider_registry,
)
from plasma_web.runtime_evidence_root import (
    RUNTIME_EVIDENCE_ROOT_ENV,
    default_runtime_evidence_root,
    source_files_available,
)

REPO = Path(__file__).resolve().parents[2]


class OpenOCDEvidenceRootTests(unittest.TestCase):
    def test_legacy_module_roots_are_same_canonical_checkout_not_venv(self) -> None:
        root = default_runtime_evidence_root()
        self.assertEqual(root, REPO)
        self.assertEqual((CANDIDATE_ROOT, SOURCE_ROOT, PROVIDER_ROOT), (REPO,) * 3)
        self.assertNotIn("site-packages", str(root))

    def test_all_source_only_providers_available_without_upgrading_backend(self) -> None:
        # Installed-wheel regression explicitly provisions an OFFLINE SQLite
        # snapshot; source-only evidence is metadata, never a runtime fallback.
        temporary = tempfile.TemporaryDirectory(prefix="plasma-source-only-sqlite-")
        self.addCleanup(temporary.cleanup)
        database = Path(temporary.name) / "catalog.sqlite3"
        copy_verified_selector_fixture(database)
        environment = patch.dict(os.environ, {"PLASMA_CATALOG_SQLITE_DB": str(database)})
        environment.start()
        self.addCleanup(environment.stop)
        candidates = get_default_backend_candidate_registry()
        providers = get_default_openocd_provider_registry()
        upstream = default_pinned_upstream()
        self.assertEqual(candidates.size, 362)
        self.assertTrue(candidates.evidence_available)
        self.assertIsNotNone(providers)
        assert providers is not None
        self.assertEqual(providers.inventory, {
            "plasma-openocd": mapped_count(),
            "openocd-st-h5-research": 190,
            "openocd-st-c5-stldr-research": 172,
        })
        self.assertIsNotNone(upstream)
        self.assertEqual(upstream["source_commit"], "5088db4c9154ca833c6d558381074b33672e127a")
        for exact, provider_id in (
            ("STM32H503CBT6", "openocd-st-h5-research"),
            ("STM32C531CBT6", "openocd-st-c5-stldr-research"),
        ):
            with self.subTest(part=exact):
                search = _device_search_payload(exact, limit=1)
                level_counts = product_level_counts()
                self.assertEqual(
                    search["catalog_size"],
                    sum(level_counts[str(level)] for level in (1, 2, 3)),
                )
                self.assertEqual(search["count"], 1)
                row = search["results"][0]
                self.assertEqual(row["icpn"], exact)
                self.assertEqual(row["backend"]["mapping_status"], "no_mapping")
                self.assertEqual(row["backend_candidate"]["provider_id"], provider_id)
                self.assertEqual(row["backend_source_reference"]["provider_id"], provider_id)
                self.assertEqual([p["provider_id"] for p in row["backend_providers"]], [provider_id])
                self.assertFalse(row["backend_candidate"]["production_binding_authorized"])
                self.assertFalse(row["backend_candidate"]["hardware_runtime_ready"])
                for provider in row["backend_providers"]:
                    self.assertFalse(provider["executable"])
                    self.assertFalse(provider["hardware_runtime_ready"])
                    self.assertFalse(provider["production_write_authorized"])
                    self.assertIsNone(provider["installed_binary_sha256"])
                self.assertEqual(row["physical_validation"]["socket_status"], "no_evidence")
        nxp = _device_search_payload("NXP", limit=1)
        self.assertEqual(nxp["levels"], [1, 2, 3])
        self.assertEqual(nxp["total_count"], nxp_l1_count())

    def test_explicit_empty_and_partially_missing_roots_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.dict(os.environ, {RUNTIME_EVIDENCE_ROOT_ENV: str(root)}):
                self.assertEqual(default_runtime_evidence_root(), root)
                with self.assertRaisesRegex(DeviceCatalogIntegrityError, "incomplete OpenOCD"):
                    source_files_available(root, ("release/plasma-openocd-engine.json",))
                release = root / "release/plasma-openocd-engine.json"
                release.parent.mkdir()
                release.write_text("{}", encoding="utf-8")
                with self.assertRaisesRegex(DeviceCatalogIntegrityError, "incomplete OpenOCD"):
                    source_files_available(root, (
                        "release/plasma-openocd-engine.json",
                        "data/device-catalog/research/st-h5-offline-flash-matrix-v1.json",
                    ))

    def test_relative_root_rejected_and_custom_manifest_requires_explicit_evidence_root(self) -> None:
        with patch.dict(os.environ, {RUNTIME_EVIDENCE_ROOT_ENV: "./research"}, clear=False):
            with self.assertRaisesRegex(DeviceCatalogIntegrityError, "absolute path"):
                default_runtime_evidence_root()
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ, {"PLASMA_DEVICE_CATALOG_MANIFEST": str(Path(tmp) / "catalog.json")},
        ):
            with patch.dict(os.environ, {RUNTIME_EVIDENCE_ROOT_ENV: ""}):
                self.assertIsNone(default_runtime_evidence_root())
                self.assertFalse(source_files_available(None, ("release/plasma-openocd-engine.json",)))

    def test_legitimate_slim_bundle_has_no_fake_research_information(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.dict(os.environ, {RUNTIME_EVIDENCE_ROOT_ENV: ""}):
                self.assertFalse(source_files_available(root, (
                    "release/plasma-openocd-engine.json",
                    "data/device-catalog/research/st-h5-c5-runtime-gap-v1.json",
                )))
            f = root / "release/plasma-openocd-engine.json"
            f.parent.mkdir()
            f.write_text("{}", encoding="utf-8")
            with patch.dict(os.environ, {RUNTIME_EVIDENCE_ROOT_ENV: ""}):
                with self.assertRaisesRegex(DeviceCatalogIntegrityError, "incomplete OpenOCD"):
                    source_files_available(root, (
                        "release/plasma-openocd-engine.json",
                        "data/device-catalog/research/st-h5-c5-runtime-gap-v1.json",
                    ))

_NO_SOFTWARE_QUALIFICATION = r"""
import sys
def forbid_qualification(event, args):
    if event == "import" and args[0] in {
        "catalog.qualification.programming_qualification",
        "catalog.qualification.openocd_software_qualification",
        "catalog.qualification.openocd_provider_registry",
    }:
        raise AssertionError("Product packaging imported software qualification: " + args[0])
sys.addaudithook(forbid_qualification)
"""
_XL_DOCUMENTARY_REVIEW = "docs/architecture/stm32f103-high-xl-l2-data-only-gap-audit-20261127.md"


class PackagedCatalogExportRootTests(unittest.TestCase):
    """The actual Git export must retain locked documentary input, without requalifying."""

    @staticmethod
    def _export(destination: Path):
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "control_station_runtime_evidence_root", REPO / "controller" / "packaging" / "tools" / "control-station-runtime.py")
        assert spec and spec.loader
        packager = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(packager)
        packager._export_canonical_catalog(REPO, destination)
        return packager

    @staticmethod
    def _publish(root: Path, packager):
        import subprocess
        import sys

        return subprocess.run(
            [sys.executable, "-I", "-B", "-c", _NO_SOFTWARE_QUALIFICATION + packager._PUBLISH_CATALOG,
             str(root), packager._python_source_roots(REPO, research=True), str(root / "product.sqlite3")],
            cwd=root, capture_output=True, text=True, timeout=300,
        )

    def test_catalog_publishes_from_packaged_git_data_without_software_qualification(self) -> None:
        import json

        from plasma_web.catalog_sqlite_repository import CatalogSqliteShadowRepository
        from plasma_web.device_catalog import get_default_device_catalog

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            completed = self._publish(root, self._export(root))
            self.assertEqual(completed.returncode, 0, completed.stderr[-2000:])
            revision = json.loads(completed.stdout)["revision_sha256"]
            snapshot = CatalogSqliteShadowRepository(root / "product.sqlite3").read_product_snapshot(
                expected_revision=revision)
            self.assertEqual(snapshot.catalog.size, get_default_device_catalog().size)
            self.assertTrue(all(q["execution_authorized"] is False for q in snapshot.qualifications.values()))

    def test_export_missing_locked_documentary_review_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            packager = self._export(root)
            review = root / _XL_DOCUMENTARY_REVIEW
            self.assertTrue(review.is_file())
            review.unlink()
            completed = self._publish(root, packager)
            self.assertFalse((root / "product.sqlite3").exists())
            self.assertNotEqual(completed.returncode, 0)
            self.assertIn(Path(_XL_DOCUMENTARY_REVIEW).name, completed.stderr)


class NXPInstalledWheelDataRootTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # Offline test fixture: runtime Selector always consumes a qualified SQLite revision.
        cls._sqlite_temporary = tempfile.TemporaryDirectory(prefix="plasma-selector-regression-")
        cls.addClassCleanup(cls._sqlite_temporary.cleanup)
        database = Path(cls._sqlite_temporary.name) / "catalog.sqlite3"
        copy_verified_selector_fixture(database)
        cls._sqlite_environment = patch.dict(os.environ, {"PLASMA_CATALOG_SQLITE_DB": str(database)})
        cls._sqlite_environment.start()
        cls.addClassCleanup(cls._sqlite_environment.stop)

    def test_explicit_manifest_anchors_source_regardless_of_installed_python_module(self) -> None:
        root = Path(__file__).resolve().parents[2]
        manifest = root / "data/device-catalog/production/icpn-v1-manifest.json"
        self.assertTrue(manifest.is_file())
        virtual_module = (
            root / ".venv/lib/python3.12/site-packages/plasma_web/nxp_manufacturer_device_evidence.py"
        )
        with patch.dict(os.environ, {DEVICE_CATALOG_MANIFEST_ENV: str(manifest)}):
            with patch.object(evidence_module, "__file__", str(virtual_module)):
                self.assertEqual(evidence_module._root(), root)
                registry = evidence_module.NXPManufacturerDeviceEvidence.from_file(
                    evidence_module._root() / evidence_module.EVIDENCE_RELATIVE_PATH
                )
                self.assertEqual(registry.size, 212)
                self.assertNotIn(".venv/lib/data", str(evidence_module._root()))

    def test_missing_relocated_source_is_not_replaced_with_guess_or_research_row(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            fake_manifest = (
                Path(temp) / "data/device-catalog/production/icpn-v1-manifest.json"
            )
            with patch.dict(os.environ, {DEVICE_CATALOG_MANIFEST_ENV: str(fake_manifest)}):
                with self.assertRaisesRegex(
                    evidence_module.NXPManufacturerDeviceEvidenceError,
                    "cannot load official NXP manufacturer evidence",
                ):
                    evidence_module.NXPManufacturerDeviceEvidence.from_file(
                        evidence_module._root() / evidence_module.EVIDENCE_RELATIVE_PATH
                    )

    def test_nxp_customer_selector_exposes_routes_but_hides_level0_identity(self) -> None:
        found = _device_search_payload("NXP", limit=100)
        self.assertEqual(found["levels"], [1, 2, 3])
        self.assertEqual(found["total_count"], nxp_l1_count())
        self.assertTrue(found["results"])
        self.assertTrue(all(item["vendor"] == "NXP" for item in found["results"]))
        catalog = get_default_device_catalog()
        for item in found["results"]:
            record = catalog.resolve("NXP", item["identifier"])
            self.assertIsNotNone(record)
            self.assertEqual(item["family"], record.family)
        self.assertTrue(all(item["catalog_level"] == (2 if item["identifier"] in nxp_lpc111x_l2_keys() else 1)
                            for item in found["results"]))

        # The new A18 route is visible as L1; an unrelated NXP L0 stays hidden.
        mcx = _device_search_payload("MCXA132VFM", limit=1)
        self.assertEqual(mcx["count"], 1)
        self.assertEqual(mcx["total_count"], 1)
        a18 = _device_search_payload("MCXA185VLH", limit=1)
        self.assertEqual(a18["total_count"], 1)
        self.assertEqual(a18["results"][0]["catalog_level"], 1)
        self.assertFalse(a18["results"][0]["job_selectable"])
        k32 = _device_search_payload("K32L2A31VLH1A", limit=1)
        self.assertEqual(k32["total_count"], 1)
        self.assertEqual(k32["results"][0]["catalog_level"], 1)
        self.assertFalse(k32["results"][0]["job_selectable"])
        self.assertEqual(_device_search_payload("MCXE245VLH", limit=1)["total_count"], 0)


if __name__ == "__main__":
    unittest.main()
