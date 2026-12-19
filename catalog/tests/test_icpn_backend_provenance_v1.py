"""Contract tests: exact ICPN source attribution must never promote H5/C5 research routes."""
from __future__ import annotations

from catalog_admission_expectations import manifest_count

import hashlib
import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path

from catalog.qualification.backend_provenance import audit_snapshot, load_source_authorities
from plasma_web.device_catalog import DeviceCatalog, DeviceCatalogIntegrityError


ROOT = Path(__file__).resolve().parents[2]


class BackendProvenanceAuditV1Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.upstream, cls.gap = load_source_authorities(ROOT)
        cls.catalog = DeviceCatalog.from_manifest(ROOT / "data/device-catalog/production/icpn-v1-manifest.json")
        cls.rows, cls.summary, cls.jsonl = audit_snapshot(cls.catalog, cls.upstream, cls.gap)
        cls.by_icpn = {(row["manufacturer"], row["icpn"]): row for row in cls.rows}

    def test_exact_catalog_partition_and_candidate_counts(self) -> None:
        self.assertEqual(self.summary["total_exact_icpns"], manifest_count())
        self.assertEqual(self.summary["production_mapped"], sum(r.mapping_status == "mapped" for r in self.catalog.records))
        self.assertEqual(self.summary["production_no_mapping"], sum(r.mapping_status == "no_mapping" for r in self.catalog.records))
        self.assertEqual(self.summary["research_candidates_not_mapped"], Counter(
            r.family for r in self.catalog.records if r.vendor == "STMicroelectronics"
            and r.mapping_status == "no_mapping" and r.family in {"STM32C5", "STM32H5"}
        ))
        self.assertEqual(len(self.by_icpn), manifest_count())
        self.assertEqual(self.summary["catalog_revision_sha256"], self.catalog.revision_sha256)
        self.assertEqual(
            {key: (row["family"], row["mapping_status"]) for key, row in self.by_icpn.items()},
            {(row.vendor, row.identifier): (row.family, row.mapping_status)
             for row in self.catalog.records},
        )
        st = [row for row in self.rows if row["manufacturer"] == "STMicroelectronics"]
        nxp = [row for row in self.rows if row["manufacturer"] == "NXP"]
        self.assertEqual(len(st), manifest_count("STMicroelectronics"))
        self.assertEqual(len(nxp), manifest_count("NXP"))
        self.assertTrue(all(row["production_binding"]["target_config"] ==
            "tcl/target/kl25.cfg" for row in nxp if row["family"]=="KL25"))
        self.assertTrue(all(row["production_binding"]["provider_id"] is None and
                            row["production_binding"]["target_config"] is None
                            for row in nxp if row["mapping_status"] == "no_mapping"))
        self.assertTrue(all(row["production_binding"]["target_config"] ==
            "tcl/target/lpc11xx.cfg" for row in nxp if row["family"]=="LPC11U6X"))
        self.assertTrue(all(row["production_binding"]["target_config"] ==
            "tcl/target/lpc8xx.cfg" for row in nxp if row["family"]=="LPC81X"))
        self.assertTrue(all(row["production_binding"]["target_config"] ==
            "tcl/target/lpc11xx.cfg" for row in nxp if row["family"]=="LPC11U2X"))
        for row in nxp:
            record = self.catalog.resolve("NXP", row["icpn"])
            self.assertIsNotNone(record)
            self.assertEqual(row["mapping_status"], record.mapping_status)
            self.assertEqual(row["production_binding"]["target_config"], record.target_config or None)
        self.assertTrue(all(row["physical_programming_qualified"] is False for row in nxp))
        microchip = [row for row in self.rows if row["manufacturer"] == "Microchip"]
        self.assertEqual(len(microchip), manifest_count("Microchip"))
        no_mapping = [row for row in microchip if row["mapping_status"] == "no_mapping"]
        self.assertTrue(all(row["production_binding"]["target_config"] is None
                            and not row["physical_programming_qualified"] for row in no_mapping))

    def test_every_mapped_ic_cites_same_pinned_upstream_source_not_st_fork(self) -> None:
        for row in self.rows:
            if row["mapping_status"] != "mapped":
                continue
            binding = row["production_binding"]
            self.assertEqual(binding["source_distribution"], "openocd-org/openocd")
            self.assertEqual(binding["source_commit"], self.upstream["source_commit"])
            self.assertEqual(binding["pinned_release_runtime_id"], self.upstream["runtime_id"])
            self.assertTrue(binding["target_config"].startswith("tcl/target/"))
            self.assertEqual(binding["qualification_boundary"], "catalog_mapping_only")
            self.assertIsNone(row["research_candidate"])
            self.assertIsNone(binding["flash_driver"])  # No false per-IC driver claim.

    def test_unmapped_never_inherit_upstream_distribution_or_source(self) -> None:
        for row in self.rows:
            if row["mapping_status"] != "no_mapping":
                continue
            binding = row["production_binding"]
            for field in ("provider_id", "source_distribution", "source_repository", "source_commit", "target_config", "pinned_release_runtime_id"):
                self.assertIsNone(binding[field], (row["icpn"], field))
            self.assertEqual(binding["qualification_boundary"], "unbound")

    def test_st_fork_candidate_is_explicitly_research_only(self) -> None:
        for family in ("STM32H5", "STM32C5"):
            rows = [row for row in self.rows if row["manufacturer"] == "STMicroelectronics"
                    and row["mapping_status"] == "no_mapping" and row["family"] == family]
            for row in rows:
                candidate = row["research_candidate"]
                self.assertIsNotNone(candidate)
                self.assertEqual(candidate["source_commit"], self.gap["candidate_st_fork"]["commit"])
                self.assertEqual(candidate["status"], "research_only_not_production_mapped")
                self.assertFalse(candidate["production_binding_authorized"])
                self.assertFalse(candidate["hardware_runtime_ready"])
                self.assertIsNone(row["production_binding"]["provider_id"])
                if family == "STM32H5":
                    self.assertEqual(candidate["flash_driver"], "stm32h5x")
                    self.assertEqual(candidate["qualification_boundary"], "host_and_qemu_armv7_software_only")
                else:
                    self.assertEqual(candidate["flash_driver"], "stldr")
                    self.assertIs(candidate["loader_qualified"], False)
                    self.assertEqual(candidate["qualification_boundary"], "source_and_tcl_static_only")

    def test_other_unmapped_st_families_have_no_invented_candidate(self) -> None:
        for row in self.rows:
            if (row["manufacturer"] == "STMicroelectronics" and row["mapping_status"] == "no_mapping"
                    and row["family"] not in {"STM32C5", "STM32H5"}):
                self.assertIsNone(row["research_candidate"])
                self.assertIsNone(row["production_binding"]["source_repository"])

    def test_software_catalog_evidence_never_fabricates_installed_binary_or_physical_validation(self) -> None:
        for row in self.rows:
            self.assertFalse(row["physical_programming_qualified"])
            self.assertIsNone(row["installed_runtime"]["runtime_id"])
            self.assertIsNone(row["installed_runtime"]["binary_sha256"])
            self.assertIsNone(row["installed_runtime"]["artifact_sha256"])
            self.assertFalse(row["production_binding"]["hardware_runtime_ready"])
            self.assertIsNone(row["production_binding"]["target_config_git_blob"])
            self.assertIsNone(row["production_binding"]["flash_driver"])

    def test_jsonl_is_deterministic_and_hash_bound(self) -> None:
        rows_again, summary_again, blob_again = audit_snapshot(self.catalog, self.upstream, self.gap)
        self.assertEqual(self.rows, rows_again)
        self.assertEqual(self.summary, summary_again)
        self.assertEqual(self.jsonl, blob_again)
        self.assertEqual(hashlib.sha256(self.jsonl).hexdigest(), self.summary["records_jsonl_sha256"])
        self.assertEqual(len(self.jsonl.splitlines()), manifest_count())
        self.assertEqual(json.loads(self.jsonl.splitlines()[0]), self.rows[0])

    def test_malformed_unified_engine_commit_must_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "release").mkdir()
            (root / "data/device-catalog/research").mkdir(parents=True)
            inputs = json.loads((ROOT / "release/plasma-openocd-engine.json").read_text())
            inputs["upstream"]["commit"] = "not-a-commit"
            (root / "release/plasma-openocd-engine.json").write_text(json.dumps(inputs), encoding="utf-8")
            (root / "data/device-catalog/research/st-h5-c5-runtime-gap-v1.json").write_text(
                json.dumps(self.gap), encoding="utf-8")
            with self.assertRaises(DeviceCatalogIntegrityError):
                load_source_authorities(root)

    def test_vendor_identity_evidence_is_separate_from_backend_source(self) -> None:
        x = self.by_icpn[("STMicroelectronics", "STM32F301C6T6")]
        self.assertIn("st.com", x["identity_evidence_reference"])
        self.assertEqual(x["production_binding"]["source_repository"], "https://github.com/openocd-org/openocd.git")
        h = self.by_icpn[("STMicroelectronics", "STM32H503CBT6")]
        self.assertIn("st.com", h["identity_evidence_reference"])
        self.assertIsNone(h["production_binding"]["source_repository"])
        self.assertEqual(h["research_candidate"]["source_repository"], "https://github.com/STMicroelectronics/OpenOCD.git")


class ExactL1CandidateBindingAndIdentityTrustTests(unittest.TestCase):
    """R02/R03: binding digest == source Git blob; exact-host trust only."""

    SOURCE = "catalog/qualification/microchip_sam_at91samd_route_evidence.py"

    def _blob(self, path: str) -> str:
        payload = (ROOT / path).read_bytes()
        return hashlib.sha1(f"blob {len(payload)}\0".encode() + payload).hexdigest()

    def test_binding_digest_equals_actual_source_blob(self) -> None:
        from catalog.catalog_engineering_repository import (
            _candidate_binding_matches_source,
        )
        binding = f"{self.SOURCE}@{self._blob(self.SOURCE)}"
        self.assertTrue(_candidate_binding_matches_source(
            binding, self.SOURCE, {self.SOURCE}, ROOT))

    def test_wrong_sha_path_and_ownership_fail_closed(self) -> None:
        from catalog.catalog_engineering_repository import (
            _candidate_binding_matches_source,
        )
        good = self._blob(self.SOURCE)
        cases = [
            # Wrong SHA: well-formed digest that is not the source blob.
            (f"{self.SOURCE}@{'0' * 40}", self.SOURCE, {self.SOURCE}),
            # Wrong source path: digest belongs to another file.
            (f"catalog/qualification/microchip_saml1x_route_evidence.py@{good}",
             "catalog/qualification/microchip_saml1x_route_evidence.py",
             {"catalog/qualification/microchip_saml1x_route_evidence.py"}),
            # Wrong exact ownership: binding path is not the route owner.
            (f"{self.SOURCE}@{good}", "catalog/qualification/other.py",
             {self.SOURCE}),
            # Source not part of this change.
            (f"{self.SOURCE}@{good}", self.SOURCE, set()),
            # Malformed / missing digest.
            (f"{self.SOURCE}@not-a-digest", self.SOURCE, {self.SOURCE}),
            (self.SOURCE, self.SOURCE, {self.SOURCE}),
            ("", self.SOURCE, {self.SOURCE}),
        ]
        for binding, owner, changed in cases:
            with self.subTest(binding=binding):
                self.assertFalse(_candidate_binding_matches_source(
                    binding, owner, changed, ROOT))

    def _row(self, reference: str):
        from types import SimpleNamespace
        return SimpleNamespace(
            vendor="Microchip", identifier="ATSAMC20E15A-ANT", family="SAMC",
            subfamily="SAMC20", base_device="ATSAMC20E15A", package="",
            pin_count="", flash_size="", target_config="",
            mapping_status="no_mapping", temperature_grade="",
            source_reference=reference,
            source_authority="Microchip Technology official")

    def _reference(self, host: str, digest: str = "a" * 64,
                   base: str = "ATSAMC20E15A") -> str:
        return (
            "Microchip MCP exact partNumber=ATSAMC20E15A-ANT "
            f"basePartNumber={base} original_response_sha256={digest}; "
            f"identity_product_url=https://{host}/en-us/product/ATSAMC20E15A")

    def _mcp_identity(self, digest: str = "a" * 64):
        return {
            "manufacturer": "Microchip",
            "icpn": "ATSAMC20E15A-ANT",
            "base_device": "ATSAMC20E15A",
            "phase1_identity_status": "IDENTIFIED",
            "source_scope": "official_mcp_search_products_exact_partNumber_row",
            "official_material_source_uri": "https://api.microchip.com/mcp/resources",
            "original_mcp_response_sha256_refs": digest,
        }

    def test_reviewed_alias_host_with_mcp_source_lock_passes(self) -> None:
        from catalog.catalog_engineering_repository import (
            _validate_exact_identity_source,
        )
        # Authority host ww1.microchip.com (existing SAML1X rows) vouches
        # for the explicitly reviewed www.microchip.com alias only.
        _validate_exact_identity_source(
            self._row(self._reference("www.microchip.com")), None,
            {"ww1.microchip.com"}, set(), None,
            mcp_identity=self._mcp_identity())

    def test_untrusted_hosts_and_broken_source_lock_fail_closed(self) -> None:
        from catalog.catalog_engineering_repository import (
            _validate_exact_identity_source,
        )
        references = [
            self._reference("evil.microchip.com"),       # arbitrary subdomain
            self._reference("microchip.com.evil.com"),   # suffix lookalike
            self._reference("notmicrochip.com"),         # different domain
            self._reference("www.microchip.co.uk"),      # last-two-labels trap
            self._reference("www.microchip.com", digest="not-a-digest"),
            self._reference("www.microchip.com", base="ATSAMC20E16A"),
            self._reference("www.microchip.com").replace(
                "partNumber=ATSAMC20E15A-ANT", "partNumber=ATSAMC20E15A-ANX"),
        ]
        for reference in references:
            with self.subTest(reference=reference):
                with self.assertRaises(DeviceCatalogIntegrityError):
                    _validate_exact_identity_source(
                        self._row(reference), None,
                        {"ww1.microchip.com"}, set(), None,
                        mcp_identity=self._mcp_identity())


if __name__ == "__main__":
    unittest.main()
