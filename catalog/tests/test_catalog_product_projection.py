"""CQES product projection: exact qualification parity without engineering files."""
from __future__ import annotations

import json
from copy import deepcopy

import pytest

from plasma_web.catalog_product_projection import project_product_qualification, project_product_record, validate_product_qualification
from catalog.catalog_engineering_repository import CatalogEngineeringRepository
from plasma_web.device_catalog import DeviceCatalogIntegrityError, get_default_device_catalog
from catalog.qualification.programming_qualification import get_default_programming_qualification_registry


def test_page_bank_variant_projection_rejects_gap_alias_and_bad_mode() -> None:
    from plasma_web.catalog_product_projection import project_page_bank_variants
    geometry = {"main_flash_start": "0x08000000", "main_flash_size_bytes": 128 * 1024,
                "erase_unit": "page", "program_unit": "doubleword", "program_unit_bytes": 8,
                "variants": [
                    {"bank_mode": "single", "dbank": 0, "erase_unit_bytes": 4096, "page_count": 32,
                     "banks": [{"bank": 1, "start": "0x08000000", "size_bytes": 131072,
                                "page_count": 32, "first_page_index": 0}]},
                    {"bank_mode": "dual", "dbank": 1, "erase_unit_bytes": 2048, "page_count": 64,
                     "banks": [{"bank": 1, "start": "0x08000000", "size_bytes": 65536,
                                "page_count": 32, "first_page_index": 0},
                               {"bank": 2, "start": "0x08040000", "size_bytes": 65536,
                                "page_count": 32, "first_page_index": 32}]}]}
    assert project_page_bank_variants(geometry) == geometry["variants"]
    for field, bad in (("start", "0x08010000"), ("first_page_index", 0),
                       ("size_bytes", 131072), ("bank", True)):
        tamper = deepcopy(geometry)
        tamper["variants"][1]["banks"][1][field] = bad
        with pytest.raises(DeviceCatalogIntegrityError, match="DBANK"):
            project_page_bank_variants(tamper)
    for bad in (False, 0, None, "1"):
        tamper = deepcopy(geometry)
        tamper["variants"][1]["dbank"] = bad
        with pytest.raises(DeviceCatalogIntegrityError, match="DBANK"):
            project_page_bank_variants(tamper)
    tamper = deepcopy(geometry)
    tamper["erase_unit_bytes"] = 2048
    with pytest.raises(DeviceCatalogIntegrityError, match="DBANK"):
        project_page_bank_variants(tamper)


def test_current_canonical_catalog_product_projection() -> None:
    catalog = get_default_device_catalog()
    registry = get_default_programming_qualification_registry()
    rows = CatalogEngineeringRepository.prepare_product_rows(catalog, registry)
    assert len(rows) == catalog.size
    assert len({(vendor, icpn) for vendor, icpn, _, _ in rows}) == catalog.size
    levels = dict.fromkeys(range(4), 0)
    for vendor, icpn, record_json, qualification_json in rows:
        record = catalog.resolve(vendor, icpn)
        assert record is not None
        assert json.loads(record_json)["identifier"] == record.identifier
        assert json.loads(record_json)["catalog_origin"] == "official-product-catalog"
        assert json.loads(record_json)["source_reference"] == project_product_record(record).source_reference
        source = registry.describe(record.vendor, record.identifier)
        product = json.loads(qualification_json)
        validate_product_qualification(record, product)
        for key in (
            "catalog_level", "catalog_level_state", "state", "selector_visible",
            "job_selectable", "provider", "programming", "operations",
            "ppu_ready", "socket_ready", "ppu_readiness_source",
        ):
            assert product[key] == source[key], (record.identifier, key)
        assert product["execution_authorized"] is False
        assert "publication_evidence" not in product
        assert "route_evidence" not in product
        assert "qualification_gaps" not in product
        for configuration in product["verified_configurations"]:
            assert "provenance" not in configuration
            assert "evidence" not in configuration
        if product["family_ready"] is not None:
            assert "manufacturer_guide" not in product["family_ready"]
        levels[product["catalog_level"]] += 1
    assert {str(key): value for key, value in levels.items()} == registry.summary["catalog_level_counts"]


def test_direct_hil_projection_preserves_result_not_receipts() -> None:
    registry = get_default_programming_qualification_registry()
    record = registry._catalog.resolve("STMicroelectronics", "STM32F103C8T6")
    source = registry.describe(record.vendor, record.identifier)
    original = deepcopy(source)
    product = project_product_qualification(record, source)
    assert source == original
    assert product["catalog_level"] == 3
    assert product["ppu_readiness_source"] == "DIRECT_HIL"
    assert product["verified_configurations"]
    for approved, projected in zip(source["verified_configurations"], product["verified_configurations"]):
        assert projected["configuration_id"] == approved["configuration_id"]
        assert projected["engine"] == approved["engine"]
        assert "evidence" not in projected and "provenance" not in projected


def test_nested_evidence_is_not_serialized() -> None:
    registry = get_default_programming_qualification_registry()
    record = registry._catalog.resolve("STMicroelectronics", "STM32F103C8T6")
    source = registry.describe(record.vendor, record.identifier)
    source["publication_evidence"] = {"source_path": "private/review.md"}
    source["provider"]["documentary_lock"] = {"sha256": "private-digest"}
    source["programming"]["flash_geometry"]["evidence"] = {"path": "private/manual.pdf"}
    source["operations"]["program"]["evidence"] = ["private/receipt.json"]
    result = project_product_qualification(record, source)
    assert "private/" not in json.dumps(result)
    assert "private-digest" not in json.dumps(result)


def test_sector_geometry_projection_preserves_variants_and_strips_nested_evidence() -> None:
    registry = get_default_programming_qualification_registry()
    record = registry._catalog.resolve("STMicroelectronics", "STM32F429ZGY6TR")
    source = registry.describe(record.vendor, record.identifier)
    expected = deepcopy(source["programming"])
    assert expected["electrical"]["psize_program"] == "x16"
    assert expected["electrical"]["psize_erase"] == "x8"
    variants = source["programming"]["flash_geometry"]["variants"]
    assert {v["bank_mode"] for v in variants} == {"single", "dual"}
    variants[0]["evidence"] = {"path": "private/manual.pdf"}
    variants[1]["sectors"][0]["provenance"] = {"path": "private/receipt.json"}
    product = project_product_qualification(record, source)
    assert product["programming"] == expected
    validate_product_qualification(record, product)
    product["programming"]["flash_geometry"]["variants"][0]["sectors"][0]["evidence"] = {}
    with pytest.raises(DeviceCatalogIntegrityError, match="non-product fields"):
        validate_product_qualification(record, product)


def test_f7_sector_projection_preserves_ndbank_and_rejects_invalid_encoding() -> None:
    registry = get_default_programming_qualification_registry()
    for size, expected in ((1024 * 1024, [1]), (2048 * 1024, [1, 0])):
        record, source = next(
            (record, source) for record in registry._catalog.records
            if record.identifier.startswith(("STM32F765", "STM32F767"))
            and (source := registry.describe(record.vendor, record.identifier)).get("programming")
            and source["programming"]["flash_geometry"]["main_flash_size_bytes"] == size
        )
        product = project_product_qualification(record, source)
        variants = product["programming"]["flash_geometry"]["variants"]
        assert [v["ndbank"] for v in variants] == expected
        assert product["programming"] == source["programming"]
        validate_product_qualification(record, product)
        for invalid in (0, 2, True, "1", None):
            if invalid is None:
                continue  # None is used for fixed single-bank families.
            changed = deepcopy(product)
            changed["programming"]["flash_geometry"]["variants"][0]["ndbank"] = invalid
            with pytest.raises(DeviceCatalogIntegrityError, match="invalid nDBANK"):
                validate_product_qualification(record, changed)


@pytest.mark.parametrize("changes", [
    {"execution_authorized": True},
    {"hardware_runtime_ready": True},
    {"catalog_level": 1},
    {"job_selectable": False},
    {"ppu_readiness_source": "FAMILY_DERIVED"},
    {"operations": {}},
])
def test_projection_rejects_inconsistent_results(changes) -> None:
    registry = get_default_programming_qualification_registry()
    record = registry._catalog.resolve("STMicroelectronics", "STM32F103C8T6")
    source = registry.describe(record.vendor, record.identifier)
    source.update(changes)
    with pytest.raises(DeviceCatalogIntegrityError):
        project_product_qualification(record, source)

@pytest.mark.parametrize("mutation", [
    "wrong_icpn", "wrong_provider", "missing_configuration", "wrong_site",
    "failed_configuration", "invented_socket", "duplicate_configuration",
])
def test_product_read_validator_rejects_inconsistent_physical_configuration(mutation) -> None:
    registry = get_default_programming_qualification_registry()
    record = registry._catalog.resolve("STMicroelectronics", "STM32F103C8T6")
    product = project_product_qualification(record, registry.describe(record.vendor, record.identifier))
    configurations = product["verified_configurations"]
    first = configurations[0]
    if mutation == "wrong_icpn":
        first["identity"]["icpn"] = "OTHER"
    elif mutation == "wrong_provider":
        first["engine"]["provider_id"] = "other"
    elif mutation == "missing_configuration":
        configurations.clear()
    elif mutation == "wrong_site":
        first["ppu_site"]["site_id"] = 0
    elif mutation == "failed_configuration":
        first["result"] = "FAILED"
    elif mutation == "invented_socket":
        product["socket_ready"] = True
    else:
        configurations.append(deepcopy(first))
    with pytest.raises(DeviceCatalogIntegrityError):
        validate_product_qualification(record, product)


def test_product_read_validator_rejects_embedded_engineering_fields() -> None:
    registry = get_default_programming_qualification_registry()
    record = registry._catalog.resolve("STMicroelectronics", "STM32F103C8T6")
    product = project_product_qualification(record, registry.describe(record.vendor, record.identifier))
    product["verified_configurations"][0]["evidence"] = [{"path": "engineering/receipt.json"}]
    with pytest.raises(DeviceCatalogIntegrityError, match="non-product fields"):
        validate_product_qualification(record, product)


@pytest.mark.parametrize("mutation", ["provider", "profile", "erase", "anchor", "socket"])
def test_product_read_validator_rejects_inconsistent_family_ready(mutation) -> None:
    registry = get_default_programming_qualification_registry()
    record, source = next(
        (record, source) for record in registry._catalog.records
        if (source := registry.describe(record.vendor, record.identifier)).get("family_ready")
    )
    product = project_product_qualification(record, source)
    family = product["family_ready"]
    if mutation == "provider":
        family["provider"]["version"] = "other"
    elif mutation == "profile":
        family["programming_profile_id"] = "other"
    elif mutation == "erase":
        family["erase_unit_bytes"] *= 2
    elif mutation == "anchor":
        family["anchor_configuration_id"] = ""
    else:
        product["socket_ready"] = True
    with pytest.raises(DeviceCatalogIntegrityError):
        validate_product_qualification(record, product)

def test_product_identity_does_not_retain_embedded_engineering_source_locks() -> None:
    from dataclasses import replace

    catalog = get_default_device_catalog()
    record = catalog.resolve("STMicroelectronics", "STM32F103C8T6")
    source = replace(record, source_reference="https://www.st.com/resource/en/datasheet/stm32f103.pdf?raw_sha256=secret#evidence; docs/evidence/private.json",
                     catalog_origin="data/device-catalog/research/locked.csv")
    projected = project_product_record(source)
    assert projected.source_reference == "https://www.st.com/resource/en/datasheet/stm32f103.pdf"
    assert projected.catalog_origin == "official-product-catalog"
    assert projected.identifier == source.identifier and projected.package == source.package
    assert project_product_record(projected) == projected
    assert project_product_record(replace(source, source_reference="docs/evidence/receipt.json")).source_reference is None


def test_h7_source_only_sector_projection_preserves_exact_geometry() -> None:
    registry = get_default_programming_qualification_registry()
    for icpn, count in (("STM32H730VBT6", 1), ("STM32H723VET6", 4), ("STM32H733VGT6", 8),
                        ("STM32H730IBK6QTR", 1), ("STM32H725AGI3", 8), ("STM32H735VGY6TR", 8)):
        row = registry._catalog.resolve("STMicroelectronics", icpn)
        source = registry.describe(row.vendor, row.identifier)
        product = project_product_qualification(row, source)
        assert product["programming"] == source["programming"]
        assert product["catalog_level"] == 2 and product["execution_authorized"] is False
        variants = product["programming"]["flash_geometry"]["variants"]
        assert len(variants) == 1 and variants[0]["bank_mode"] == "single"
        assert len(variants[0]["sectors"]) == count
        validate_product_qualification(row, product)
