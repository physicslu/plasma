"""Research Catalog tests: the repository root makes the ``catalog`` research
package importable beside the installed Product distribution."""
import sqlite3
import sys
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


@pytest.fixture
def publisher_fixture(tmp_path: Path, publisher_baseline):
    from catalog.catalog_engineering_repository import CatalogEngineeringRepository
    from catalog.qualification.programming_qualification import get_default_programming_qualification_registry
    from plasma_web.device_catalog import get_default_device_catalog

    baseline, initial = publisher_baseline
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
