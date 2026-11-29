"""CQES product projection: exact qualification parity without engineering files."""
from __future__ import annotations

import json
from copy import deepcopy

import pytest

from plasma_web.catalog_product_projection import project_product_qualification
from plasma_web.catalog_sqlite_repository import CatalogSqliteShadowRepository
from plasma_web.device_catalog import DeviceCatalogIntegrityError, get_default_device_catalog
from plasma_web.programming_qualification import get_default_programming_qualification_registry


def test_current_canonical_catalog_product_projection() -> None:
    catalog = get_default_device_catalog()
    registry = get_default_programming_qualification_registry()
    rows = CatalogSqliteShadowRepository.prepare_product_rows(catalog, registry)
    assert len(rows) == catalog.size
    assert len({(vendor, icpn) for vendor, icpn, _, _ in rows}) == catalog.size
    levels = dict.fromkeys(range(4), 0)
    for vendor, icpn, record_json, qualification_json in rows:
        record = catalog.resolve(vendor, icpn)
        assert record is not None
        assert json.loads(record_json)["identifier"] == record.identifier
        source = registry.describe(record.vendor, record.identifier)
        product = json.loads(qualification_json)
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
