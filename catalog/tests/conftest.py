"""Research Catalog tests: the repository root makes the ``catalog`` research
package importable beside the installed Product distribution."""
import sqlite3
import sys
import json
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
for path in (Path(__file__).resolve().parent, ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))


@pytest.fixture(scope="session")
def publisher_baseline(tmp_path_factory):
    """Import the canonical qualified Engineering Catalog once per test session."""
    from catalog.catalog_engineering_repository import CatalogEngineeringRepository
    from catalog.qualification.programming_qualification import get_default_programming_qualification_registry
    from plasma_web.device_catalog import default_catalog_manifest_path

    path = tmp_path_factory.mktemp("publisher-baseline") / "baseline.sqlite3"
    repo = CatalogEngineeringRepository(path)
    registry = get_default_programming_qualification_registry()
    revision = repo.import_verified_manifest(default_catalog_manifest_path(), qualification_registry=registry)
    return path, revision


def _clone_publisher_baseline(baseline: Path, destination: Path) -> None:
    """Copy committed pages, including WAL contents, into an independent database."""
    assert not destination.exists()
    with closing(sqlite3.connect(baseline.resolve().as_uri() + "?mode=ro", uri=True)) as source:
        with closing(sqlite3.connect(destination)) as target:
            source.backup(target)


@pytest.fixture
def clone_publisher_baseline(publisher_baseline):
    baseline, _ = publisher_baseline

    def clone(destination: Path) -> None:
        _clone_publisher_baseline(baseline, destination)

    return clone


def _publisher_fixture(tmp_path: Path, baseline_pair):
    from catalog.catalog_engineering_repository import CatalogEngineeringRepository
    from catalog.qualification.programming_qualification import get_default_programming_qualification_registry
    from plasma_web.device_catalog import get_default_device_catalog

    baseline, initial = baseline_pair
    path = tmp_path / "published.sqlite3"
    _clone_publisher_baseline(baseline, path)
    repo = CatalogEngineeringRepository(path)
    registry = get_default_programming_qualification_registry()
    source = get_default_device_catalog()
    st = next(row for row in source.records if row.identifier == "STM32F103C8T6")
    candidate = next(row for row in source.records
                     if registry.describe(row.vendor, row.identifier)["catalog_level"] == 1)
    record = replace(st, identifier="STM32F103C8T6-TEST-EXACT",
                     source_reference="https://example.test/official/exact-and-route",
                     source_authority="STMicroelectronics official",
                     source_type="official_exact_and_route",
                     catalog_origin="data-only-publication-test")
    l1 = registry.describe(candidate.vendor, candidate.identifier).copy()
    l1["route_evidence"] = "https://example.test/official/exact-and-route"
    return repo, initial, record, l1, registry.describe(st.vendor, st.identifier)


@pytest.fixture
def publisher_fixture(tmp_path: Path, publisher_baseline):
    return _publisher_fixture(tmp_path, publisher_baseline)


@pytest.fixture(scope="session")
def representative_publisher_baseline(tmp_path_factory):
    """Small canonical-row fixture for generic transaction contracts only.

    The source loader is substituted for this isolated import; the real
    Publisher, storage, qualification descriptions and export checks are
    not patched. Full manifest admission/parity and exact L2 contracts
    continue to exercise the entire real Catalog separately.
    """
    import hashlib
    from types import SimpleNamespace
    from unittest.mock import patch

    from catalog.catalog_engineering_repository import CatalogEngineeringRepository
    from catalog.qualification.programming_qualification import get_default_programming_qualification_registry
    from plasma_web.device_catalog import DeviceCatalog, default_catalog_manifest_path

    registry = get_default_programming_qualification_registry()
    source = registry._catalog
    chosen = {}
    # Include one canonical record per available manufacturer/level pair.
    # Keep the exact ST seed and first L1 used by the existing transaction fixture.
    for row in source.records:
        level = registry.describe(row.vendor, row.identifier)["catalog_level"]
        chosen.setdefault((row.vendor, level), row)
    st = source.resolve("STMicroelectronics", "STM32F103C8T6")
    l1 = next(row for row in source.records
              if registry.describe(row.vendor, row.identifier)["catalog_level"] == 1)
    assert st is not None
    keys = {(row.vendor, row.identifier) for row in (*chosen.values(), st, l1)}
    records = tuple(row for row in source.records if (row.vendor, row.identifier) in keys)
    assert 0 < len(records) < source.size
    assert {registry.describe(row.vendor, row.identifier)["catalog_level"] for row in records} == {0, 1, 2, 3}
    assert {row.vendor for row in records} == {row.vendor for row in source.records}
    digest = hashlib.sha256(repr((source.revision_sha256, sorted(keys))).encode()).hexdigest()
    subset = DeviceCatalog(records, catalog_id=source.catalog_id,
                           catalog_version=source.catalog_version,
                           status=source.status, revision_sha256=digest)
    fixture_registry = SimpleNamespace(_catalog=subset, describe=registry.describe)
    path = tmp_path_factory.mktemp("representative-publisher") / "baseline.sqlite3"
    repo = CatalogEngineeringRepository(path)
    with patch.object(DeviceCatalog, "from_manifest", return_value=subset):
        revision = repo.import_verified_manifest(default_catalog_manifest_path(),
                                                 qualification_registry=fixture_registry)
    snapshot = repo.read_active()
    assert snapshot.catalog.records == records
    assert len(snapshot.qualifications) == len(records)
    assert all(snapshot.qualifications[(row.vendor.casefold(), row.identifier.casefold())]
               == registry.describe(row.vendor, row.identifier) for row in records)
    return path, revision


@pytest.fixture
def representative_publisher_fixture(tmp_path: Path, representative_publisher_baseline):
    return _publisher_fixture(tmp_path, representative_publisher_baseline)
