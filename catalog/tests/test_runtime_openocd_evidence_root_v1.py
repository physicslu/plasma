"""Installed-wheel regression for ST H5/C5 source-only display metadata.

Requires canonical full checkout in normal tests; tests never touch PPU/HIL.
Production exact ICPNs and software execution policy stay independent.
"""
from __future__ import annotations

from catalog_admission_expectations import mapped_count, nxp_l1_count

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from catalog.catalog_engineering_repository import publish_product_catalog
from plasma_web.device_catalog import DeviceCatalogIntegrityError, default_catalog_manifest_path
from plasma_web.legacy_device_selector import _device_search_payload
from catalog.qualification.programming_qualification import get_default_programming_qualification_registry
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
        publish_product_catalog(default_catalog_manifest_path(), database, actor="catalog-test")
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
                level_counts = get_default_programming_qualification_registry().summary["catalog_level_counts"]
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

    def test_render_start_uses_product_projection_and_checks_metadata_before_public_start(self) -> None:
        script = (REPO / "demo/tools/render-start.sh").read_text(encoding="utf-8")
        self.assertIn('unset PLASMA_DEVICE_CATALOG_MANIFEST PLASMA_IC_SUPPORT_ROOT PLASMA_RUNTIME_EVIDENCE_ROOT', script)
        self.assertNotIn('PLASMA_CATALOG_PRODUCT_ONLY', script)
        self.assertNotIn("get_default_backend_candidate_registry()", script)
        self.assertNotIn("get_default_openocd_provider_registry()", script)
        self.assertIn("STM32H503CBT6", script)
        self.assertIn("STM32C531CBT6", script)
        self.assertIn('if nxp_search.get("total_count", 0) < 1', script)


_PACKAGED_REGISTRIES = r"""
import json, os, sys
root, research_root, python_root = sys.argv[1], sys.argv[2], sys.argv[3]
sys.path[:0] = [research_root, python_root]
os.environ["PLASMA_DEVICE_CATALOG_MANIFEST"] = os.path.join(
    root, "data", "device-catalog", "production", "icpn-v1-manifest.json")
os.environ["PLASMA_IC_SUPPORT_ROOT"] = os.path.join(root, "data", "ic-support")
os.environ["PLASMA_RUNTIME_EVIDENCE_ROOT"] = root
from catalog.qualification.programming_qualification import get_default_programming_qualification_registry
from catalog.qualification.openocd_software_qualification import get_default_openocd_software_qualification_registry
from catalog.qualification.openocd_provider_registry import get_default_openocd_provider_registry
from catalog.qualification.physical_compatibility import get_default_physical_compatibility_registry
from catalog.qualification.family_ready import get_default_family_ready_registry
from catalog.qualification.nxp_kl25_qualification import get_default_nxp_kl25_qualification_provider
loaded = {
    "programming": get_default_programming_qualification_registry(),
    "openocd_software": get_default_openocd_software_qualification_registry(),
    "openocd_provider": get_default_openocd_provider_registry(),
    "physical_compatibility": get_default_physical_compatibility_registry(),
    "family_ready": get_default_family_ready_registry(),
    "nxp_kl25": get_default_nxp_kl25_qualification_provider(),
}
print(json.dumps({name: type(value).__name__ for name, value in loaded.items()}))
"""
_XL_DOCUMENTARY_REVIEW = "docs/architecture/stm32f103-high-xl-l2-data-only-gap-audit-20261127.md"


class PackagedCatalogExportRootTests(unittest.TestCase):
    """The Control Station Catalog export must hold every file the loaders read.

    controller/packaging/tools/control-station-runtime.py exports only CATALOG_TREES via git
    archive; its full Selector trace runs only in the manual packaging suite.
    #1551 locked a docs/architecture review outside that export and broke every
    runtime build without failing ordinary CI. Build the root-reading registries
    against the export with an explicit evidence root (missing files fail
    closed instead of looking like a slim bundle).
    """

    @staticmethod
    def _export(destination: Path) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "control_station_runtime_evidence_root", REPO / "controller" / "packaging" / "tools" / "control-station-runtime.py")
        assert spec and spec.loader
        packager = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(packager)
        packager._export_canonical_catalog(REPO, destination)

    @staticmethod
    def _load_registries(root: Path):
        import subprocess
        import sys

        return subprocess.run(
            [sys.executable, "-I", "-B", "-c", _PACKAGED_REGISTRIES,
             str(root), str(REPO), str(REPO / "software" / "python")],
            cwd=root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=300,
        )

    def test_catalog_registries_load_from_packaged_export_only(self) -> None:
        import json

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self._export(root)
            completed = self._load_registries(root)
        self.assertEqual(completed.returncode, 0, completed.stderr[-2000:])
        self.assertEqual(json.loads(completed.stdout.strip().splitlines()[-1]), {
            "programming": "ProgrammingQualificationRegistry",
            "openocd_software": "OpenOCDSoftwareQualificationRegistry",
            "openocd_provider": "OpenOCDProviderRegistry",
            "physical_compatibility": "PhysicalCompatibilityRegistry",
            "family_ready": "FamilyReadyRegistry",
            "nxp_kl25": "NxpKl25QualificationProvider",
        })

    def test_export_missing_locked_documentary_review_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self._export(root)
            review = root / _XL_DOCUMENTARY_REVIEW
            self.assertTrue(review.is_file())
            review.unlink()
            completed = self._load_registries(root)
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn(Path(_XL_DOCUMENTARY_REVIEW).name, completed.stderr)


if __name__ == "__main__":
    unittest.main()
