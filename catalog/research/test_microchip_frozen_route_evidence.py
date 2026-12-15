"""Frozen Microchip identity and route checks owned by the Microchip workflow."""
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

from catalog.qualification.microchip_pic32mx_route_evidence import (
    PINNED_VERSION, PIC32MX_BASE_DEVID, SOURCE_MAP_GIT_BLOB,
    admitted_pic32mx_openocd_devid_routes,
)
from catalog.qualification.microchip_saml1x_route_evidence import (
    DOCUMENT_REVISION, PDF_URL, admitted_saml1x_official_programming_routes,
)
from catalog.qualification.microchip_phase1_admission_guard import PDF_SHA
from plasma_web.device_catalog import DeviceCatalog, DeviceCatalogIntegrityError, _git_blob_sha
from plasma_web.runtime_evidence_root import default_runtime_evidence_root


PINNED_SOURCE = "data/device-catalog/research/microchip-pic32mx-85-devid-route-v1.json"
# Previously admitted SAML1X prerequisite and PIC32MX cohort, not today's Product.
IDENTITY_BLOBS = (
    "0eb9c765e78e93686629b17576b122a14dfa60ab",
    "9eba3e0898a42ef1129a572c5c3a6b0613e01166",
)


class MicrochipFrozenRouteEvidenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = default_runtime_evidence_root()
        if cls.root is None:
            raise DeviceCatalogIntegrityError("historical Microchip tests require a full Git checkout")
        records = []
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "source.csv"
            for blob in IDENTITY_BLOBS:
                content = subprocess.check_output(
                    ["git", "--no-replace-objects", "cat-file", "blob", blob], cwd=cls.root)
                if _git_blob_sha(content) != blob:
                    raise DeviceCatalogIntegrityError("historical Microchip identity blob mismatch")
                path.write_bytes(content)
                records.extend(DeviceCatalog.from_csv(path).records)
        cls.catalog = DeviceCatalog(records, status="production")

    def test_pinned_source_lock_is_identical_to_route_table(self):
        raw = (self.root / PINNED_SOURCE).read_bytes()
        digest = hashlib.sha1(
            f"blob {len(raw)}\0".encode() + raw,
            usedforsecurity=False,
        ).hexdigest()
        self.assertEqual(digest, SOURCE_MAP_GIT_BLOB)
        source = json.loads(raw)
        self.assertEqual(source["provider_version"], PINNED_VERSION)
        self.assertEqual(source["base_device_devid"], PIC32MX_BASE_DEVID)
        self.assertEqual(source["expected_exact_icpn_count"], 893)
        self.assertEqual(source["base_device_count"], 85)
        self.assertFalse(source["production_binding_authorized"])
        self.assertFalse(source["openocd_software_supported_claimed"])

    def test_source_locked_route_candidates_never_authorize_execution(self):
        catalog = self.catalog
        rows = [r for r in catalog.records if r.vendor == "Microchip"
                and r.family == "PIC32MX"]
        self.assertEqual(len(rows), 893)
        self.assertEqual(len(set(r.identifier for r in rows)), 893)
        candidates = admitted_pic32mx_openocd_devid_routes(catalog)
        for record in rows:
            with self.subTest(icpn=record.identifier):
                candidate = candidates.lookup(record)
                self.assertIsNotNone(candidate)
                self.assertEqual(candidate["route_kind"], "DRIVER")
                self.assertFalse(candidate["production_binding_authorized"])
                self.assertFalse(candidate["executable"])
                self.assertFalse(candidate["physical_programming_qualified"])

    def test_tampering_pinned_exact_identity_or_device_id_fails_closed(self):
        catalog = self.catalog
        rows = list(catalog.records)
        idx = next(i for i, row in enumerate(rows)
                   if row.vendor == "Microchip" and row.family == "PIC32MX")
        original = rows[idx]
        self.assertIsNotNone(original.source_reference)
        for new_ref in (
            original.source_reference.replace("expected_devid=", "expected_devid=0xBAD"),
            original.source_reference.replace("original_response_sha256=", "invalid_hash="),
            original.source_reference.replace("basePartNumber=", "unverifiedBase="),
        ):
            with self.subTest(source=new_ref[-120:]):
                mutated = rows.copy()
                mutated[idx] = replace(original, source_reference=new_ref)
                bad = DeviceCatalog(mutated, status="production")
                with self.assertRaises(DeviceCatalogIntegrityError):
                    admitted_pic32mx_openocd_devid_routes(bad)


    def test_frozen_saml1x_official_route(self):
        self.assertEqual(DOCUMENT_REVISION, "DS60001513G")
        self.assertEqual(PDF_SHA, "ee9c04451141173b787374388ddf9b607a5a569415ae85d9b5715237fd1cbb9e")
        rows = [row for row in self.catalog.records if row.family == "SAML1X"]
        self.assertEqual(len(rows), 122)
        candidates = admitted_saml1x_official_programming_routes(self.catalog)
        for row in rows:
            with self.subTest(icpn=row.identifier):
                item = candidates.lookup(row)
                self.assertIsNotNone(item)
                self.assertEqual(item["route_kind"], "OFFICIAL_PATH")
                self.assertEqual(item["route_source_url"], PDF_URL)
                self.assertEqual(item["route_source_sha256"], PDF_SHA)
                self.assertFalse(item["executable"])
