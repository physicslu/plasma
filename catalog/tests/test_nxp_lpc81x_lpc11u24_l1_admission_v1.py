"""ADR-0002: exact LPC811/LPC812 and legacy LPC11U24 source-only L2.

Bounded L2 source review does not grant hardware execution. Historical research original-byte gaps
remain explicitly unarchived.
"""
from __future__ import annotations

from catalog_admission_expectations import accepted_level_counts, manifest_count, nxp_l1_count

import csv
import hashlib
import io
import json
import unittest
from pathlib import Path

from catalog.qualification.catalog_promotion_framework import (
    get_default_catalog_promotion_framework, EVIDENCE_CATALOG_MAPPED_ROUTE,
    MAPPED_ROUTE_NOT_PROVIDER_QUALIFIED,
    EVIDENCE_REVIEWED_PROGRAMMING_PROVIDER, PLASMA_VERIFIED_CONFIGURATION_MISSING,
)
from plasma_web.device_catalog import get_default_device_catalog
from software.python.tests.product_catalog_fixture import product_qualification

ROOT = Path(__file__).resolve().parents[2]
RESEARCH = ROOT / "data/device-catalog/research"
PINNED_BLOBS = {
    "nxp-8-lpc81x-phase1-official-material-v1.csv": "2d94cdc9506b336dc580a178d3309dea6c1d8c63",
    "nxp-11-lpc11u-lpc83x-phase1-official-material-v1.csv": "0a90ceb12dde7e37fbee0e1ede0f230bea0891f5",
    "nxp-openocd-source-first-wave4-v1.json": "c2f76934edd9a1ab05761134887fe5aabbaa115c",
    "nxp-openocd-reverse-target-lock-v1.json": "70e73d5f837f942ef8e2d745a078303dc29fec65",
    "nxp-lpc81x-8-commercial-l1-v1.csv": "37f4f86ddfd2d0c04555af8629977316e9d1572c",
    "nxp-lpc11u24-1-commercial-l1-v1.csv": "0298ee4f8dac009588069adfda932efa7960bcdc",
}
COMMIT = "9ea7f3d647c8ecf6b0f1424002dfc3f4504a162c"
TARGET_BLOBS = {
    "tcl/target/lpc8xx.cfg": "4c54a2a6670d6186297306112deee8d25e2627e4",
    "tcl/target/lpc11xx.cfg": "d288e2a32b08b5e9ad26b7c86fb7035e8e08b1b6",
    "tcl/target/lpc1xxx.cfg": "70d26d2673900b06c6d5eef8e55b4542103e9e42",
}
DRIVER_BLOB = "f12eef7e4ce68fc8830773f6c57da57dfb87d6b8"
# (source family, ordering Base, official 12NC, Flash KiB, route config)
EXPECTED = {
    "LPC811M001JDH16FP": ("LPC81X", "LPC811M001JDH16", "935302397129", 8, "lpc8xx.cfg"),
    "LPC811M001JDH16J": ("LPC81X", "LPC811M001JDH16", "935302397118", 8, "lpc8xx.cfg"),
    "LPC812M101JD20J": ("LPC81X", "LPC812M101JD20", "935302399118", 16, "lpc8xx.cfg"),
    "LPC812M101JDH16FP": ("LPC81X", "LPC812M101JDH16", "935302398129", 16, "lpc8xx.cfg"),
    "LPC812M101JDH16J": ("LPC81X", "LPC812M101JDH16", "935302398118", 16, "lpc8xx.cfg"),
    "LPC812M101JDH20FP": ("LPC81X", "LPC812M101JDH20", "935302401129", 16, "lpc8xx.cfg"),
    "LPC812M101JDH20J": ("LPC81X", "LPC812M101JDH20", "935302401118", 16, "lpc8xx.cfg"),
    "LPC812M101JTB16X": ("LPC81X", "LPC812M101JTB16", "935301584115", 16, "lpc8xx.cfg"),
    "LPC11U24FHI33/301Y": ("LPC11U2X", "LPC11U24FHI33/301", "935297186518", 32, "lpc11xx.cfg"),
}
DRIVER_CASES = {
    "LPC811": ["LPC811_001"],
    "LPC812": ["LPC812_101", "LPC812_101_1", "LPC812_101_2", "LPC812_101_3"],
    "LPC11U24": ["LPC11U24_301", "LPC11U24_401"],
}


def locked(name: str) -> bytes:
    raw = (RESEARCH / name).read_bytes()
    digest = hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest()
    if digest != PINNED_BLOBS[name]:
        raise AssertionError(f"source/Production Git blob drift: {name}")
    return raw


def csvrows(name: str) -> dict[str, dict[str, str]]:
    rows = list(csv.DictReader(io.StringIO(locked(name).decode("utf-8"))))
    assert len(rows) == len({r["icpn"] for r in rows}), "duplicate exact material"
    return {r["icpn"]: r for r in rows}


class NxpLpc81xLpc11U24L1Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.lpc81x = csvrows("nxp-8-lpc81x-phase1-official-material-v1.csv")
        cls.lpc11u = csvrows("nxp-11-lpc11u-lpc83x-phase1-official-material-v1.csv")
        cls.published = {
            **csvrows("nxp-lpc81x-8-commercial-l1-v1.csv"),
            **csvrows("nxp-lpc11u24-1-commercial-l1-v1.csv"),
        }
        cls.wave = json.loads(locked("nxp-openocd-source-first-wave4-v1.json"))
        cls.lock = json.loads(locked("nxp-openocd-reverse-target-lock-v1.json"))
        cls.catalog = get_default_device_catalog()

    def test_exact_material_source_to_ordering_base_not_prefix_guess(self) -> None:
        self.assertEqual(set(self.published), set(EXPECTED))
        self.assertEqual(len({row[2] for row in EXPECTED.values()}), 9)
        self.assertEqual(set(self.lpc81x), set(EXPECTED) - {"LPC11U24FHI33/301Y"})
        for icpn, (family, base, nc, flash, config) in EXPECTED.items():
            source = self.lpc81x[icpn] if family == "LPC81X" else self.lpc11u[icpn]
            dst = self.published[icpn]
            self.assertEqual(source["manufacturer_base"], base)
            self.assertEqual(source["manufacturer_12nc"], nc)
            self.assertEqual(source.get("manufacturer_status") or source.get("manufacturer_material_status"), "Active")
            self.assertEqual(source["flash_kb"], str(flash))
            self.assertEqual(source["original_manufacturer_html_bytes_archived"], "false")
            self.assertFalse(source.get("original_pdf_bytes_archived") == "true" or
                             source.get("original_datasheet_pdf_bytes_archived") == "true")
            self.assertEqual(source["production_admitted"], "false")  # historic research only
            self.assertEqual(dst["manufacturer"], "NXP")
            self.assertEqual(dst["family"], family)
            self.assertEqual(dst["base_device"], base)
            self.assertEqual(dst["flash_size"], f"{flash} KiB")
            self.assertEqual(dst["option_suffix"], icpn[len(base):])
            self.assertIn(nc, dst["source_reference"])
            self.assertEqual(dst["openocd_target_config"], "tcl/target/" + config)
            self.assertEqual(dst["mapping_status"], "deterministic_reviewed_source_backed_family_route")

    def test_pinned_openocd_include_driver_and_explicit_part_ids(self) -> None:
        self.assertEqual(self.wave["source_commit"], COMMIT)
        self.assertEqual(self.lock["source_commit"], COMMIT)
        targets = {r["path"]: r["git_blob"] for r in self.lock["target_files"]}
        for path, expected in TARGET_BLOBS.items():
            self.assertEqual(targets[path], expected)
        self.assertEqual(self.lock["verified_baseline_driver_blobs"]["src/flash/nor/lpc2000.c"], DRIVER_BLOB)
        observed = {r["icpn"]: r for r in self.wave["records"] if r["icpn"] in EXPECTED}
        self.assertEqual(set(observed), set(EXPECTED))
        for icpn, (_, _, _, _, config) in EXPECTED.items():
            wave = observed[icpn]
            series = wave["family"]
            self.assertEqual(wave["openocd_target"], "tcl/target/" + config)
            self.assertEqual(wave["openocd_helper"], "tcl/target/lpc1xxx.cfg")
            self.assertEqual(wave["openocd_flash_driver"], "src/flash/nor/lpc2000.c")
            self.assertEqual(wave["openocd_driver_part_id_cases"], DRIVER_CASES[series])
            self.assertFalse(wave["exact_material_to_silicon_part_id_verified"])
            self.assertFalse(wave["flash_programming_qualified"])
            self.assertFalse(wave["physical_hil_verified"])

    def test_exact_lpc81x_l2_without_hardware_execution(self) -> None:
        self.assertEqual(sum(r.vendor == "NXP" for r in self.catalog.records), manifest_count("NXP"))
        framework = get_default_catalog_promotion_framework()
        for icpn in EXPECTED:
            record = self.catalog.resolve("NXP", icpn)
            self.assertIsNotNone(record)
            self.assertEqual(record.identity_state, "IDENTIFIED")
            self.assertEqual([r.identifier for r in self.catalog.search(icpn)], [icpn])
            qual = product_qualification("NXP", icpn)
            promoted = icpn != "LPC812M101JTB16X"
            self.assertEqual(qual["catalog_level"], 2 if promoted else 1)
            self.assertEqual(qual["catalog_level_state"], "PROGRAMMABLE" if promoted else "PROGRAMMING_CANDIDATE")
            self.assertEqual(qual["state"] == "SUPPORTED", promoted)
            self.assertEqual(qual["job_selectable"], promoted)
            self.assertFalse(qual["execution_authorized"] or qual["physical_programming_qualified"])
            self.assertFalse(qual["installed_runtime_attested"] or qual["verified_configurations"])
            if promoted and record.family == "LPC81X":
                self.assertEqual(set(qual["operations"]), {"probe", "erase", "program", "read", "verify"})
                self.assertEqual(qual["registry_id"], "plasma-openocd-nxp-lpc81x-5088-v1")
                geo = qual["programming"]["flash_geometry"]
                self.assertEqual((geo["main_flash_start"], geo["erase_unit_bytes"], geo["program_unit_bytes"]),
                                 ("0x00000400", 1024, 256))
                size = EXPECTED[icpn][3]
                self.assertEqual(geo["main_flash_size_bytes"], (size - 1) * 1024)
                sect = geo["variants"][0]["sectors"]
                self.assertEqual((sect[0]["logical_index"], len(sect)), (1, size - 1))
                self.assertEqual(int(sect[-1]["address"], 16) + 1024, size * 1024)
                self.assertIn("sector zero, CRP and boot vectors", qual["programming"]["blocked_operations"])
            elif icpn == "LPC11U24FHI33/301Y":
                self.assertEqual(qual["registry_id"], "plasma-openocd-nxp-lpc11u24-legacy-5088-v1")
                self.assertEqual(set(qual["operations"]), {"probe", "erase", "program", "read", "verify"})
                g = qual["programming"]["flash_geometry"]
                self.assertEqual((g["main_flash_start"], g["main_flash_size_bytes"],
                                  g["erase_unit_bytes"], g["program_unit_bytes"]), ("0x00001000", 28672, 4096, 256))
                sectors = g["variants"][0]["sectors"]
                self.assertEqual([x["logical_index"] for x in sectors], list(range(1, 8)))
                self.assertEqual(int(sectors[-1]["address"], 16) + 4096, 32768)
                self.assertIn("sector zero, CRP and boot vectors", qual["programming"]["blocked_operations"])
            observed = framework.observe(record)
            self.assertEqual(observed["promotion_evidence_class"], EVIDENCE_REVIEWED_PROGRAMMING_PROVIDER
                             if promoted else EVIDENCE_CATALOG_MAPPED_ROUTE)
            self.assertEqual(observed["promotion_blocker"], PLASMA_VERIFIED_CONFIGURATION_MISSING
                             if promoted else MAPPED_ROUTE_NOT_PROVIDER_QUALIFIED)
            self.assertTrue(observed["selector_visible"])
        nxp = next(r for r in framework.report["manufacturers"] if r["manufacturer"] == "NXP")
        levels = accepted_level_counts("NXP")
        self.assertEqual(nxp["catalog_level_counts"], levels)
        self.assertEqual(nxp["selector_visible_exact_icpns"], nxp_l1_count())
        self.assertEqual(nxp["job_selectable_exact_icpns"], levels["2"] + levels["3"])

    def test_source_only_guard_and_conflicting_exact_part_id(self):
        from tempfile import TemporaryDirectory
        from catalog.qualification.data_qualification import (
            ARTIFACTS, DIRECTORY, ENGINE, git_blob, load_qualification_family,
        )
        from catalog.catalog_engineering_repository import _historical_engine_pin
        from plasma_web.device_catalog import DeviceCatalogIntegrityError

        descriptor = "nxp/lpc81x.json"
        desc_path = DIRECTORY / descriptor
        rules = json.loads((ROOT / desc_path).read_bytes())
        packet = json.loads((ROOT / rules["packet"]).read_bytes())
        self.assertFalse(packet["execution_authorized"] or packet["installed_runtime_attested"])
        self.assertEqual([r["icpn"] for r in packet["rows"] if r["disposition"] != "SUPPORTED_SOURCE_ONLY"],
                         ["LPC812M101JTB16X"])
        self.assertIn("FLASHCFG", " ".join(packet["constraints"]))
        self.assertIn("2 ms", " ".join(packet["constraints"]))
        self.assertEqual(product_qualification("NXP", "LPC812M101JTB16X")["catalog_level"], 1)
        with TemporaryDirectory(prefix="dq-exact-review-") as directory:
            isolated = Path(directory)
            for rel in (desc_path, rules["packet"], rules["ordering_review"],
                        rules["manufacturer_review"], ENGINE, ARTIFACTS):
                target = isolated / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes((ROOT / rel).read_bytes())
            # Evidence keeps the Engine pin that it was made with (ADR-0002).
            pin = packet["repo_locks"][ARTIFACTS]
            history = isolated / ".catalog-engine-pin-history" / pin
            history.parent.mkdir()
            history.write_bytes(_historical_engine_pin(ROOT, pin))
            packet_path, descriptor_path = isolated / rules["packet"], isolated / desc_path

            def load():
                return load_qualification_family(self.catalog, isolated, "NXP", "LPC81X", descriptor)

            self.assertEqual(len(load().reviewed_exact_keys), 7)
            packet_path.write_bytes(packet_path.read_bytes() + b" ")
            with self.assertRaisesRegex(DeviceCatalogIntegrityError, "source lock drift"):
                load()
            for field, value, error in (
                ("rom_revisions", ["NOT_REVIEWED"], "source applicability"),
                ("target_id", "0x00008123", "Part ID"),
                ("icpn", "LPC812_NOT_AN_ORDERING_CODE", "cohort boundary"),
            ):
                invalid = {**packet, "rows": [{**packet["rows"][0], field: value}, *packet["rows"][1:]]}
                raw = json.dumps(invalid).encode()
                packet_path.write_bytes(raw)
                descriptor_path.write_text(json.dumps({**rules, "packet_blob": git_blob(raw)}))
                with self.subTest(field=field), self.assertRaisesRegex(DeviceCatalogIntegrityError, error):
                    load()
            packet_path.write_bytes((ROOT / rules["packet"]).read_bytes())
            (isolated / rules["manufacturer_review"]).unlink()
            descriptor_path.write_text(json.dumps(rules))
            with self.assertRaises(DeviceCatalogIntegrityError):
                load()

    def test_legacy_provider_guard_excludes_alias_and_rejects_evidence_drift(self):
        from unittest.mock import patch
        from catalog.qualification import programming_qualification as mod
        from plasma_web.device_catalog import DeviceCatalogIntegrityError

        self.assertIsNone(get_default_device_catalog().resolve("NXP", "LPC11U24FHI33/301"))
        with patch.object(mod, "_LPC_U24_BLOB", "0" * 40):
            with self.assertRaisesRegex(DeviceCatalogIntegrityError, "LPC11U24 source lock drift"):
                mod._NxpLpc11u24LegacySourceOnlyProvider(self.catalog, ROOT)

    def test_slash_material_round_trip_and_negative_aliases(self) -> None:
        exact = "LPC11U24FHI33/301Y"
        record = self.catalog.resolve("NXP", exact)
        self.assertEqual(record.identifier, exact)
        self.assertIsNone(self.catalog.resolve("NXP", "LPC11U24FHI33/301"))
        self.assertIsNone(self.catalog.resolve("NXP", "LPC11U24FHI33_301Y"))
        self.assertIsNone(self.catalog.resolve("NXP", "LPC811M001JDH16"))
        self.assertIsNone(self.catalog.resolve("NXP", "LPC812M101JD20FP"))
        self.assertTrue(product_qualification("NXP", exact)["job_selectable"])
        self.assertFalse(product_qualification("NXP", exact)["execution_authorized"])
        original = locked("nxp-lpc11u24-1-commercial-l1-v1.csv")
        modified = original.replace(b"935297186518", b"935297186519", 1)
        self.assertNotEqual(original, modified)
        self.assertNotEqual(
            hashlib.sha1(f"blob {len(modified)}\0".encode() + modified).hexdigest(),
            PINNED_BLOBS["nxp-lpc11u24-1-commercial-l1-v1.csv"])


if __name__ == "__main__":
    unittest.main()
