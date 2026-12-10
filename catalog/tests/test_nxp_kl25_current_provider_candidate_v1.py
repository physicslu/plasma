"""Offline, non-executable NXP KL25 exact L1->L2 qualification gate."""
from __future__ import annotations

from catalog_admission_expectations import mapped_count, nxp_l1_count

import json
import unittest
from pathlib import Path
from unittest.mock import patch

from catalog.qualification.catalog_promotion_framework import (
    CatalogPromotionFramework, EVIDENCE_REVIEWED_PROGRAMMING_PROVIDER,
    PLASMA_VERIFIED_CONFIGURATION_MISSING,
)
from plasma_web.device_catalog import DeviceCatalogIntegrityError, get_default_device_catalog
from catalog.qualification.nxp_kl25_qualification import (
    BLOCKERS, ICPN, NxpKl25QualificationProvider, _read_locked,
    get_default_nxp_kl25_qualification_provider, get_default_nxp_kl25_source_only_provider,
)
from catalog.qualification.programming_qualification import get_default_programming_qualification_registry

ROOT = Path(__file__).resolve().parents[2]


class NxpKl25CurrentProviderCandidateTests(unittest.TestCase):
    def test_full_source_exact_provider_is_candidate_not_supported(self) -> None:
        provider = get_default_nxp_kl25_qualification_provider()
        self.assertIsNotNone(provider)
        self.assertEqual(provider.reviewed_exact_keys, (("NXP", ICPN),))
        raw = provider.describe("NXP", ICPN)
        self.assertTrue(raw["reviewed"])
        self.assertEqual(raw["software_state"], "CANDIDATE")
        self.assertEqual(raw["provider"]["provider_id"], "plasma-openocd")
        self.assertEqual(raw["provider"]["source_commit"],
                         "5088db4c9154ca833c6d558381074b33672e127a")
        self.assertIsNone(raw["programming"])
        self.assertEqual(tuple(raw["qualification_gaps"]), BLOCKERS)
        self.assertEqual(set(raw["operations"]), {"READ", "VERIFY", "PROGRAM", "ERASE"})
        self.assertTrue(all(row["state"] == "UNKNOWN" for row in raw["operations"].values()))
        self.assertFalse(raw["hardware_runtime_ready"])
        self.assertFalse(raw["physical_programming_qualified"])
        self.assertIsNone(provider.lookup("NXP", "MKL25Z128VLH4"))
        self.assertIsNone(provider.lookup("STMicroelectronics", ICPN))

    def test_canonical_level_and_job_execution_remain_fail_closed(self) -> None:
        registry = get_default_programming_qualification_registry()
        self.assertEqual(registry.summary["reviewed_exact_icpns"], 2379)
        self.assertEqual(registry.summary["catalog_level_2_programmable_exact_icpns"], 2379)
        row = registry.describe("NXP", ICPN)
        self.assertEqual(row["state"], "SUPPORTED")
        self.assertTrue(row["reviewed"])
        self.assertEqual(row["catalog_level"], 2)
        self.assertEqual(row["catalog_level_state"], "PROGRAMMABLE")
        self.assertTrue(row["selector_visible"])
        self.assertTrue(row["job_selectable"])
        self.assertFalse(row["execution_authorized"])
        self.assertFalse(row["installed_runtime_attested"])
        self.assertFalse(row["hardware_runtime_ready"])
        self.assertFalse(row["physical_programming_qualified"])

        framework = CatalogPromotionFramework(get_default_device_catalog(), registry)
        obs = framework.observe(get_default_device_catalog().resolve("NXP", ICPN))
        self.assertEqual(obs["promotion_evidence_class"], EVIDENCE_REVIEWED_PROGRAMMING_PROVIDER)
        self.assertEqual(obs["promotion_blocker"], PLASMA_VERIFIED_CONFIGURATION_MISSING)
        nxp = next(x for x in framework.report["manufacturers"] if x["manufacturer"] == "NXP")
        self.assertEqual(nxp["catalog_level_counts"], {"0": 101, "1": nxp_l1_count() - 158, "2": 158, "3": 0})
        self.assertEqual(nxp["job_selectable_exact_icpns"], 158)
        self.assertEqual(nxp["promotion_blocker_counts"]["L1_TO_L2"],
                         {"BACKEND_CANDIDATE_NOT_PROVIDER_QUALIFIED": nxp_l1_count() - mapped_count("NXP") - 21,
                          "MAPPED_ROUTE_NOT_PROVIDER_QUALIFIED": mapped_count("NXP") - 137})

    def test_pinned_historical_rejected_review_and_provider_delta(self) -> None:
        provider = NxpKl25QualificationProvider(get_default_device_catalog(), ROOT)
        self.assertEqual(provider.describe("NXP", ICPN)["software_state"], "CANDIDATE")
        rel = "data/ic-support/benchmarks/nxp-kl25/vendor-neutral-admission-adapter-contract-v1.json"
        review = json.loads(_read_locked(ROOT, rel))
        self.assertEqual(review["gate58"]["qualification_status"], "REJECTED_REVIEW")
        self.assertNotEqual(review["legacy_release"]["openocd_commit"],
                            provider.describe("NXP", ICPN)["provider"]["source_commit"])

    def test_evidence_tampering_rejected_by_git_blob_lock(self) -> None:
        from catalog.qualification import nxp_kl25_qualification as module
        real_read = module._read_locked

        def corrupted(root: Path, path: str) -> bytes:
            if path.endswith("nxp-kl25-fcf-sector-safety-v1.json"):
                return b'{"schema_version":1, "result":{"current_provider_operation_qualification_certified":true}}'
            return real_read(root, path)

        with patch.object(module, "_read_locked", side_effect=corrupted):
            with self.assertRaisesRegex(DeviceCatalogIntegrityError, "FCF safety"):
                NxpKl25QualificationProvider(get_default_device_catalog(), ROOT)

        with patch.object(module, "BLOBS", {**module.BLOBS,
                          "data/device-catalog/research/nxp-kl25-current-source-review-v2.json": "0" * 40}):
            with self.assertRaisesRegex(DeviceCatalogIntegrityError, "Git blob mismatch"):
                NxpKl25QualificationProvider(get_default_device_catalog(), ROOT)

        with patch.object(module, "UNIFIED_CFG_LOCK",
                          "release/openocd-qualification/stm32f103-xl-target-config-source-lock-v2.json"):
            with self.assertRaisesRegex(DeviceCatalogIntegrityError, "Unified engine KL25 CFG lock"):
                NxpKl25QualificationProvider(get_default_device_catalog(), ROOT)

    def test_only_twelve_exact_kl25_variants_have_the_bounded_profile(self) -> None:
        provider = get_default_nxp_kl25_source_only_provider()
        self.assertIsNotNone(provider)
        registry = get_default_programming_qualification_registry()
        self.assertEqual(len(provider.reviewed_exact_keys), 12)
        for family_suffix in ("VFM4", "VFT4", "VLH4", "VLK4"):
            for flash_kib in (32, 64, 128):
                icpn = "MKL25Z" + str(flash_kib) + family_suffix
                qualified = registry.describe("NXP", icpn)
                with self.subTest(icpn=icpn):
                    self.assertEqual(qualified["catalog_level"], 2)
                    self.assertTrue(qualified["job_selectable"])
                    self.assertFalse(qualified["execution_authorized"])
                    self.assertFalse(qualified["hardware_runtime_ready"])
                    self.assertEqual(set(qualified["operations"]), {"probe", "erase", "program", "read", "verify"})
                    geom = qualified["programming"]["flash_geometry"]
                    self.assertEqual(geom["main_flash_start"], "0x00000800")
                    self.assertEqual(geom["main_flash_size_bytes"], flash_kib * 1024 - 2048)
                    self.assertEqual((geom["erase_unit_bytes"], geom["program_unit_bytes"]), (1024, 4))
                    sector = geom["variants"][0]["sectors"]
                    self.assertEqual(len(sector), flash_kib - 2)
                    self.assertEqual(sector[0]["address"], "0x00000800")
                    self.assertEqual(int(sector[-1]["address"], 16) + 1024, flash_kib * 1024)
                    self.assertFalse(qualified["verified_configurations"])
        for exact in ("MKL25Z128VLK4R", "MKL25Z128AVLK4", "MKL26Z128VLH4", "MKL25"):
            self.assertIsNone(provider.lookup("NXP", exact))

    def test_new_source_only_packet_rejects_blob_drift(self) -> None:
        from catalog.qualification import nxp_kl25_qualification as module
        with patch.object(module, "SOURCE_ONLY_BLOB", "0" * 40):
            with self.assertRaisesRegex(DeviceCatalogIntegrityError, "source-only evidence blob mismatch"):
                module.NxpKl25SourceOnlyQualificationProvider(get_default_device_catalog(), ROOT)


if __name__ == "__main__":
    unittest.main()
