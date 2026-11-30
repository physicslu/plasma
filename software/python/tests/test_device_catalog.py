from __future__ import annotations

import csv
import json
from pathlib import Path

from plasma_web.device_catalog import DeviceCatalog, get_default_device_catalog


PRODUCTION_MANIFEST_PATH = (
    Path(__file__).resolve().parents[3] / "data" / "device-catalog" / "production" / "icpn-v1-manifest.json"
)


def _production_manifest_expectations() -> tuple[int, int, set[str], list[dict[str, object]]]:
    manifest = json.loads(PRODUCTION_MANIFEST_PATH.read_text(encoding="utf-8"))
    sources = manifest["sources"]
    assert isinstance(sources, list)

    catalog_size = 0
    families: set[str] = set()
    vendors: dict[str, dict[str, int]] = {}
    for source in sources:
        assert isinstance(source, dict)
        manufacturer = source["manufacturer"]
        family = source["family"]
        row_count = source["row_count"]
        assert isinstance(manufacturer, str)
        assert isinstance(family, str)
        assert isinstance(row_count, int)
        catalog_size += row_count
        families.add(family)
        family_counts = vendors.setdefault(manufacturer, {})
        family_counts[family] = family_counts.get(family, 0) + row_count

    taxonomy = [
        {
            "vendor": vendor,
            "count": sum(family_counts.values()),
            "families": [
                {"family": family, "count": count}
                for family, count in sorted(family_counts.items())
            ],
        }
        for vendor, family_counts in sorted(vendors.items())
    ]
    return catalog_size, len(sources), families, taxonomy


def test_stm32f1_vfqfpn36_identity_correction_preserves_historical_source() -> None:
    root = PRODUCTION_MANIFEST_PATH.parents[3]
    manifest = json.loads(PRODUCTION_MANIFEST_PATH.read_text(encoding="utf-8"))
    source = next(item for item in manifest["sources"] if item["family"] == "STM32F1")
    assert source["path"] == "../research/stm32f1-commercial-icpn-v2.csv"
    historical = root / "data/device-catalog/research/stm32f1-commercial-icpn.csv"
    corrected = root / "data/device-catalog/research/stm32f1-commercial-icpn-v2.csv"
    assert DeviceCatalog.from_csv(historical).size == 280
    with historical.open(newline="", encoding="utf-8") as old_file, corrected.open(newline="", encoding="utf-8") as new_file:
        old_rows = list(csv.DictReader(old_file))
        new_rows = list(csv.DictReader(new_file))
    assert len(old_rows) == len(new_rows) == 280
    for old_row, new_row in zip(old_rows, new_rows):
        assert {key: value for key, value in old_row.items() if key != "package"} == {
            key: value for key, value in new_row.items() if key != "package"
        }
    old = {row.identifier: row for row in DeviceCatalog.from_csv(historical).records}
    new = {row.identifier: row for row in get_default_device_catalog().records if row.family == "STM32F1"}
    changed = {icpn for icpn in old if old[icpn].package != new[icpn].package}
    assert changed == {
        "STM32F103T4U6A", "STM32F103T6U6A", "STM32F103T6U7A",
        "STM32F103T8U6", "STM32F103T8U6TR", "STM32F103T8U7",
        "STM32F103T8U7TR", "STM32F103TBU6", "STM32F103TBU6TR",
        "STM32F103TBU7",
    }
    for icpn in changed:
        assert old[icpn].package == "UFQFPN"
        assert new[icpn].package == "VFQFPN"
        assert new[icpn].pin_count == "36"
    assert {icpn: row.identifier for icpn, row in old.items()} == {
        icpn: row.identifier for icpn, row in new.items()
    }


(
    EXPECTED_PRODUCTION_CATALOG_SIZE,
    EXPECTED_PRODUCTION_SOURCE_COUNT,
    EXPECTED_PRODUCTION_FAMILIES,
    EXPECTED_PRODUCTION_TAXONOMY,
) = _production_manifest_expectations()


LEGACY_COLUMNS = [
    "vendor",
    "family",
    "subfamily",
    "plasma_series",
    "part_number",
    "identifier_kind",
    "cpu_architectures",
    "target_config",
    "openocd_distribution",
    "mapping_status",
    "validation_status",
    "catalog_origin",
]


def _write_legacy_catalog(path: Path) -> None:
    rows = [
        ["Vendor A", "F1", "", "S1", "ABC123", "manufacturer_part_number", json.dumps(["ARM Cortex-M"]), "tcl/target/a.cfg", "upstream-openocd", "mapped", "not_verified", "test.csv"],
        ["Vendor A", "F1", "", "S1", "ABC1234", "cmsis_device_name", json.dumps(["ARM Cortex-M"]), "tcl/target/a.cfg", "upstream-openocd", "mapping_candidate", "not_verified", "test.csv"],
        ["Vendor B", "F2", "", "S2", "XABC123X", "manufacturer_part_number", json.dumps(["RISC-V"]), "tcl/target/b.cfg", "upstream-openocd", "mapping_candidate", "not_verified", "test.csv"],
        ["Vendor C", "F3", "", "S3", "ABC1XXX", "ordering_pattern", json.dumps(["ARM Cortex-M"]), "tcl/target/c.cfg", "upstream-openocd", "mapping_candidate", "not_verified", "test.csv"],
    ]
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(LEGACY_COLUMNS)
        writer.writerows(rows)


def test_explicit_legacy_search_ranks_exact_then_prefix_then_partial_case_insensitively(tmp_path: Path) -> None:
    path = tmp_path / "catalog.csv"
    _write_legacy_catalog(path)
    catalog = DeviceCatalog.from_csv(path)
    matches = catalog.search("abc123")
    assert [record.identifier for record in matches] == ["ABC123", "ABC1234", "XABC123X"]


def test_resolve_uses_server_catalog_identity_case_insensitively(tmp_path: Path) -> None:
    path = tmp_path / "catalog.csv"
    _write_legacy_catalog(path)
    catalog = DeviceCatalog.from_csv(path)
    record = catalog.resolve("vendor a", "abc123")
    assert record is not None
    assert record.vendor == "Vendor A"
    assert record.identifier == "ABC123"
    assert catalog.resolve("Vendor A", "missing") is None


def test_empty_query_returns_no_results(tmp_path: Path) -> None:
    path = tmp_path / "catalog.csv"
    _write_legacy_catalog(path)
    catalog = DeviceCatalog.from_csv(path)
    assert catalog.search("   ") == []


def test_search_limit_is_bounded(tmp_path: Path) -> None:
    path = tmp_path / "catalog.csv"
    _write_legacy_catalog(path)
    catalog = DeviceCatalog.from_csv(path)
    for invalid in (0, 101, True):
        try:
            catalog.search("ABC", limit=invalid)  # type: ignore[arg-type]
        except ValueError:
            pass
        else:
            raise AssertionError(f"invalid limit was accepted: {invalid!r}")


def test_checked_in_production_catalog_contains_only_current_admitted_exact_icpns() -> None:
    catalog = get_default_device_catalog()
    assert catalog.size == EXPECTED_PRODUCTION_CATALOG_SIZE
    assert catalog.catalog_id == "plasma-icpn"
    assert catalog.catalog_version == "1.0.0"
    assert catalog.status == "production"
    assert catalog.revision_sha256 is not None
    assert len(catalog.revision_sha256) == 64
    assert all(record.production_admitted for record in catalog.records)
    assert all(record.identifier_kind == "manufacturer_part_number" for record in catalog.records)
    assert all(record.icpn == record.identifier for record in catalog.records)
    assert {record.family for record in catalog.records} == EXPECTED_PRODUCTION_FAMILIES


def test_production_search_supports_exact_icpn_and_taxonomy_queries() -> None:
    catalog = get_default_device_catalog()
    exact = catalog.search("stm32f407vgt6", limit=1)[0]
    batch1 = catalog.search("stm32f429zgy6tr", limit=1)[0]
    batch2 = catalog.search("stm32f437vgt7tr", limit=1)[0]
    phase40 = catalog.search("stm32f446zej7tr", limit=1)[0]
    foundation = catalog.search("stm32f405vgt7tr", limit=1)[0]
    foundation_batch3 = catalog.search("stm32f412zet7tr", limit=1)[0]
    foundation_batch4 = catalog.search("stm32f427zit7tr", limit=1)[0]
    foundation_batch5 = catalog.search("stm32f437zit7tr", limit=1)[0]
    foundation_batch6 = catalog.search("stm32f413zgj6tr", limit=1)[0]
    foundation_batch7 = catalog.search("stm32f439zgt7tr", limit=1)[0]
    foundation_batch8 = catalog.search("stm32f417vet6tr", limit=1)[0]
    foundation_batch9 = catalog.search("stm32f469vit6tr", limit=1)[0]
    foundation_batch10 = catalog.search("stm32f479vit6", limit=1)[0]
    foundation_batch11 = catalog.search("stm32f479zit6", limit=1)[0]
    rt_batch2 = catalog.search("stm32f405rgt7tr", limit=1)[0]
    rt_batch3 = catalog.search("stm32f413rgt6tr", limit=1)[0]
    rt_batch4 = catalog.search("stm32f446ret7tr", limit=1)[0]
    phase42b = catalog.search("stm32f410cbt6", limit=1)[0]
    phase42f = catalog.search("stm32f412rgy6ptr", limit=1)[0]
    family = catalog.search("STM32F4", limit=100)
    combined = catalog.search("STMicroelectronics STM32F4", limit=100)

    assert exact.identifier == "STM32F407VGT6"
    assert exact.package == "LQFP"
    assert exact.target_config == "tcl/target/stm32f4x.cfg"
    assert exact.mapping_status == "mapped"
    assert batch1.identifier == "STM32F429ZGY6TR"
    assert batch1.package == "WLCSP"
    assert batch1.target_config == "tcl/target/stm32f4x.cfg"
    assert batch2.identifier == "STM32F437VGT7TR"
    assert batch2.package == "LQFP"
    assert batch2.target_config == "tcl/target/stm32f4x.cfg"
    assert phase40.identifier == "STM32F446ZEJ7TR"
    assert phase40.package == "UFBGA"
    assert phase40.pin_count == "144"
    assert phase40.target_config == "tcl/target/stm32f4x.cfg"
    assert foundation.identifier == "STM32F405VGT7TR"
    assert foundation.package == "LQFP"
    assert foundation.pin_count == "100"
    assert foundation.flash_size == "1024 KiB"
    assert foundation.target_config == "tcl/target/stm32f4x.cfg"
    assert foundation_batch3.identifier == "STM32F412ZET7TR"
    assert foundation_batch3.package == "LQFP"
    assert foundation_batch3.pin_count == "144"
    assert foundation_batch3.flash_size == "512 KiB"
    assert foundation_batch3.target_config == "tcl/target/stm32f4x.cfg"
    assert foundation_batch4.identifier == "STM32F427ZIT7TR"
    assert foundation_batch4.package == "LQFP"
    assert foundation_batch4.pin_count == "144"
    assert foundation_batch4.flash_size == "2048 KiB"
    assert foundation_batch4.target_config == "tcl/target/stm32f4x.cfg"
    assert foundation_batch5.identifier == "STM32F437ZIT7TR"
    assert foundation_batch5.package == "LQFP"
    assert foundation_batch5.pin_count == "144"
    assert foundation_batch5.flash_size == "2048 KiB"
    assert foundation_batch5.target_config == "tcl/target/stm32f4x.cfg"
    assert foundation_batch6.identifier == "STM32F413ZGJ6TR"
    assert foundation_batch6.package == "UFBGA"
    assert foundation_batch6.pin_count == "144"
    assert foundation_batch6.flash_size == "1024 KiB"
    assert foundation_batch6.target_config == "tcl/target/stm32f4x.cfg"
    assert foundation_batch7.identifier == "STM32F439ZGT7TR"
    assert foundation_batch7.package == "LQFP"
    assert foundation_batch7.pin_count == "144"
    assert foundation_batch7.flash_size == "1024 KiB"
    assert foundation_batch7.target_config == "tcl/target/stm32f4x.cfg"
    assert foundation_batch8.identifier == "STM32F417VET6TR"
    assert foundation_batch8.package == "LQFP"
    assert foundation_batch8.pin_count == "100"
    assert foundation_batch8.flash_size == "512 KiB"
    assert foundation_batch8.target_config == "tcl/target/stm32f4x.cfg"
    assert foundation_batch9.identifier == "STM32F469VIT6TR"
    assert foundation_batch9.package == "LQFP"
    assert foundation_batch9.pin_count == "100"
    assert foundation_batch9.flash_size == "2048 KiB"
    assert foundation_batch9.target_config == "tcl/target/stm32f4x.cfg"
    assert foundation_batch10.identifier == "STM32F479VIT6"
    assert foundation_batch10.package == "LQFP"
    assert foundation_batch10.pin_count == "100"
    assert foundation_batch10.flash_size == "2048 KiB"
    assert foundation_batch10.target_config == "tcl/target/stm32f4x.cfg"
    assert foundation_batch11.identifier == "STM32F479ZIT6"
    assert foundation_batch11.package == "LQFP"
    assert foundation_batch11.pin_count == "144"
    assert foundation_batch11.flash_size == "2048 KiB"
    assert foundation_batch11.target_config == "tcl/target/stm32f4x.cfg"
    assert rt_batch2.identifier == "STM32F405RGT7TR"
    assert rt_batch2.family == "STM32F4"
    assert rt_batch2.target_config == "tcl/target/stm32f4x.cfg"
    assert rt_batch3.identifier == "STM32F413RGT6TR"
    assert rt_batch3.family == "STM32F4"
    assert rt_batch3.target_config == "tcl/target/stm32f4x.cfg"
    assert rt_batch4.identifier == "STM32F446RET7TR"
    assert rt_batch4.family == "STM32F4"
    assert rt_batch4.package == "LQFP"
    assert rt_batch4.pin_count == "64"
    assert rt_batch4.flash_size == "512 KiB"
    assert rt_batch4.target_config == "tcl/target/stm32f4x.cfg"
    assert phase42b.identifier == "STM32F410CBT6"
    assert phase42b.family == "STM32F4"
    assert phase42b.package == "LQFP"
    assert phase42b.pin_count == "48"
    assert phase42b.flash_size == "128 KiB"
    assert phase42b.target_config == "tcl/target/stm32f4x.cfg"
    assert phase42f.identifier == "STM32F412RGY6PTR"
    assert phase42f.family == "STM32F4"
    assert phase42f.package == "WLCSP"
    assert phase42f.pin_count == "64"
    assert phase42f.flash_size == "1024 KiB"
    assert phase42f.option_suffix == "PTR"
    assert phase42f.target_config == "tcl/target/stm32f4x.cfg"
    # Search results remain capped at 100 while metadata proves the full F4 family.
    assert len(family) == 100
    assert len(combined) == 100


def test_stm32f1_layer1_refresh_is_catalog_visible_with_cmsis_base_routes() -> None:
    catalog = get_default_device_catalog()

    low = catalog.search("STM32F100C4T6B", limit=1)[0]
    assert low.identifier == "STM32F100C4T6B"
    assert low.family == "STM32F1"
    assert low.package == "LQFP"
    assert low.pin_count == "48"
    assert low.mapping_status == "mapped"
    assert low.mapping_method == "deterministic_pattern"
    assert low.target_config == "tcl/target/stm32f1x.cfg"

    exception = catalog.search("STM32F101RBH6", limit=1)[0]
    assert exception.identifier == "STM32F101RBH6"
    assert exception.package == "TFBGA"
    assert exception.pin_count == "64"
    assert exception.mapping_status == "mapped"

    high = catalog.search("STM32F103RDY6TR", limit=1)[0]
    assert high.identifier == "STM32F103RDY6TR"
    assert high.package == "WLCSP64"
    assert high.pin_count == "64"
    assert high.mapping_status == "mapped"
    assert high.target_config == "tcl/target/stm32f1x.cfg"

    payload = high.to_payload()
    assert payload["catalog"]["scope"] == "production_admitted"
    assert payload["physical_validation"] == {
        "engineering_status": "no_evidence",
        "ppu_status": "no_evidence",
        "socket_status": "no_evidence",
    }


def test_stm32f0_layer1_refresh_is_catalog_visible_with_deterministic_routes() -> None:
    catalog = get_default_device_catalog()

    tssop = catalog.search("STM32F030F4P6", limit=1)[0]
    assert tssop.identifier == "STM32F030F4P6"
    assert tssop.family == "STM32F0"
    assert tssop.package == "TSSOP"
    assert tssop.pin_count == "20"
    assert tssop.mapping_status == "mapped"
    assert tssop.target_config == "tcl/target/stm32f0x.cfg"

    wlcsp = catalog.search("STM32F031E6Y6TR", limit=1)[0]
    assert wlcsp.identifier == "STM32F031E6Y6TR"
    assert wlcsp.package == "WLCSP"
    assert wlcsp.pin_count == "25"
    assert wlcsp.mapping_status == "mapped"

    ufbga = catalog.search("STM32F051R8H6", limit=1)[0]
    assert ufbga.identifier == "STM32F051R8H6"
    assert ufbga.package == "UFBGA"
    assert ufbga.pin_count == "64"
    assert ufbga.mapping_status == "mapped"

    payload = wlcsp.to_payload()
    assert payload["catalog"]["scope"] == "production_admitted"
    assert payload["backend"]["mapping_status"] == "mapped"
    assert payload["physical_validation"] == {
        "engineering_status": "no_evidence",
        "ppu_status": "no_evidence",
        "socket_status": "no_evidence",
    }


def test_stm32g0_bounded_backend_enrichment_preserves_catalog_and_physical_boundaries() -> None:
    catalog = get_default_device_catalog()

    mapped = catalog.search("STM32G030C8T6", limit=1)[0]
    assert mapped.identifier == "STM32G030C8T6"
    assert mapped.family == "STM32G0"
    assert mapped.mapping_status == "mapped"
    assert mapped.mapping_method == "deterministic_ordering_pattern"
    assert mapped.target_config == "tcl/target/stm32g0x.cfg"

    bounded = catalog.search("STM32G0B1RBI3N", limit=1)[0]
    assert bounded.identifier == "STM32G0B1RBI3N"
    assert bounded.family == "STM32G0"
    assert bounded.production_admitted is True
    assert bounded.mapping_status == "mapped"
    assert bounded.mapping_method == "deterministic_ordering_pattern"
    assert bounded.target_config == "tcl/target/stm32g0x.cfg"

    payload = bounded.to_payload()
    assert payload["catalog"]["scope"] == "production_admitted"
    assert payload["backend"]["mapping_status"] == "mapped"
    assert payload["backend"]["target_config"] == "tcl/target/stm32g0x.cfg"
    assert payload["physical_validation"] == {
        "engineering_status": "no_evidence",
        "ppu_status": "no_evidence",
        "socket_status": "no_evidence",
    }


def test_stm32g4_publication_is_catalog_visible_without_physical_qualification() -> None:
    record = get_default_device_catalog().search("stm32g441cby6tr", limit=1)[0]
    assert record.identifier == "STM32G441CBY6TR"
    assert record.family == "STM32G4"
    assert record.package == "WLCSP"
    assert record.pin_count == "49"
    assert record.target_config == "tcl/target/stm32g4x.cfg"
    payload = record.to_payload()
    assert payload["catalog"]["scope"] == "production_admitted"
    assert payload["physical_validation"] == {
        "engineering_status": "no_evidence",
        "ppu_status": "no_evidence",
        "socket_status": "no_evidence",
    }


def test_stm32g4_layer1_refresh_preserves_backend_and_metadata_boundaries() -> None:
    catalog = get_default_device_catalog()

    promoted = catalog.search("STM32G491RCY6TR", limit=1)[0]
    assert promoted.identifier == "STM32G491RCY6TR"
    assert promoted.family == "STM32G4"
    assert promoted.production_admitted is True
    assert promoted.mapping_status == "mapped"
    assert promoted.mapping_method == "deterministic_ordering_pattern"
    assert promoted.target_config == "tcl/target/stm32g4x.cfg"

    exception = catalog.search("STM32G484PEI6", limit=1)[0]
    assert exception.identifier == "STM32G484PEI6"
    assert exception.package == "UFBGA"
    assert exception.pin_count == "121"
    assert exception.mapping_status == "mapped"
    assert exception.target_config == "tcl/target/stm32g4x.cfg"

    payload = promoted.to_payload()
    assert payload["catalog"]["scope"] == "production_admitted"
    assert payload["backend"]["mapping_status"] == "mapped"
    assert payload["physical_validation"] == {
        "engineering_status": "no_evidence",
        "ppu_status": "no_evidence",
        "socket_status": "no_evidence",
    }


def test_production_payload_separates_catalog_verification_from_physical_validation() -> None:
    record = get_default_device_catalog().search("STM32F103C8T6", limit=1)[0]
    payload = record.to_payload()
    assert payload["icpn"] == "STM32F103C8T6"
    assert payload["catalog"]["scope"] == "production_admitted"
    assert payload["catalog"]["version"] == "1.0.0"
    assert payload["catalog_verification"]["status"].startswith("verified_")
    assert payload["backend"]["mapping_status"] == "mapped"
    assert payload["physical_validation"] == {
        "engineering_status": "no_evidence",
        "ppu_status": "no_evidence",
        "socket_status": "no_evidence",
    }


def test_production_metadata_reports_vendor_family_taxonomy() -> None:
    metadata = get_default_device_catalog().metadata
    assert metadata["catalog_size"] == EXPECTED_PRODUCTION_CATALOG_SIZE
    assert metadata["source_count"] == EXPECTED_PRODUCTION_SOURCE_COUNT
    assert metadata["taxonomy"] == EXPECTED_PRODUCTION_TAXONOMY
