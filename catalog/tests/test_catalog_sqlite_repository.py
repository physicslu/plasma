"""Host-only acceptance for Catalog Database v1 SQLite shadow migration."""
from __future__ import annotations

from catalog_admission_expectations import manifest_count

import json
import sqlite3
import hashlib
import threading
from contextlib import closing
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch

import pytest

from plasma_web.catalog_sqlite_repository import CatalogSqliteShadowRepository
from catalog.catalog_engineering_repository import CatalogEngineeringRepository
from catalog import catalog_engineering_repository as engineering_repository_module
from plasma_web.device_catalog import (
    DeviceCatalog,
    DeviceCatalogIntegrityError,
    default_catalog_manifest_path,
    get_default_device_catalog,
)
from catalog.qualification.programming_qualification import get_default_programming_qualification_registry
from catalog.qualification.openocd_software_qualification import (
    get_default_openocd_software_qualification_registry,
)


def _current_source_lock_id() -> str:
    """Route references name the current (Unified) provider source lock."""
    return get_default_openocd_software_qualification_registry().source_lock_id
from plasma_web.catalog_sqlite_selector import read_selector_view
from plasma_web import legacy_device_selector as selector
from catalog import catalog_engineering_display as engineering_display


@pytest.fixture
def source_catalog() -> DeviceCatalog:
    return get_default_device_catalog()


def test_real_production_manifest_full_records_metadata_and_search_parity(
    tmp_path: Path, source_catalog: DeviceCatalog
) -> None:
    db = tmp_path / "catalog-shadow.sqlite3"
    shadow = CatalogEngineeringRepository(db)
    revision = shadow.import_verified_manifest(default_catalog_manifest_path())
    actual = shadow.verify_parity(default_catalog_manifest_path())
    assert actual.revision_sha256 == revision
    assert actual.catalog.records == source_catalog.records
    assert actual.catalog.metadata == source_catalog.metadata
    assert actual.qualifications == {}
    assert shadow.import_verified_manifest(default_catalog_manifest_path()) == revision
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM catalog_revisions").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM catalog_records").fetchone()[0] == source_catalog.size
    for term in ("STM32F103", "STM32F103C8T6", "MCX", "microchip", "R8", "STMicroelectronics"):
        for offset, limit in ((0, 10), (3, 7), (50, 20)):
            left = source_catalog.search_with_total(term, offset=offset, limit=limit)
            right = actual.catalog.search_with_total(term, offset=offset, limit=limit)
            assert right == left
    if source_catalog.records:
        first = source_catalog.records[0]
        assert actual.catalog.resolve(first.vendor.upper(), first.identifier.lower()) == first
    assert not (tmp_path / "catalog-shadow.sqlite3").is_dir()


def test_shadow_captures_unmodified_l0_to_l3_projections_and_never_execution(
    tmp_path: Path, source_catalog: DeviceCatalog
) -> None:
    registry = get_default_programming_qualification_registry()
    repo = CatalogEngineeringRepository(tmp_path / "qualified-shadow.db")
    revision = repo.import_verified_manifest(
        default_catalog_manifest_path(), qualification_registry=registry
    )
    snapshot = repo.verify_parity(default_catalog_manifest_path(), qualification_registry=registry)
    assert snapshot.revision_sha256 == revision
    assert len(snapshot.qualifications) == source_catalog.size
    assert all(row["execution_authorized"] is False for row in snapshot.qualifications.values())
    assert all(row["job_selectable"] is (row["catalog_level"] >= 2)
               for row in snapshot.qualifications.values())
    assert sum(q["catalog_level"] >= 2 for q in snapshot.qualifications.values()) == (
        registry.summary["catalog_level_2_programmable_exact_icpns"]
    )
    assert sum(q["catalog_level"] == 3 for q in snapshot.qualifications.values()) == (
        registry.summary["catalog_level_3_verified_exact_icpns"]
    )
    assert snapshot.catalog.records == source_catalog.records


def test_vfqfpn36_ten_isolated_stage_publish_and_rollback(tmp_path: Path) -> None:
    from collections import Counter
    from catalog.qualification.openocd_software_qualification import VFQFPN36_QUALIFICATION_REL, ROOT

    catalog = get_default_device_catalog()
    registry = get_default_programming_qualification_registry()
    packet = json.loads((ROOT / VFQFPN36_QUALIFICATION_REL).read_text())
    exact = {item["icpn"] for item in packet["records"]}
    assert len(exact) == 10

    class BeforeVFQFPN:
        _catalog = catalog

        def describe(self, vendor, icpn):
            q = json.loads(json.dumps(registry.describe(vendor, icpn)))
            if icpn in exact:
                q.update(state="CANDIDATE", reviewed=False, catalog_level=1,
                         catalog_level_state="PROGRAMMING_CANDIDATE", job_selectable=False,
                         provider=None, programming=None, operations={})
            return q

    repo = CatalogEngineeringRepository(tmp_path / "vfqfpn36.sqlite3")
    before_revision = repo.import_verified_manifest(default_catalog_manifest_path(),
                                                    qualification_registry=BeforeVFQFPN())
    before = repo.read_active()
    assert Counter(q["catalog_level"] for q in before.qualifications.values()) == {
        0: 204, 1: manifest_count() - 204 - (2154 - 10) - 77, 2: 2154 - 10, 3: 77,
    }
    preserved_l3 = {key: q for key, q in before.qualifications.items()
                    if q["catalog_level"] == 3}
    changes = []
    for icpn in sorted(exact):
        record = catalog.resolve("STMicroelectronics", icpn)
        q = json.loads(json.dumps(registry.describe(record.vendor, record.identifier)))
        _reviewed_l2_packet(record, q, tmp_path / f"{icpn}.json")
        changes.append({"record": asdict(record), "qualification": q})
    assert len(repo.validate_changes(changes)) == 10
    bad = json.loads(json.dumps(changes[0]))
    bad["qualification"]["programming"]["flash_geometry"]["main_flash_size_bytes"] += 1024
    with pytest.raises(DeviceCatalogIntegrityError):
        repo.stage_revision([bad], actor="vfqfpn-test")
    staged = repo.stage_revision(changes, actor="vfqfpn-test")
    assert repo.read_active().revision_sha256 == before_revision
    published = repo.publish_staged(staged, actor="vfqfpn-test")
    assert repo.publish_staged(staged, actor="vfqfpn-test") == published
    after = repo.read_active()
    assert Counter(q["catalog_level"] for q in after.qualifications.values()) == {
        0: 204, 1: manifest_count() - 204 - 2154 - 77, 2: 2154, 3: 77,
    }
    assert {key: q for key, q in after.qualifications.items() if q["catalog_level"] == 3} == preserved_l3
    for icpn in exact:
        assert after.qualifications[("stmicroelectronics", icpn.casefold())]["job_selectable"]
    for icpn in ("STM32F100VET6", "STM32F101RBH6", "STM32F103RBH6R",
                 "STM32F103RBH6RTR", "STM32F105RCT6V", "STM32F105RCT6W"):
        assert after.qualifications[("stmicroelectronics", icpn.casefold())]["catalog_level"] == 1
    repo.rollback(before_revision, actor="vfqfpn-test")
    assert repo.read_active().revision_sha256 == before_revision


def test_shadow_rejects_different_qualification_catalog(
    tmp_path: Path, source_catalog: DeviceCatalog
) -> None:
    class WrongRegistry:
        _catalog = DeviceCatalog(
            source_catalog.records[:-1],
            revision_sha256="different",
        )

    repo = CatalogEngineeringRepository(tmp_path / "shadow.sqlite3")
    with pytest.raises(DeviceCatalogIntegrityError, match="qualification source/Catalog mismatch"):
        repo.import_verified_manifest(
            default_catalog_manifest_path(), qualification_registry=WrongRegistry()
        )
    assert not repo.path.exists()


def test_shadow_duplicate_identity_aborts_without_changing_active_revision(
    tmp_path: Path, source_catalog: DeviceCatalog
) -> None:
    repo = CatalogEngineeringRepository(tmp_path / "shadow.sqlite3")
    original = repo.import_verified_manifest(default_catalog_manifest_path())
    duplicate = DeviceCatalog(
        [source_catalog.records[0], replace(source_catalog.records[0], identifier=source_catalog.records[0].identifier.lower())],
        catalog_id=source_catalog.catalog_id,
        catalog_version=source_catalog.catalog_version,
        status="production",
        revision_sha256=source_catalog.revision_sha256,
    )
    with patch("plasma_web.catalog_sqlite_repository.DeviceCatalog.from_manifest", return_value=duplicate):
        with pytest.raises(DeviceCatalogIntegrityError, match="duplicate or unadmitted"):
            repo.import_verified_manifest(default_catalog_manifest_path())
    assert repo.read_active().revision_sha256 == original
    assert repo.read_active().size == source_catalog.size


def test_shadow_rejects_mutated_sqlite_rows_or_missing_db(
    tmp_path: Path,
) -> None:
    db = tmp_path / "catalog-shadow.sqlite3"
    repo = CatalogEngineeringRepository(db)
    with pytest.raises(DeviceCatalogIntegrityError, match="missing"):
        repo.read_active()
    repo.import_verified_manifest(default_catalog_manifest_path())
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE catalog_records SET record_json = ? WHERE ordinal = 0",
            (json.dumps({"fake": "part"}),),
        )
    with pytest.raises(DeviceCatalogIntegrityError, match="digest"):
        repo.read_active()


def test_incompatible_schema_fails_closed(tmp_path: Path) -> None:
    db = tmp_path / "future-catalog.sqlite3"
    with sqlite3.connect(db) as conn:
        conn.execute("PRAGMA user_version = 999")
    repo = CatalogEngineeringRepository(db)
    with pytest.raises(DeviceCatalogIntegrityError, match="unsupported SQLite Catalog schema"):
        repo.read_active()
    with pytest.raises(DeviceCatalogIntegrityError, match="unsupported SQLite Catalog schema"):
        repo.import_verified_manifest(default_catalog_manifest_path())


def _observe_product(repo, tmp_path: Path, monkeypatch) -> Path:
    """Export the active engineering revision and point the Product Selector at it.

    The Product Selector reads only Product v5 artifacts; observing an
    engineering publication means going through the real Publisher export.
    """
    import secrets
    target = tmp_path / f"product-{secrets.token_hex(6)}.sqlite3"
    repo.export_product_snapshot(target, expected_source_revision=repo.read_active().revision_sha256,
                                 actor="catalog-test")
    monkeypatch.setenv(selector.SQLITE_SELECTOR_DB_ENV, str(target))
    return target


def _ship(repo, tmp_path: Path) -> tuple[Path, str]:
    """Engineering Publisher export of the active revision (a Product artifact)."""
    import secrets
    target = tmp_path / f"artifact-{secrets.token_hex(6)}.sqlite3"
    revision = repo.export_product_snapshot(target, expected_source_revision=repo.read_active().revision_sha256,
                                            actor="publisher")
    return target, revision


def _controller(initial_product_artifact, tmp_path: Path, monkeypatch):
    """A Controller Product DB seeded from the current Engineering publication.

    Customer LOCAL records, links and the Selector live in the Product DB;
    Official changes arrive only as installed Product artifacts.
    """
    artifact, revision = initial_product_artifact
    product = CatalogSqliteShadowRepository(tmp_path / "controller.sqlite3")
    product.seed_product_snapshot(artifact, expected_revision=revision, actor="installer")
    monkeypatch.setenv(selector.SQLITE_SELECTOR_DB_ENV, str(product.path))
    return product, revision


def _install(repo, product, tmp_path: Path) -> str:
    artifact, revision = _ship(repo, tmp_path)
    return product.install_product_revision(artifact, expected_revision=revision,
                                            expected_parent=product.read_active().revision_sha256,
                                            actor="installer")


@pytest.fixture(scope="module")
def publisher_baseline(tmp_path_factory):
    """Import the canonical qualified Engineering Catalog once per module."""
    path = tmp_path_factory.mktemp("publisher-baseline") / "baseline.sqlite3"
    repo = CatalogEngineeringRepository(path)
    registry = get_default_programming_qualification_registry()
    revision = repo.import_verified_manifest(default_catalog_manifest_path(), qualification_registry=registry)
    return path, revision


@pytest.fixture(scope="module")
def initial_product_artifact(publisher_baseline, tmp_path_factory):
    """One real Publisher export for the common pristine Controller state."""
    path, _ = publisher_baseline
    artifact, revision = _ship(CatalogEngineeringRepository(path),
                               tmp_path_factory.mktemp("initial-product-artifact"))
    digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    yield artifact, revision
    # Controller seed must read the shared artifact without modifying it.
    assert hashlib.sha256(artifact.read_bytes()).hexdigest() == digest


def _clone_publisher_baseline(baseline: Path, destination: Path) -> None:
    """Copy committed pages, including WAL contents, into an independent database."""
    assert not destination.exists()
    with closing(sqlite3.connect(baseline.resolve().as_uri() + "?mode=ro", uri=True)) as source:
        with closing(sqlite3.connect(destination)) as target:
            source.backup(target)


@pytest.fixture
def publisher_fixture(tmp_path: Path, publisher_baseline):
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


def test_publisher_baseline_clones_are_independent(tmp_path: Path, publisher_baseline) -> None:
    baseline, revision = publisher_baseline
    first = tmp_path / "first.sqlite3"
    second = tmp_path / "second.sqlite3"
    _clone_publisher_baseline(baseline, first)
    with closing(sqlite3.connect(first)) as conn:
        with conn:
            conn.execute("PRAGMA user_version = 999")
    _clone_publisher_baseline(baseline, second)
    with closing(sqlite3.connect(baseline.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        original_version = conn.execute("PRAGMA user_version").fetchone()[0]
    assert original_version != 999
    with closing(sqlite3.connect(second)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == original_version
    assert CatalogEngineeringRepository(second).read_active().revision_sha256 == revision


def _reviewed_l2_packet(record, l2, evidence_path: Path) -> None:
    reviewed = {
        "schema_version": "catalog-l2-reviewed-evidence-v2",
        "manufacturer": record.vendor, "exact_icpn": record.identifier,
        "exact_applicability": record.identifier,
        "source_authority": record.source_authority,
        "source_reference": record.source_reference,
        "provider": {key: l2["provider"][key] for key in
                     ("provider_id", "version", "source_commit", "target_config", "flash_driver")},
        "profile": {key: l2["programming"][key] for key in
                    ("programming_profile_id", "memory_geometry_profile_id", "flash_geometry")},
        "operations": l2["operations"],
        "official_exact_source": None, "applicability": None,
        "review_status": "ADMITTED", "reviewer": "test-reviewer",
        "fact_references": {key: "test-document section 1" for key in
                            ("identity", "route", "geometry", "operations")},
    }
    evidence_path.write_text(json.dumps(reviewed), encoding="utf-8")
    l2["publication_evidence"] = {
        "manufacturer": record.vendor, "exact_icpn": record.identifier,
        "source_authority": record.source_authority, "source_reference": record.source_reference,
        "source_path": str(evidence_path),
        "source_sha256": hashlib.sha256(evidence_path.read_bytes()).hexdigest(),
        "provider_id": l2["provider"]["provider_id"],
        "provider_version": l2["provider"]["version"],
        "profile_id": l2["programming"]["programming_profile_id"],
    }


def test_f102_thirteen_isolated_l1_to_l2_publish_and_rollback(tmp_path: Path) -> None:
    from collections import Counter

    catalog = get_default_device_catalog()
    registry = get_default_programming_qualification_registry()
    exacts = [row for row in catalog.records if row.identifier.startswith("STM32F102")]
    assert len(exacts) == 13
    keys = {(row.vendor.casefold(), row.identifier.casefold()) for row in exacts}

    class BeforeF102:
        _catalog = catalog

        def describe(self, manufacturer, exact_icpn):
            q = registry.describe(manufacturer, exact_icpn)
            if (manufacturer.casefold(), exact_icpn.casefold()) not in keys:
                return q
            q = json.loads(json.dumps(q))
            q.update(state="CANDIDATE", reviewed=False, catalog_level=1,
                     catalog_level_state="PROGRAMMING_CANDIDATE", job_selectable=False,
                     provider=None, programming=None, operations={})
            q.pop("qualification_gaps", None)
            return q

    repo = CatalogEngineeringRepository(tmp_path / "f102-isolated.sqlite3")
    initial = repo.import_verified_manifest(default_catalog_manifest_path(),
                                            qualification_registry=BeforeF102())
    before = repo.read_active()
    old_l3 = {key: q for key, q in before.qualifications.items()
              if q["catalog_level"] == 3}
    assert Counter(q["catalog_level"] for q in before.qualifications.values()) == {
        0: 204, 1: manifest_count() - 204 - (2154 - 13) - 77, 2: 2154 - 13, 3: 77,
    }
    changes = []
    for row in exacts:
        q = json.loads(json.dumps(registry.describe(row.vendor, row.identifier)))
        _reviewed_l2_packet(row, q, tmp_path / f"{row.identifier}-reviewed.json")
        changes.append({"record": asdict(row), "qualification": q})
    assert len(repo.validate_changes(changes)) == 13
    for field, value in (("provider", {**changes[0]["qualification"]["provider"],
                                          "source_commit": "0" * 40}),
                         ("programming", {**changes[0]["qualification"]["programming"],
                                           "memory_geometry_profile_id": "wrong"})):
        bad = json.loads(json.dumps(changes[0]))
        bad["qualification"][field] = value
        with pytest.raises(DeviceCatalogIntegrityError):
            repo.validate_changes([bad])
    bad = json.loads(json.dumps(changes[0]))
    bad["record"]["package"] = "LFBGA"
    with pytest.raises(DeviceCatalogIntegrityError):
        repo.validate_changes([bad])
    assert repo.read_active().revision_sha256 == initial
    stage = repo.stage_revision(changes, actor="f102-test")
    published = repo.publish_staged(stage, actor="f102-test")
    assert repo.publish_staged(stage, actor="f102-test") == published
    after = repo.read_active()
    assert Counter(q["catalog_level"] for q in after.qualifications.values()) == {
        0: 204, 1: manifest_count() - 204 - 2154 - 77, 2: 2154, 3: 77,
    }
    assert {key: q for key, q in after.qualifications.items()
            if q["catalog_level"] == 3} == old_l3
    assert all(after.qualifications[key]["job_selectable"] for key in keys)
    repo.rollback(initial, actor="f102-test")
    assert repo.read_active().revision_sha256 == initial


@pytest.mark.parametrize("series,expected", [
    (("STM32F030", "STM32F070"), 22),
    (("STM32F051",), 52),
    (("STM32F031",), 32),
    (("STM32F042", "STM32F048"), 33),
    (("STM32F071", "STM32F072", "STM32F078"), 66),
    (("STM32F091", "STM32F098"), 42),
    (("STM32F038", "STM32F058"), 15),
])
def test_stm32f0_isolated_publication_and_rollback(
    tmp_path: Path, series: tuple[str, ...], expected: int,
) -> None:
    """Exact F0 promotions preserve L3 and reject a substituted geometry."""
    from collections import Counter

    catalog = get_default_device_catalog()
    registry = get_default_programming_qualification_registry()
    exacts = [row for row in catalog.records
              if row.subfamily in series and row.identifier != "STM32F058T8Y6TR"]
    assert len(exacts) == expected
    keys = {(row.vendor.casefold(), row.identifier.casefold()) for row in exacts}

    class BeforeF0:
        _catalog = catalog

        def describe(self, manufacturer, exact_icpn):
            q = json.loads(json.dumps(registry.describe(manufacturer, exact_icpn)))
            if (manufacturer.casefold(), exact_icpn.casefold()) in keys:
                q.update(state="UNKNOWN", reviewed=False, catalog_level=1,
                         catalog_level_state="PROGRAMMING_CANDIDATE", job_selectable=False,
                         provider=None, programming=None, operations={})
            return q

    repo = CatalogEngineeringRepository(tmp_path / "f0-isolated.sqlite3")
    initial = repo.import_verified_manifest(default_catalog_manifest_path(),
                                            qualification_registry=BeforeF0())
    before = repo.read_active()
    before_counts = Counter(q["catalog_level"] for q in before.qualifications.values())
    old_l3 = {key: q for key, q in before.qualifications.items()
              if q["catalog_level"] == 3}
    changes = []
    for row in exacts:
        q = json.loads(json.dumps(registry.describe(row.vendor, row.identifier)))
        assert q["catalog_level"] == 2 and q["state"] == "SUPPORTED"
        _reviewed_l2_packet(row, q, tmp_path / f"{row.identifier}-reviewed.json")
        changes.append({"record": asdict(row), "qualification": q})
    assert len(repo.validate_changes(changes)) == expected
    bad = json.loads(json.dumps(changes[0]))
    bad["qualification"]["programming"]["flash_geometry"]["erase_unit_bytes"] *= 2
    with pytest.raises(DeviceCatalogIntegrityError):
        repo.validate_changes([bad])
    duplicate = [changes[0], changes[0]]
    with pytest.raises(DeviceCatalogIntegrityError):
        repo.validate_changes(duplicate)
    staged = repo.stage_revision(changes, actor="stm32f0-test")
    published = repo.publish_staged(staged, actor="stm32f0-test")
    after = repo.read_active()
    after_counts = Counter(q["catalog_level"] for q in after.qualifications.values())
    assert after_counts[1] == before_counts[1] - expected
    assert after_counts[2] == before_counts[2] + expected
    assert after_counts[3] == before_counts[3] == 77
    assert {key: q for key, q in after.qualifications.items()
            if q["catalog_level"] == 3} == old_l3
    assert all(after.qualifications[key]["job_selectable"] for key in keys)
    repo.rollback(initial, actor="stm32f0-test")
    assert repo.read_active().revision_sha256 == initial


def test_f101_thirty_isolated_l1_to_l2_publish_and_rollback(tmp_path: Path) -> None:
    from collections import Counter

    catalog = get_default_device_catalog()
    registry = get_default_programming_qualification_registry()
    exacts = [row for row in catalog.records
              if row.identifier.startswith("STM32F101") and row.base_device[10] in "468B"
              and row.identifier != "STM32F101RBH6"]
    assert len(exacts) == 30
    keys = {(row.vendor.casefold(), row.identifier.casefold()) for row in exacts}

    class BeforeF101:
        _catalog = catalog

        def describe(self, manufacturer, exact_icpn):
            q = registry.describe(manufacturer, exact_icpn)
            if (manufacturer.casefold(), exact_icpn.casefold()) not in keys:
                return q
            q = json.loads(json.dumps(q))
            q.update(state="CANDIDATE", reviewed=False, catalog_level=1,
                     catalog_level_state="PROGRAMMING_CANDIDATE", job_selectable=False,
                     provider=None, programming=None, operations={})
            q.pop("qualification_gaps", None)
            return q

    repo = CatalogEngineeringRepository(tmp_path / "f101-isolated.sqlite3")
    initial = repo.import_verified_manifest(default_catalog_manifest_path(),
                                            qualification_registry=BeforeF101())
    before = repo.read_active()
    old_l3 = {key: q for key, q in before.qualifications.items()
              if q["catalog_level"] == 3}
    assert Counter(q["catalog_level"] for q in before.qualifications.values()) == {
        0: 204, 1: manifest_count() - 204 - (2154 - 30) - 77, 2: 2154 - 30, 3: 77,
    }
    changes = []
    for row in exacts:
        q = json.loads(json.dumps(registry.describe(row.vendor, row.identifier)))
        _reviewed_l2_packet(row, q, tmp_path / f"{row.identifier}-reviewed.json")
        changes.append({"record": asdict(row), "qualification": q})
    assert len(repo.validate_changes(changes)) == 30
    for field, value in (("provider", {**changes[0]["qualification"]["provider"],
                                          "source_commit": "0" * 40}),
                         ("programming", {**changes[0]["qualification"]["programming"],
                                           "memory_geometry_profile_id": "wrong"})):
        bad = json.loads(json.dumps(changes[0]))
        bad["qualification"][field] = value
        with pytest.raises(DeviceCatalogIntegrityError):
            repo.validate_changes([bad])
    bad = json.loads(json.dumps(changes[0]))
    bad["record"]["package"] = "TFBGA"
    with pytest.raises(DeviceCatalogIntegrityError):
        repo.validate_changes([bad])
    assert repo.read_active().revision_sha256 == initial
    stage = repo.stage_revision(changes, actor="f101-test")
    published = repo.publish_staged(stage, actor="f101-test")
    assert repo.publish_staged(stage, actor="f101-test") == published
    after = repo.read_active()
    assert Counter(q["catalog_level"] for q in after.qualifications.values()) == {
        0: 204, 1: manifest_count() - 204 - 2154 - 77, 2: 2154, 3: 77,
    }
    assert {key: q for key, q in after.qualifications.items()
            if q["catalog_level"] == 3} == old_l3
    assert all(after.qualifications[key]["job_selectable"] for key in keys)
    assert after.qualifications[("stmicroelectronics", "stm32f101rbh6")]["catalog_level"] == 1
    repo.rollback(initial, actor="f101-test")
    assert repo.read_active().revision_sha256 == initial


def test_f101_high_xl_24_isolated_publish_preserves_customer_profiles(tmp_path: Path) -> None:
    from collections import Counter

    catalog = get_default_device_catalog()
    registry = get_default_programming_qualification_registry()
    exacts = [row for row in catalog.records
              if row.identifier.startswith("STM32F101") and row.base_device[10] in "CDEFG"]
    assert len(exacts) == 24
    keys = {(row.vendor.casefold(), row.identifier.casefold()) for row in exacts}

    class BeforeHighXL:
        _catalog = catalog

        def describe(self, manufacturer, exact_icpn):
            q = json.loads(json.dumps(registry.describe(manufacturer, exact_icpn)))
            if (manufacturer.casefold(), exact_icpn.casefold()) in keys:
                q.update(state="CANDIDATE", reviewed=False, catalog_level=1,
                         catalog_level_state="PROGRAMMING_CANDIDATE", job_selectable=False,
                         provider=None, programming=None, operations={})
                q.pop("qualification_gaps", None)
            return q

    repo = CatalogEngineeringRepository(tmp_path / "f101-high-xl-isolated.sqlite3")
    initial = repo.import_verified_manifest(default_catalog_manifest_path(),
                                            qualification_registry=BeforeHighXL())
    before = repo.read_active()
    assert Counter(q["catalog_level"] for q in before.qualifications.values()) == {
        0: 204, 1: manifest_count() - 204 - (2154 - 24) - 77, 2: 2154 - 24, 3: 77,
    }
    old_l3 = {key: q for key, q in before.qualifications.items()
              if q["catalog_level"] == 3}
    customer = {
        "record": {"vendor": "STMicroelectronics", "identifier": "CUSTOM-F101-HIL",
                   "family": "Customer F1", "package": "LQFP64", "flash_size": "768 KiB"},
        "profile": {"profile_id": "customer-f101-profile", "provider_id": "customer-vendor",
                    "operations": ["erase", "program"],
                    "source_evidence": ["customer-provenance-1"]},
    }
    repo.save_local_records([customer], actor="test-owner")
    saved_profile = repo.local_records()
    controller_profile = {"profile_id": "controller-f101-profile", "official": False,
                          "execution_authorized": False, "catalog_level": 1,
                          "job_selectable": False}
    repo.put_local_profile("controller-a", "STMicroelectronics", "STM32F101RFT6",
                           controller_profile, actor="test-owner")
    changes = []
    for row in exacts:
        q = json.loads(json.dumps(registry.describe(row.vendor, row.identifier)))
        _reviewed_l2_packet(row, q, tmp_path / f"{row.identifier}-reviewed.json")
        changes.append({"record": asdict(row), "qualification": q})
    assert len(repo.validate_changes(changes)) == 24
    for field, value in (("provider", {**changes[0]["qualification"]["provider"],
                                          "source_commit": "0" * 40}),
                         ("programming", {**changes[0]["qualification"]["programming"],
                                           "memory_geometry_profile_id": "wrong"})):
        bad = json.loads(json.dumps(changes[0]))
        bad["qualification"][field] = value
        with pytest.raises(DeviceCatalogIntegrityError):
            repo.validate_changes([bad])
    bad = json.loads(json.dumps(changes[0]))
    bad["record"]["package"] = "TFBGA"
    with pytest.raises(DeviceCatalogIntegrityError):
        repo.validate_changes([bad])
    stage = repo.stage_revision(changes, actor="f101-high-xl-test")
    published = repo.publish_staged(stage, actor="f101-high-xl-test")
    assert repo.publish_staged(stage, actor="f101-high-xl-test") == published
    after = repo.read_active()
    assert Counter(q["catalog_level"] for q in after.qualifications.values()) == {
        0: 204, 1: manifest_count() - 204 - 2154 - 77, 2: 2154, 3: 77,
    }
    assert {key: q for key, q in after.qualifications.items()
            if q["catalog_level"] == 3} == old_l3
    assert all(after.qualifications[key]["job_selectable"] for key in keys)
    assert after.qualifications[("stmicroelectronics", "stm32f101rbh6")]["catalog_level"] == 1
    assert repo.local_records() == saved_profile
    assert repo.get_local_profile("controller-a", "STMicroelectronics", "STM32F101RFT6") == controller_profile
    repo.rollback(initial, actor="f101-high-xl-test")
    assert repo.read_active().revision_sha256 == initial
    assert repo.local_records() == saved_profile
    assert repo.get_local_profile("controller-a", "STMicroelectronics", "STM32F101RFT6") == controller_profile


def test_f100_61_isolated_publish_rollback_and_profile_preservation(tmp_path: Path) -> None:
    from collections import Counter

    catalog = get_default_device_catalog()
    registry = get_default_programming_qualification_registry()
    exacts = [row for row in catalog.records if row.identifier.startswith("STM32F100") and row.identifier != "STM32F100VET6"]
    assert len(exacts) == 60
    keys = {(row.vendor.casefold(), row.identifier.casefold()) for row in exacts}

    class BeforeF100:
        _catalog = catalog

        def describe(self, manufacturer, exact_icpn):
            q = json.loads(json.dumps(registry.describe(manufacturer, exact_icpn)))
            if (manufacturer.casefold(), exact_icpn.casefold()) in keys:
                q.update(state="CANDIDATE", reviewed=False, catalog_level=1,
                         catalog_level_state="PROGRAMMING_CANDIDATE", job_selectable=False,
                         provider=None, programming=None, operations={})
                q.pop("qualification_gaps", None)
            return q

    repo = CatalogEngineeringRepository(tmp_path / "f100-isolated.sqlite3")
    initial = repo.import_verified_manifest(default_catalog_manifest_path(),
                                            qualification_registry=BeforeF100())
    before = repo.read_active()
    assert Counter(q["catalog_level"] for q in before.qualifications.values()) == {
        0: 204, 1: manifest_count() - 204 - (2154 - 60) - 77, 2: 2154 - 60, 3: 77,
    }
    old_l3 = {key: q for key, q in before.qualifications.items()
              if q["catalog_level"] == 3}
    customer = {"record": {"vendor": "STMicroelectronics", "identifier": "CUSTOM-F100",
                            "family": "Customer F1", "package": "LQFP64", "flash_size": "64 KiB"},
                "profile": {"profile_id": "customer-f100-profile", "provider_id": "customer-vendor",
                            "operations": ["erase", "program"], "source_evidence": ["customer-source"]}}
    repo.save_local_records([customer], actor="test-owner")
    saved_local = repo.local_records()
    controller_profile = {"profile_id": "controller-f100-profile", "official": False,
                          "execution_authorized": False}
    repo.put_local_profile("controller-a", "STMicroelectronics", "STM32F100R8H6B",
                           controller_profile, actor="test-owner")
    changes = []
    for row in exacts:
        q = json.loads(json.dumps(registry.describe(row.vendor, row.identifier)))
        _reviewed_l2_packet(row, q, tmp_path / f"{row.identifier}-reviewed.json")
        changes.append({"record": asdict(row), "qualification": q})
    assert len(repo.validate_changes(changes)) == 60
    for field, value in (("provider", {**changes[0]["qualification"]["provider"],
                                          "source_commit": "0" * 40}),
                         ("programming", {**changes[0]["qualification"]["programming"],
                                           "memory_geometry_profile_id": "wrong"})):
        bad = json.loads(json.dumps(changes[0]))
        bad["qualification"][field] = value
        with pytest.raises(DeviceCatalogIntegrityError):
            repo.validate_changes([bad])
    bad = json.loads(json.dumps(changes[0]))
    bad["record"]["pin_count"] = "36"
    with pytest.raises(DeviceCatalogIntegrityError):
        repo.validate_changes([bad])
    stage = repo.stage_revision(changes, actor="f100-test")
    published = repo.publish_staged(stage, actor="f100-test")
    assert repo.publish_staged(stage, actor="f100-test") == published
    after = repo.read_active()
    assert Counter(q["catalog_level"] for q in after.qualifications.values()) == {
        0: 204, 1: manifest_count() - 204 - 2154 - 77, 2: 2154, 3: 77,
    }
    assert {key: q for key, q in after.qualifications.items()
            if q["catalog_level"] == 3} == old_l3
    assert all(after.qualifications[key]["job_selectable"] for key in keys)
    assert after.qualifications[("stmicroelectronics", "stm32f100vet6")]["catalog_level"] == 1
    assert repo.local_records() == saved_local
    assert repo.get_local_profile("controller-a", "STMicroelectronics", "STM32F100R8H6B") == controller_profile
    repo.rollback(initial, actor="f100-test")
    assert repo.read_active().revision_sha256 == initial
    assert repo.local_records() == saved_local
    assert repo.get_local_profile("controller-a", "STMicroelectronics", "STM32F100R8H6B") == controller_profile


def test_connectivity_30_isolated_publish_rollback_and_profile_preservation(tmp_path: Path) -> None:
    from collections import Counter

    catalog = get_default_device_catalog()
    registry = get_default_programming_qualification_registry()
    exacts = [row for row in catalog.records
              if row.identifier.startswith(("STM32F105", "STM32F107"))
              and row.identifier not in {"STM32F105RCT6V", "STM32F105RCT6W"}]
    assert len(exacts) == 28
    keys = {(row.vendor.casefold(), row.identifier.casefold()) for row in exacts}

    class BeforeConnectivity:
        _catalog = catalog

        def describe(self, manufacturer, exact_icpn):
            q = json.loads(json.dumps(registry.describe(manufacturer, exact_icpn)))
            if (manufacturer.casefold(), exact_icpn.casefold()) in keys:
                q.update(state="CANDIDATE", reviewed=False, catalog_level=1,
                         catalog_level_state="PROGRAMMING_CANDIDATE", job_selectable=False,
                         provider=None, programming=None, operations={})
                q.pop("qualification_gaps", None)
            return q

    repo = CatalogEngineeringRepository(tmp_path / "connectivity-isolated.sqlite3")
    initial = repo.import_verified_manifest(default_catalog_manifest_path(),
                                            qualification_registry=BeforeConnectivity())
    before = repo.read_active()
    assert Counter(q["catalog_level"] for q in before.qualifications.values()) == {
        0: 204, 1: manifest_count() - 204 - (2154 - 28) - 77, 2: 2154 - 28, 3: 77,
    }
    old_l3 = {key: q for key, q in before.qualifications.items()
              if q["catalog_level"] == 3}
    customer = {"record": {"vendor": "STMicroelectronics", "identifier": "CUSTOM-Connectivity",
                            "family": "Customer F1", "package": "LQFP64", "flash_size": "64 KiB"},
                "profile": {"profile_id": "customer-connectivity-profile", "provider_id": "customer-vendor",
                            "operations": ["erase", "program"], "source_evidence": ["customer-source"]}}
    repo.save_local_records([customer], actor="test-owner")
    saved_local = repo.local_records()
    controller_profile = {"profile_id": "controller-connectivity-profile", "official": False,
                          "execution_authorized": False}
    repo.put_local_profile("controller-a", "STMicroelectronics", "STM32F105R8T6",
                           controller_profile, actor="test-owner")
    changes = []
    for row in exacts:
        q = json.loads(json.dumps(registry.describe(row.vendor, row.identifier)))
        _reviewed_l2_packet(row, q, tmp_path / f"{row.identifier}-reviewed.json")
        changes.append({"record": asdict(row), "qualification": q})
    assert len(repo.validate_changes(changes)) == 28
    for field, value in (("provider", {**changes[0]["qualification"]["provider"],
                                          "source_commit": "0" * 40}),
                         ("programming", {**changes[0]["qualification"]["programming"],
                                           "memory_geometry_profile_id": "wrong"})):
        bad = json.loads(json.dumps(changes[0]))
        bad["qualification"][field] = value
        with pytest.raises(DeviceCatalogIntegrityError):
            repo.validate_changes([bad])
    bad = json.loads(json.dumps(changes[0]))
    bad["record"]["pin_count"] = "36"
    with pytest.raises(DeviceCatalogIntegrityError):
        repo.validate_changes([bad])
    bga = next(change for change in changes if change["record"]["package"] == "LFBGA")
    bad = json.loads(json.dumps(bga))
    bad["record"]["package"] = "LQFP"
    with pytest.raises(DeviceCatalogIntegrityError):
        repo.validate_changes([bad])
    stage = repo.stage_revision(changes, actor="connectivity-test")
    published = repo.publish_staged(stage, actor="connectivity-test")
    assert repo.publish_staged(stage, actor="connectivity-test") == published
    after = repo.read_active()
    assert Counter(q["catalog_level"] for q in after.qualifications.values()) == {
        0: 204, 1: manifest_count() - 204 - 2154 - 77, 2: 2154, 3: 77,
    }
    assert {key: q for key, q in after.qualifications.items()
            if q["catalog_level"] == 3} == old_l3
    assert all(after.qualifications[key]["job_selectable"] for key in keys)
    assert after.qualifications[("stmicroelectronics", "stm32f105rct6v")]["catalog_level"] == 1
    assert repo.local_records() == saved_local
    assert repo.get_local_profile("controller-a", "STMicroelectronics", "STM32F105R8T6") == controller_profile
    repo.rollback(initial, actor="connectivity-test")
    assert repo.read_active().revision_sha256 == initial
    assert repo.local_records() == saved_local
    assert repo.get_local_profile("controller-a", "STMicroelectronics", "STM32F105R8T6") == controller_profile


def test_data_only_publish_l1_search_rollback_and_audit(publisher_fixture, tmp_path: Path, monkeypatch) -> None:
    repo, initial, record, l1, _ = publisher_fixture
    _observe_product(repo, tmp_path, monkeypatch)
    assert selector.search_response("q=STM32F103C8T6-TEST-EXACT")[1]["total_count"] == 0
    stage = repo.stage_revision([{"record": asdict(record), "qualification": l1}], actor="catalog-owner")
    assert repo.read_active().revision_sha256 == initial
    published = repo.publish_staged(stage, actor="catalog-owner")
    assert published != initial
    assert repo.publish_staged(stage, actor="catalog-owner") == published
    _observe_product(repo, tmp_path, monkeypatch)
    status, body = selector.search_response("q=STM32F103C8T6-TEST-EXACT")
    assert status == 200 and body["total_count"] == 1
    item = body["results"][0]
    assert item["catalog_level"] == 1 and item["job_selectable"] is False
    assert item["catalog"]["revision_sha256"] != record.catalog_revision_sha256
    assert item["selected_profile"] is None
    assert item["manufacturer_device_basic_profile"] is None
    assert item["backend_providers"] == []
    assert selector.search_response("q=STM32F103C8T6-TEST-EXACT&levels=2,3")[1]["total_count"] == 0
    repo.rollback(initial, actor="catalog-owner")
    assert repo.read_active().revision_sha256 == initial
    _observe_product(repo, tmp_path, monkeypatch)
    assert selector.search_response("q=STM32F103C8T6-TEST-EXACT")[1]["total_count"] == 0
    with sqlite3.connect(repo.path) as conn:
        actions = [row[0] for row in conn.execute("SELECT action FROM catalog_audit_events ORDER BY event_id")]
    assert actions == ["STAGE", "PUBLISH", "ROLLBACK"]


def test_l1_to_l2_requires_evidence_and_known_provider_profile(publisher_fixture, tmp_path: Path, monkeypatch) -> None:
    repo, initial, record, l1, supported = publisher_fixture
    baseline_l3 = {key for key, q in repo.read_active().qualifications.items()
                   if q["catalog_level"] == 3}
    repo.publish_staged(repo.stage_revision([{"record": asdict(record), "qualification": l1}], actor="owner"), actor="owner")
    l2 = json.loads(json.dumps(supported))
    l2.update(catalog_level=2, catalog_level_state="PROGRAMMABLE", ppu_ready=False,
              socket_ready=False, ppu_readiness_source=None, family_ready=None,
              verified_configurations=[])
    evidence_path = tmp_path / "reviewed-source.json"
    reviewed = {
        "schema_version": "catalog-l2-reviewed-evidence-v2",
        "manufacturer": record.vendor, "exact_icpn": record.identifier,
        "exact_applicability": record.identifier,
        "source_authority": record.source_authority,
        "source_reference": record.source_reference,
        "provider": {key: l2["provider"][key] for key in
                     ("provider_id", "version", "source_commit", "target_config", "flash_driver")},
        "profile": {key: l2["programming"][key] for key in
                    ("programming_profile_id", "memory_geometry_profile_id", "flash_geometry")},
        "operations": l2["operations"],
        "official_exact_source": None, "applicability": None,
        "review_status": "ADMITTED", "reviewer": "test-reviewer",
        "fact_references": {key: "test-document section 1" for key in
                            ("identity", "route", "geometry", "operations")},
    }
    evidence_path.write_text(json.dumps(reviewed), encoding="utf-8")
    l2["publication_evidence"] = {
        "manufacturer": record.vendor, "exact_icpn": record.identifier,
        "source_authority": record.source_authority, "source_reference": record.source_reference,
        "source_path": str(evidence_path),
        "source_sha256": hashlib.sha256(evidence_path.read_bytes()).hexdigest(),
        "provider_id": l2["provider"]["provider_id"],
        "provider_version": l2["provider"]["version"],
        "profile_id": l2["programming"]["programming_profile_id"],
    }
    with pytest.raises(DeviceCatalogIntegrityError, match="evidence"):
        repo.stage_revision([{"record": asdict(record), "qualification": {**l2, "publication_evidence": None}}], actor="owner")
    bad = json.loads(json.dumps(l2))
    bad["provider"]["provider_id"] = "invented-provider"
    with pytest.raises(DeviceCatalogIntegrityError, match="evidence"):
        repo.stage_revision([{"record": asdict(record), "qualification": bad}], actor="owner")
    for field, value in (("exact_applicability", "different-part"), ("review_status", "CANDIDATE")):
        mismatched = {**reviewed, field: value}
        evidence_path.write_text(json.dumps(mismatched), encoding="utf-8")
        bad = json.loads(json.dumps(l2))
        bad["publication_evidence"]["source_sha256"] = hashlib.sha256(evidence_path.read_bytes()).hexdigest()
        with pytest.raises(DeviceCatalogIntegrityError, match="reviewed facts"):
            repo.stage_revision([{"record": asdict(record), "qualification": bad}], actor="owner")
    evidence_path.write_text(json.dumps(reviewed), encoding="utf-8")
    bad = json.loads(json.dumps(l2))
    bad["programming"]["programming_profile_id"] = "wrong-profile"
    with pytest.raises(DeviceCatalogIntegrityError, match="evidence"):
        repo.stage_revision([{"record": asdict(record), "qualification": bad}], actor="owner")
    with pytest.raises(DeviceCatalogIntegrityError, match="exact applicability authority missing"):
        repo.stage_revision([{"record": asdict(record), "qualification": l2}], actor="owner")
    assert repo.read_active().qualifications[(record.vendor.casefold(), record.identifier.casefold())]["catalog_level"] == 1
    assert {key for key, q in repo.read_active().qualifications.items() if q["catalog_level"] == 3} == baseline_l3


def test_l1_to_l2_uses_existing_exact_provider_applicability(tmp_path: Path, monkeypatch) -> None:
    registry = get_default_programming_qualification_registry()
    catalog = get_default_device_catalog()
    # Use an approved L2 exact ICPN, not the direct HIL anchor on which
    # existing Family Ready L3 rows depend.
    record = next(row for row in catalog.records if row.identifier == "STM32F103T8U6")
    supported = registry.describe(record.vendor, record.identifier)
    assert supported["catalog_level"] == 2
    assert not supported["verified_configurations"]
    l1 = json.loads(json.dumps(supported))
    l1.update(catalog_level=1, catalog_level_state="PROGRAMMING_CANDIDATE", state="CANDIDATE",
              reviewed=False, job_selectable=False, provider=None, programming=None,
              operations={}, ppu_ready=False, socket_ready=False, verified_configurations=[])
    class L1Baseline:
        _catalog = catalog
        def describe(self, manufacturer, exact_icpn):
            return l1 if (manufacturer, exact_icpn) == (record.vendor, record.identifier) else registry.describe(manufacturer, exact_icpn)
    repo = CatalogEngineeringRepository(tmp_path / "promote.sqlite3")
    initial = repo.import_verified_manifest(default_catalog_manifest_path(), qualification_registry=L1Baseline())
    l2 = json.loads(json.dumps(supported))
    l2.update(catalog_level=2, catalog_level_state="PROGRAMMABLE", ppu_ready=False,
              socket_ready=False, ppu_readiness_source=None, family_ready=None,
              verified_configurations=[])
    evidence_path = tmp_path / "reviewed-source.json"
    _reviewed_l2_packet(record, l2, evidence_path)
    bad = json.loads(json.dumps(l2))
    bad["programming"]["flash_geometry"]["main_flash_start"] = "0x08001000"
    _reviewed_l2_packet(record, bad, evidence_path)
    with pytest.raises(DeviceCatalogIntegrityError, match="Provider/Profile/geometry/operations"):
        repo.stage_revision([{"record": asdict(record), "qualification": bad}], actor="owner")
    bad = json.loads(json.dumps(l2))
    bad["operations"]["erase"]["basis"] = "invented"
    _reviewed_l2_packet(record, bad, evidence_path)
    with pytest.raises(DeviceCatalogIntegrityError, match="Provider/Profile/geometry/operations"):
        repo.stage_revision([{"record": asdict(record), "qualification": bad}], actor="owner")
    bad_record = replace(record, source_reference="https://example.test/forged-source")
    bad = json.loads(json.dumps(l2))
    _reviewed_l2_packet(bad_record, bad, evidence_path)
    with pytest.raises(DeviceCatalogIntegrityError, match="exact ICPN/source applicability"):
        repo.stage_revision([{"record": asdict(bad_record), "qualification": bad}], actor="owner")
    bad = json.loads(json.dumps(l2))
    bad["physical_programming_qualified"] = True
    _reviewed_l2_packet(record, bad, evidence_path)
    with pytest.raises(DeviceCatalogIntegrityError, match="L2 cannot claim physical qualification"):
        repo.stage_revision([{"record": asdict(record), "qualification": bad}], actor="owner")
    _reviewed_l2_packet(record, l2, evidence_path)
    stage = repo.stage_revision([{"record": asdict(record), "qualification": l2}], actor="owner")
    source_bytes = evidence_path.read_bytes()
    evidence_path.write_text("tampered", encoding="utf-8")
    stored_path = repo._evidence_file(hashlib.sha256(source_bytes).hexdigest())
    stored_path.write_text("tampered", encoding="utf-8")
    before = repo.read_active().revision_sha256
    with pytest.raises(DeviceCatalogIntegrityError, match="Evidence content digest"):
        repo.publish_staged(stage, actor="owner")
    assert repo.read_active().revision_sha256 == before
    stored_path.write_bytes(source_bytes)
    revision = repo.publish_staged(stage, actor="owner")
    engineering = repo.read_active()
    catalog, qualifications = engineering.catalog, engineering.qualifications
    assert catalog.resolve(record.vendor, record.identifier)
    assert qualifications[(record.vendor.casefold(), record.identifier.casefold())]["catalog_level"] == 2
    assert "source_path" not in qualifications[(record.vendor.casefold(), record.identifier.casefold())]["publication_evidence"]
    assert qualifications[(record.vendor.casefold(), record.identifier.casefold())]["publication_evidence"]["reviewer"] == "test-reviewer"
    assert set(qualifications[(record.vendor.casefold(), record.identifier.casefold())]["publication_evidence"]["fact_references"]) == {"identity", "route", "geometry", "operations"}
    _observe_product(repo, tmp_path, monkeypatch)
    status, body = selector.search_response(f"q={record.identifier}&levels=2,3")
    assert status == 200 and body["total_count"] >= 1
    matching = next(item for item in body["results"] if item["icpn"] == record.identifier)
    assert matching["programming_qualification"]["provider"]["provider_id"] == "plasma-openocd"
    assert revision != initial
    target = tmp_path / "product.sqlite3"
    product_revision = repo.export_product_snapshot(target, expected_source_revision=revision, actor="owner")
    # Evidence must remain in engineering, while the artifact is readable
    # independently even if the engineering receipt becomes unavailable.
    assert stored_path.read_bytes() == source_bytes
    stored_path.unlink()
    product = CatalogEngineeringRepository(target).read_product_snapshot(expected_revision=product_revision)
    projected = product.qualifications[(record.vendor.casefold(), record.identifier.casefold())]
    assert projected["catalog_level"] == 2
    assert "publication_evidence" not in projected
    with pytest.raises(DeviceCatalogIntegrityError):
        repo.export_product_snapshot(tmp_path / "invalid.sqlite3", expected_source_revision=revision, actor="owner")
    assert not (tmp_path / "invalid.sqlite3").exists()


def test_rollback_rejects_cross_revision_l3_loss_without_audit(tmp_path: Path) -> None:
    registry = get_default_programming_qualification_registry()
    catalog = get_default_device_catalog()
    record = next(row for row in catalog.records if row.identifier == "STM32F103C8T6")
    supported = registry.describe(record.vendor, record.identifier)
    l1 = json.loads(json.dumps(supported))
    l1.update(catalog_level=1, catalog_level_state="PROGRAMMING_CANDIDATE", state="CANDIDATE",
              reviewed=False, job_selectable=False, provider=None, programming=None,
              operations={}, ppu_ready=False, socket_ready=False, verified_configurations=[])
    class L1Baseline:
        _catalog = catalog
        def describe(self, manufacturer, exact_icpn):
            return l1 if (manufacturer, exact_icpn) == (record.vendor, record.identifier) else registry.describe(manufacturer, exact_icpn)
    repo = CatalogEngineeringRepository(tmp_path / "rollback-l3.sqlite3")
    older = repo.import_verified_manifest(default_catalog_manifest_path(), qualification_registry=L1Baseline())
    l3 = json.loads(json.dumps(supported))
    _reviewed_l2_packet(record, l3, tmp_path / "l3-reviewed.json")
    active = repo.publish_staged(
        repo.stage_revision([{"record": asdict(record), "qualification": l3}], actor="owner"), actor="owner"
    )
    with sqlite3.connect(repo.path) as conn:
        audit_before = conn.execute("SELECT count(*) FROM catalog_audit_events").fetchone()[0]
    with pytest.raises(DeviceCatalogIntegrityError, match="L3 revision"):
        repo.rollback(older, actor="owner")
    assert repo.read_active().revision_sha256 == active
    with sqlite3.connect(repo.path) as conn:
        assert conn.execute("SELECT count(*) FROM catalog_audit_events").fetchone()[0] == audit_before


def test_historical_ufqfpn36_route_rejects_corrected_vfqfpn36_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from catalog.qualification.openocd_software_qualification import (
        APPLICABILITY_REL, get_default_openocd_software_qualification_registry,
    )

    registry = get_default_programming_qualification_registry()
    provider = get_default_openocd_software_qualification_registry()
    assert provider is not None
    record = registry._catalog.resolve("STMicroelectronics", "STM32F103T8U6")
    assert record is not None and registry.describe(record.vendor, record.identifier)["catalog_level"] == 2
    assert (record.vendor, record.identifier) in provider.reviewed_exact_keys
    repo = CatalogEngineeringRepository(tmp_path / "data-only-l2.sqlite3")
    initial = repo.import_verified_manifest(default_catalog_manifest_path(), qualification_registry=registry)
    initial_l3 = {key: value for key, value in repo.read_active().qualifications.items()
                  if value["catalog_level"] == 3}
    # A pure data revision can be published while the product software stays fixed.
    l1 = json.loads(json.dumps(registry.describe(record.vendor, record.identifier)))
    l1.update(state="CANDIDATE", reviewed=False, catalog_level=1,
              catalog_level_state="PROGRAMMING_CANDIDATE", job_selectable=False,
              provider=None, programming=None, operations={})
    stage_l1 = repo.stage_revision([{"record": asdict(record), "qualification": l1}], actor="owner")
    l1_revision = repo.publish_staged(stage_l1, actor="owner")
    assert l1_revision != initial

    reference = registry.describe("STMicroelectronics", "STM32F103C8T6")
    l2 = json.loads(json.dumps(reference))
    geometry_id = "stm32f103t8-64k-catalog-v1"
    l2.update(registry_id="catalog-data-only-openocd-stm32f103-medium-v1",
              catalog_level=2, catalog_level_state="PROGRAMMABLE", ppu_ready=False,
              socket_ready=False, ppu_readiness_source=None, family_ready=None,
              verified_configurations=[])
    l2["programming"]["memory_geometry_profile_id"] = geometry_id
    source_url = "https://www.st.com/en/microcontrollers-microprocessors/stm32f103t8.html"
    official_bytes = b"<html><title>STM32F103T8 - ST</title><body>Part Number: STM32F103T8U6, STM32F103T8U6TR</body></html>"
    source_response = [official_bytes]
    fetches = []
    def fetch(url):
        fetches.append(url)
        return source_response[0] if url == source_url else b""
    monkeypatch.setattr(CatalogEngineeringRepository, "_fetch_official_exact_source",
                        staticmethod(fetch))
    exact_evidence_id = repo.acquire_exact_evidence(record, kind="manufacturer_https", source_revision="st-page-v1")
    assert repo.acquire_exact_evidence(record, kind="manufacturer_https", source_revision="st-page-v1") == exact_evidence_id
    assert fetches == [source_url]
    applicability = json.loads((provider._root / APPLICABILITY_REL).read_text(encoding="utf-8"))
    ordering_lock = applicability["manufacturer_authority"]["ordering"]
    authority = json.loads((provider._root / ordering_lock["path"]).read_text(encoding="utf-8"))
    packet_path = tmp_path / "data-only-reviewed.json"
    _reviewed_l2_packet(record, l2, packet_path)
    packet = json.loads(packet_path.read_text(encoding="utf-8"))
    packet["official_exact_source"] = {"kind": "manufacturer_https", "url": source_url,
                                       "sha256": hashlib.sha256(official_bytes).hexdigest(),
                                       "evidence_id": exact_evidence_id}
    group = provider._programming_groups_by_profile["stm32f1-medium-density-flash-v0"]
    route_path = "release/openocd-qualification/catalog-stm32f103-medium-vfqfpn36-route-v1.json"
    route_bytes = (provider._root / route_path).read_bytes()
    route = json.loads(route_bytes)
    packet["applicability"] = {
        "base_device": record.base_device,
        "density_class": "medium",
        "ordering_authority_id": authority["authority_id"],
        "ordering_source_blob": ordering_lock["git_blob_sha1"],
        "provider_source_lock_id": provider.historical_source_lock_id,
        "programming_group_id": provider._programming_groups_by_profile[
            "stm32f1-medium-density-flash-v0"]["group_id"],
        "geometry_id": geometry_id,
        "package_route_source": {"path": route_path,
                                 "sha256": hashlib.sha256(route_bytes).hexdigest()},
        "package_route": route["package_route"],
    }
    packet["fact_references"] = {
        "identity": f"{source_url}#{record.identifier}",
        "route": f"{provider.source_lock_id}#{provider.provider['target_config']}",
        "geometry": (f"{record.source_reference}#DS5319 Rev 20;"
                     f"st_pm0075_rev2:{group['manufacturer_evidence']['source_lock']['st_pm0075_rev2']}"),
        "operations": f"{provider.qualification_id}#{group['group_id']}",
    }
    def stage_packet(candidate: dict, *, candidate_record=record) -> str:
        packet_path.write_text(json.dumps(candidate), encoding="utf-8")
        l2["publication_evidence"]["source_sha256"] = hashlib.sha256(packet_path.read_bytes()).hexdigest()
        return repo.stage_revision([{"record": asdict(candidate_record), "qualification": l2}], actor="owner")

    # The historical ordering and package-route locks still describe UFQFPN36.
    # They must not qualify the corrected VFQFPN36 Production row by alias.
    assert record.package == "VFQFPN"
    assert route["catalog_package"] == "UFQFPN"
    with pytest.raises(DeviceCatalogIntegrityError, match="manufacturer identity/geometry conflicts"):
        stage_packet(packet)
    active = repo.read_active()
    assert active.qualifications[(record.vendor.casefold(), record.identifier.casefold())]["catalog_level"] == 1
    assert {key: value for key, value in active.qualifications.items()
            if value["catalog_level"] == 3} == initial_l3


def test_xl_exact_twenty_isolated_publish_and_rollback(tmp_path: Path) -> None:
    from collections import Counter
    from catalog.qualification.openocd_software_qualification import (
        APPLICABILITY_REL, XL_QUALIFICATION_REL,
        get_default_openocd_software_qualification_registry,
    )

    registry = get_default_programming_qualification_registry()
    provider = get_default_openocd_software_qualification_registry()
    assert provider is not None
    catalog = get_default_device_catalog()
    xl = json.loads((provider._root / XL_QUALIFICATION_REL).read_text())
    exacts = {item["icpn"] for item in xl["records"]}
    assert len(exacts) == 20

    class BeforeXL:
        _catalog = catalog

        def describe(self, vendor, icpn):
            value = json.loads(json.dumps(registry.describe(vendor, icpn)))
            if icpn in exacts:
                value.update(state="CANDIDATE", reviewed=False, catalog_level=1,
                             catalog_level_state="PROGRAMMING_CANDIDATE", job_selectable=False,
                             provider=None, programming=None, operations={})
            return value

    repo = CatalogEngineeringRepository(tmp_path / "xl-only.sqlite3")
    before = repo.import_verified_manifest(default_catalog_manifest_path(),
                                           qualification_registry=BeforeXL())
    snapshot = repo.read_active()
    assert Counter(q["catalog_level"] for q in snapshot.qualifications.values()) == {
        0: 204, 1: manifest_count() - 204 - (2154 - 20) - 77, 2: 2154 - 20, 3: 77,
    }
    old_l3 = {key: (snapshot.catalog.resolve(*key), value)
              for key, value in snapshot.qualifications.items()
              if value["catalog_level"] == 3}
    group = xl["manufacturer_programming_group"]
    applicability = json.loads((provider._root / APPLICABILITY_REL).read_text())
    ordering_lock = applicability["manufacturer_authority"]["ordering"]
    ordering = json.loads((provider._root / ordering_lock["path"]).read_text())
    identity_lock = applicability["manufacturer_authority"]["production_exact_identity"]
    changes = []
    for item in xl["records"]:
        record = catalog.resolve("STMicroelectronics", item["icpn"])
        assert record is not None
        q = json.loads(json.dumps(registry.describe(record.vendor, record.identifier)))
        assert q["catalog_level"] == 2 and q["execution_authorized"] is False
        size = item["main_flash_size_bytes"] // 1024
        geometry_id = f"{record.base_device.lower()}-{size}k-catalog-v1"
        q["programming"]["memory_geometry_profile_id"] = geometry_id
        packet_path = tmp_path / f"{record.identifier}-reviewed.json"
        _reviewed_l2_packet(record, q, packet_path)
        packet = json.loads(packet_path.read_text())
        evidence_id = repo.acquire_exact_evidence(
            record, kind="locked_production_identity",
            source_revision=identity_lock["git_blob_sha1"])
        packet["official_exact_source"] = {
            "kind": "locked_production_identity", "path": identity_lock["path"],
            "git_blob_sha1": identity_lock["git_blob_sha1"],
            "exact_icpn": record.identifier, "evidence_id": evidence_id,
        }
        route_lock = item["package_route"]
        route_bytes = (provider._root / route_lock["path"]).read_bytes()
        assert hashlib.sha1(b"blob " + str(len(route_bytes)).encode() + b"\0" +
                            route_bytes).hexdigest() == route_lock["git_blob_sha1"]
        route = json.loads(route_bytes)
        packet["applicability"] = {
            "base_device": record.base_device, "density_class": "xl",
            "ordering_authority_id": ordering["authority_id"],
            "ordering_source_blob": ordering_lock["git_blob_sha1"],
            "provider_source_lock_id": provider.historical_source_lock_id,
            "programming_group_id": group["group_id"],
            "geometry_id": geometry_id,
            "package_route_source": {"path": route_lock["path"],
                                     "sha256": hashlib.sha256(route_bytes).hexdigest()},
            "package_route": route["package_route"],
        }
        packet["fact_references"] = {
            "identity": f"{identity_lock['path']}#{record.identifier}",
            "route": f"{provider.source_lock_id}#{provider.provider['target_config']}",
            "geometry": (f"{record.source_reference}#{ordering['records']['STM32F103']['bands'][-1]['document']};"
                         f"st_pm0068_documentary_review:"
                         f"{group['manufacturer_evidence']['source_lock']['st_pm0068_documentary_review']}"),
            "operations": f"{provider.qualification_id}#{group['group_id']}",
        }
        packet_path.write_text(json.dumps(packet))
        q["publication_evidence"]["source_sha256"] = hashlib.sha256(packet_path.read_bytes()).hexdigest()
        changes.append({"record": asdict(record), "qualification": q})

    assert len(repo.validate_changes(changes)) == 20
    bad_capacity = json.loads(json.dumps(changes[0]))
    bad_capacity["qualification"]["programming"]["flash_geometry"]["main_flash_size_bytes"] += 2048
    with pytest.raises(DeviceCatalogIntegrityError, match="reviewed facts|geometry"):
        repo.validate_changes([bad_capacity])
    bad_provider = json.loads(json.dumps(changes[0]))
    bad_provider["qualification"]["provider"]["source_commit"] = "0" * 40
    with pytest.raises(DeviceCatalogIntegrityError, match="reviewed facts|Provider"):
        repo.validate_changes([bad_provider])
    bad_package = json.loads(json.dumps(changes[0]))
    bad_package["record"]["package"] = "LFBGA" if bad_package["record"]["package"] == "LQFP" else "LQFP"
    with pytest.raises(DeviceCatalogIntegrityError, match="reviewed facts|identity|applicability"):
        repo.validate_changes([bad_package])
    packet_file = tmp_path / f"{changes[0]['record']['identifier']}-reviewed.json"
    original_packet = packet_file.read_bytes()
    wrong_route = json.loads(original_packet)
    wrong_route["applicability"]["package_route"]["swclk"]["pin"] = 0
    packet_file.write_text(json.dumps(wrong_route))
    bad_route = json.loads(json.dumps(changes[0]))
    bad_route["qualification"]["publication_evidence"]["source_sha256"] = hashlib.sha256(
        packet_file.read_bytes()).hexdigest()
    with pytest.raises(DeviceCatalogIntegrityError, match="applicability"):
        repo.validate_changes([bad_route])
    packet_file.write_bytes(original_packet)
    stage = repo.stage_revision(changes, actor="xl-test")
    published = repo.publish_staged(stage, actor="xl-test")
    assert repo.publish_staged(stage, actor="xl-test") == published
    after = repo.read_active()
    assert Counter(q["catalog_level"] for q in after.qualifications.values()) == {
        0: 204, 1: manifest_count() - 204 - 2154 - 77, 2: 2154, 3: 77,
    }
    assert {key: (after.catalog.resolve(*key), value)
            for key, value in after.qualifications.items()
            if value["catalog_level"] == 3} == old_l3
    assert all(after.qualifications[("stmicroelectronics", name.casefold())]["catalog_level"] == 2
               for name in exacts)
    repo.rollback(before, actor="xl-test")
    assert repo.read_active().revision_sha256 == before


def test_low_density_twelve_publish_from_l1_without_active_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections import Counter
    from catalog.qualification.openocd_software_qualification import _git_blob_sha1
    from plasma_web.runtime_evidence_root import default_runtime_evidence_root

    registry = get_default_programming_qualification_registry()
    catalog = get_default_device_catalog()
    root = default_runtime_evidence_root()
    qualification = json.loads((root / "release/openocd-qualification/"
                                "openocd-0.12.0-stm32f103-low-density-12-v1.json").read_text())
    qualification_sha = hashlib.sha256((root / "release/openocd-qualification/"
        "openocd-0.12.0-stm32f103-low-density-12-v1.json").read_bytes()).hexdigest()
    app_lock = qualification["applicability"]
    app = json.loads((root / app_lock["path"]).read_text())
    exacts = {item["icpn"] for item in app["records"]}
    excluded = set(app["excluded_exact_icpns"])
    assert len(exacts) == 12 and len(excluded) == 3 and not (exacts & excluded)
    records = [catalog.resolve("STMicroelectronics", name) for name in sorted(exacts)]
    assert all(records)

    def l1(record):
        value = json.loads(json.dumps(registry.describe(record.vendor, record.identifier)))
        value.update(state="CANDIDATE", reviewed=False, catalog_level=1,
                     catalog_level_state="PROGRAMMING_CANDIDATE", job_selectable=False,
                     provider=None, programming=None, operations={})
        return value

    class BeforePublication:
        _catalog = catalog

        def describe(self, vendor, icpn):
            record = catalog.resolve(vendor, icpn)
            return l1(record) if icpn in exacts else registry.describe(vendor, icpn)

    repo = CatalogEngineeringRepository(tmp_path / "low-density.sqlite3")
    before = repo.import_verified_manifest(default_catalog_manifest_path(),
                                           qualification_registry=BeforePublication())
    old = repo.read_active()
    assert Counter(q["catalog_level"] for q in old.qualifications.values()) == {
        0: 204, 1: manifest_count() - 204 - (2154 - 12) - 77, 2: 2154 - 12, 3: 77,
    }
    assert all(old.qualifications[("stmicroelectronics", name.casefold())]["programming"] is None
               for name in exacts)
    old_l3 = {key: (old.catalog.resolve(*key), q) for key, q in old.qualifications.items()
              if q["catalog_level"] == 3}
    identity_lock = app["production_catalog"]
    group = qualification["manufacturer_programming_group"]
    changes = []
    for record in records:
        candidate = json.loads(json.dumps(registry.describe(record.vendor, record.identifier)))
        candidate["catalog_level"] = 2
        candidate["catalog_level_state"] = "PROGRAMMABLE"
        packet_path = tmp_path / (record.identifier + ".json")
        _reviewed_l2_packet(record, candidate, packet_path)
        packet = json.loads(packet_path.read_text())
        evidence_id = repo.acquire_exact_evidence(
            record, kind="locked_production_identity",
            source_revision=identity_lock["git_blob_sha1"])
        packet["official_exact_source"] = {
            "kind": "locked_production_identity", "path": identity_lock["path"],
            "git_blob_sha1": identity_lock["git_blob_sha1"],
            "exact_icpn": record.identifier, "evidence_id": evidence_id,
        }
        app_row = next(row for row in app["records"] if row["icpn"] == record.identifier)
        packet["applicability"] = {
            "base_device": record.base_device, "density_class": "low",
            "provider_source_lock_id": qualification["provider_source_lock_id"],
            "programming_group_id": group["group_id"],
            "qualification_sha256": qualification_sha,
            "profile_git_blob_sha1": qualification["programming_profile"]["git_blob_sha1"],
            "geometry_git_blob_sha1": app_row["geometry_git_blob_sha1"],
            "exact_applicability_git_blob_sha1": app_lock["git_blob_sha1"],
        }
        packet["fact_references"] = {
            "identity": f"{identity_lock['path']}#{record.identifier}",
            "route": f"{_current_source_lock_id()}#{record.target_config}",
            "geometry": f"{app_row['geometry_profile_path']}#{app_row['geometry_git_blob_sha1']}",
            "operations": f"{qualification['qualification_id']}#{group['group_id']}",
        }
        packet_path.write_text(json.dumps(packet))
        candidate["publication_evidence"]["source_sha256"] = hashlib.sha256(packet_path.read_bytes()).hexdigest()
        changes.append({"record": asdict(record), "qualification": candidate})
    with patch("catalog.qualification.programming_qualification.get_default_programming_qualification_registry",
               side_effect=AssertionError("static exact registry used by Publisher")):
        assert len(repo.validate_changes(changes)) == 12
    bad = json.loads(json.dumps(changes[0]))
    bad["qualification"]["programming"]["flash_geometry"]["page_count"] += 1
    with pytest.raises(DeviceCatalogIntegrityError, match="geometry|reviewed facts"):
        repo.stage_revision([bad], actor="owner")
    bad = json.loads(json.dumps(changes[0]))
    bad["qualification"]["operations"]["erase"]["scope"] = "full-bank erase"
    with pytest.raises(DeviceCatalogIntegrityError, match="reviewed facts"):
        repo.stage_revision([bad], actor="owner")
    bad = json.loads(json.dumps(changes[0]))
    bad["qualification"]["provider"]["version"] = "unreviewed"
    with pytest.raises(DeviceCatalogIntegrityError, match="evidence"):
        repo.stage_revision([bad], actor="owner")
    # A reviewed packet alone cannot promote a different, unqualified Provider.
    independent = json.loads(json.dumps(changes[0]))
    independent_path = tmp_path / (independent["record"]["identifier"] + ".json")
    original_packet = independent_path.read_bytes()
    independent_packet = json.loads(original_packet)
    independent["qualification"]["provider"]["provider_id"] = "unqualified-independent-provider"
    independent["qualification"]["publication_evidence"]["provider_id"] = "unqualified-independent-provider"
    independent_packet["provider"]["provider_id"] = "unqualified-independent-provider"
    independent_path.write_text(json.dumps(independent_packet))
    independent["qualification"]["publication_evidence"]["source_sha256"] = hashlib.sha256(
        independent_path.read_bytes()).hexdigest()
    with pytest.raises(DeviceCatalogIntegrityError, match="Provider/Profile/geometry/operations"):
        repo.stage_revision([independent], actor="owner")
    independent_path.write_bytes(original_packet)
    for vendor in ("NXP Semiconductors", "Microchip Technology"):
        copied_claim = json.loads(json.dumps(changes[0]))
        copied_claim["record"]["vendor"] = vendor
        copied_claim["qualification"]["publication_evidence"]["manufacturer"] = vendor
        with pytest.raises(DeviceCatalogIntegrityError, match="reviewed facts"):
            repo.stage_revision([copied_claim], actor="owner")
    forged_authority = json.loads(original_packet)
    forged_authority["applicability"]["qualification_sha256"] = "0" * 64
    independent_path.write_text(json.dumps(forged_authority))
    forged = json.loads(json.dumps(changes[0]))
    forged["qualification"]["publication_evidence"]["source_sha256"] = hashlib.sha256(
        independent_path.read_bytes()).hexdigest()
    with pytest.raises(DeviceCatalogIntegrityError, match="qualification authority"):
        repo.stage_revision([forged], actor="owner")
    independent_path.write_bytes(original_packet)
    with pytest.raises(DeviceCatalogIntegrityError, match="duplicate exact ICPN"):
        repo.stage_revision([changes[0], changes[0]], actor="owner")
    with patch("catalog.qualification.programming_qualification.get_default_programming_qualification_registry",
               side_effect=AssertionError("static exact registry used by Publisher")):
        stage = repo.stage_revision(changes, actor="owner")
        assert repo.read_active().revision_sha256 == before
        published = repo.publish_staged(stage, actor="owner")
    assert published != before
    after = repo.read_active()
    assert Counter(q["catalog_level"] for q in after.qualifications.values()) == {
        0: 204, 1: manifest_count() - 204 - 2154 - 77, 2: 2154, 3: 77,
    }
    assert len(after.qualifications) == manifest_count()
    assert {key: (after.catalog.resolve(*key), q) for key, q in after.qualifications.items()
            if q["catalog_level"] == 3} == old_l3
    assert all(after.qualifications[("stmicroelectronics", name.casefold())]["catalog_level"] == 2
               for name in excluded)
    assert len({key for key in after.qualifications}) == manifest_count()
    for name in exacts:
        evidence = after.qualifications[("stmicroelectronics", name.casefold())]["publication_evidence"]
        assert evidence["reviewed_evidence_id"] and "source_path" not in evidence
        assert evidence["official_exact_source"]["evidence_id"]
    _observe_product(repo, tmp_path, monkeypatch)
    status, body = selector.search_response("q=STM32F103C4T6A&levels=2,3")
    assert status == 200 and body["results"][0]["catalog_level"] == 2
    repo.rollback(before, actor="owner")
    assert repo.read_active().revision_sha256 == before
    repo.rollback(published, actor="owner")
    assert repo.read_active().revision_sha256 == published


def test_locked_source_admits_new_profile_without_python_exact_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second source-locked Profile uses the same Publisher with no ID dispatch."""
    from catalog.qualification.openocd_software_qualification import _git_blob_sha1
    from plasma_web.runtime_evidence_root import default_runtime_evidence_root

    source_root = default_runtime_evidence_root()
    fixture_root = tmp_path / "authority"
    source_qual = json.loads((source_root / "release/openocd-qualification/"
        "openocd-0.12.0-stm32f103-low-density-12-v1.json").read_text())
    source_app = json.loads((source_root / source_qual["applicability"]["path"]).read_text())
    source_profile = json.loads((source_root / source_qual["programming_profile"]["path"]).read_text())
    record = get_default_device_catalog().resolve("STMicroelectronics", "STM32F103C4T6A")
    assert record is not None
    new_profile_id = "independent-locked-profile-v1"
    registry = get_default_programming_qualification_registry()
    repo = CatalogEngineeringRepository(tmp_path / "new-profile.sqlite3")
    repo.import_verified_manifest(default_catalog_manifest_path(), qualification_registry=registry)
    before = repo.read_active()
    assert all((q.get("programming") or {}).get("programming_profile_id") != new_profile_id
               for q in before.qualifications.values())

    def write_source(relative: str, content: bytes) -> None:
        target = fixture_root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)

    app = json.loads(json.dumps(source_app))
    app["records"] = [row for row in app["records"] if row["icpn"] == record.identifier]
    app["records"][0]["programming_profile_id"] = new_profile_id
    app_path = "release/openocd-qualification/independent-profile-app-v1.json"
    app_bytes = json.dumps(app, sort_keys=True).encode()
    write_source(app_path, app_bytes)
    profile = json.loads(json.dumps(source_profile))
    profile["profile_id"] = new_profile_id
    profile_path = "data/ic-support/profiles/programming/independent-locked-profile-v1.json"
    profile_bytes = json.dumps(profile, sort_keys=True).encode()
    write_source(profile_path, profile_bytes)
    qualification = json.loads(json.dumps(source_qual))
    qualification["qualification_id"] = "independent-locked-profile-qualification-v1"
    qualification["applicability"] = {"path": app_path, "git_blob_sha1": _git_blob_sha1(app_bytes)}
    qualification["programming_profile"] = {"path": profile_path,
        "git_blob_sha1": _git_blob_sha1(profile_bytes), "profile_id": new_profile_id}
    qualification["manufacturer_programming_group"]["manufacturer_evidence"][
        "programming_profile_id"] = new_profile_id
    qualification["records"] = [row for row in qualification["records"]
        if row["icpn"] == record.identifier]
    qualification["records"][0]["programming_profile_id"] = new_profile_id
    qualification_bytes = json.dumps(qualification, sort_keys=True).encode()
    write_source("release/openocd-qualification/independent-profile-qualification-v1.json",
                 qualification_bytes)
    for relative in (qualification["source_lock"]["path"],
                     app["production_catalog"]["path"],
                     app["records"][0]["geometry_profile_path"]):
        write_source(relative, (source_root / relative).read_bytes())

    candidate = json.loads(json.dumps(registry.describe(record.vendor, record.identifier)))
    candidate["programming"]["programming_profile_id"] = new_profile_id
    packet_path = tmp_path / "independent-profile-reviewed.json"
    _reviewed_l2_packet(record, candidate, packet_path)
    packet = json.loads(packet_path.read_text())
    monkeypatch.setattr("plasma_web.runtime_evidence_root.default_runtime_evidence_root",
                        lambda: fixture_root)
    identity_lock = app["production_catalog"]
    identity_id = repo.acquire_exact_evidence(record, kind="locked_production_identity",
        source_revision=identity_lock["git_blob_sha1"])
    packet["official_exact_source"] = {"kind": "locked_production_identity",
        "path": identity_lock["path"], "git_blob_sha1": identity_lock["git_blob_sha1"],
        "exact_icpn": record.identifier, "evidence_id": identity_id}
    exact = app["records"][0]
    group = qualification["manufacturer_programming_group"]
    packet["applicability"] = {"base_device": record.base_device,
        "density_class": group["density_class"],
        "provider_source_lock_id": qualification["provider_source_lock_id"],
        "programming_group_id": group["group_id"],
        "qualification_sha256": hashlib.sha256(qualification_bytes).hexdigest(),
        "profile_git_blob_sha1": _git_blob_sha1(profile_bytes),
        "geometry_git_blob_sha1": exact["geometry_git_blob_sha1"],
        "exact_applicability_git_blob_sha1": _git_blob_sha1(app_bytes)}
    packet["fact_references"] = {"identity": f"{identity_lock['path']}#{record.identifier}",
        "route": f"{_current_source_lock_id()}#{record.target_config}",
        "geometry": f"{exact['geometry_profile_path']}#{exact['geometry_git_blob_sha1']}",
        "operations": f"{qualification['qualification_id']}#{group['group_id']}"}
    packet_path.write_text(json.dumps(packet))
    candidate["publication_evidence"]["source_sha256"] = hashlib.sha256(
        packet_path.read_bytes()).hexdigest()
    # A self-consistent reviewed packet cannot introduce an unqualified release.
    forged = json.loads(json.dumps(qualification))
    forged["provider"]["source_commit"] = "0" * 40
    forged_bytes = json.dumps(forged, sort_keys=True).encode()
    authority_path = fixture_root / "release/openocd-qualification/independent-profile-qualification-v1.json"
    authority_path.write_bytes(forged_bytes)
    packet["applicability"]["qualification_sha256"] = hashlib.sha256(forged_bytes).hexdigest()
    packet_path.write_text(json.dumps(packet))
    candidate["publication_evidence"]["source_sha256"] = hashlib.sha256(packet_path.read_bytes()).hexdigest()
    with pytest.raises(DeviceCatalogIntegrityError, match="Provider release is not qualified"):
        repo.stage_revision([{"record": asdict(record), "qualification": candidate}], actor="owner")
    authority_path.write_bytes(qualification_bytes)
    packet["applicability"]["qualification_sha256"] = hashlib.sha256(qualification_bytes).hexdigest()
    packet_path.write_text(json.dumps(packet))
    candidate["publication_evidence"]["source_sha256"] = hashlib.sha256(packet_path.read_bytes()).hexdigest()
    with patch("catalog.qualification.programming_qualification.get_default_programming_qualification_registry",
               side_effect=AssertionError("static Exact registry used by Publisher")):
        stage = repo.stage_revision([{"record": asdict(record), "qualification": candidate}],
                                    actor="owner")
        revision = repo.publish_staged(stage, actor="owner")
    assert revision != before.revision_sha256
    published = repo.read_active().qualifications[(record.vendor.casefold(), record.identifier.casefold())]
    assert published["programming"]["programming_profile_id"] == new_profile_id
    assert published["execution_authorized"] is False


def test_v2_schema_upgrade_keeps_revisions_and_audit(tmp_path: Path) -> None:
    repo = CatalogEngineeringRepository(tmp_path / "upgrade.sqlite3")
    revision = repo.import_verified_manifest(default_catalog_manifest_path())
    with sqlite3.connect(repo.path) as conn:
        conn.execute("DROP TABLE catalog_evidence")
        conn.execute("PRAGMA user_version=2")
        conn.execute("INSERT INTO catalog_audit_events(action,actor,detail) VALUES ('IMPORT','owner','v2')")
    assert repo.read_active().revision_sha256 == revision
    repo._store_evidence("test authority", "test source", "v1", b"persistent bytes")
    with sqlite3.connect(repo.path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
        assert conn.execute("SELECT revision_sha256 FROM active_catalog_revision").fetchone()[0] == revision
        assert conn.execute("SELECT detail FROM catalog_audit_events").fetchone()[0] == "v2"


def test_official_exact_source_requires_manufacturer_https_and_bounded_redirect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "https://www.st.com/en/microcontrollers-microprocessors/stm32f103t8.html"
    class Response:
        def __init__(self, final_url: str):
            self.final_url = final_url
        def __enter__(self):
            return self
        def __exit__(self, *_):
            return None
        def geturl(self):
            return self.final_url
        def read(self, limit: int):
            assert limit <= 5_000_001
            return b"<html>STM32F103T8U6</html>"
    monkeypatch.setattr(engineering_repository_module, "urlopen",
                        lambda request, timeout: Response(request.full_url))
    assert CatalogEngineeringRepository._fetch_official_exact_source(url) == b"<html>STM32F103T8U6</html>"
    with pytest.raises(DeviceCatalogIntegrityError, match="outside admitted manufacturer scope"):
        CatalogEngineeringRepository._fetch_official_exact_source(
            "https://example.test/en/microcontrollers-microprocessors/stm32f103t8.html")
    monkeypatch.setattr(engineering_repository_module, "urlopen",
                        lambda request, timeout: Response("https://example.test/forged.html"))
    with pytest.raises(DeviceCatalogIntegrityError, match="redirected outside manufacturer scope"):
        CatalogEngineeringRepository._fetch_official_exact_source(url)


def test_rejected_publication_keeps_active_and_local_namespace_isolated(publisher_fixture, tmp_path: Path) -> None:
    repo, initial, record, l1, supported = publisher_fixture
    duplicate = [{"record": asdict(record), "qualification": l1}] * 2
    with pytest.raises(DeviceCatalogIntegrityError, match="duplicate"):
        repo.stage_revision(duplicate, actor="owner")
    stage = repo.stage_revision([{"record": asdict(record), "qualification": l1}], actor="owner")
    with pytest.raises(DeviceCatalogIntegrityError, match="actor mismatch"):
        repo.publish_staged(stage, actor="other")
    assert repo.read_active().revision_sha256 == initial
    existing = next(row for row in repo.read_active().catalog.records if row.identifier == "STM32F103C8T6")
    downgrade = {**supported, "catalog_level": 1, "catalog_level_state": "PROGRAMMING_CANDIDATE",
                 "state": "CANDIDATE", "job_selectable": False, "provider": None, "programming": None,
                 "ppu_ready": False, "socket_ready": False, "verified_configurations": [],
                 "route_evidence": existing.source_reference}
    degrade_stage = repo.stage_revision([{"record": asdict(existing), "qualification": downgrade}], actor="owner")
    with pytest.raises(DeviceCatalogIntegrityError, match="L3 revision"):
        repo.publish_staged(degrade_stage, actor="owner")
    assert repo.read_active().revision_sha256 == initial
    profile = {"profile_id": "local-v1", "official": False, "execution_authorized": False,
               "catalog_level": 1}
    repo.put_local_profile("controller-a", record.vendor, record.identifier, profile, actor="owner")
    assert repo.get_local_profile("controller-a", record.vendor, record.identifier) == profile
    assert repo.get_local_profile("controller-b", record.vendor, record.identifier) is None
    with pytest.raises(DeviceCatalogIntegrityError, match="official L2"):
        repo.put_local_profile("controller-a", record.vendor, record.identifier,
                               {**profile, "catalog_level": 2}, actor="owner")
    with pytest.raises(DeviceCatalogIntegrityError, match="official L2"):
        repo.put_local_profile("controller-a", record.vendor, record.identifier,
                               {**profile, "job_selectable": True}, actor="owner")
    with pytest.raises(DeviceCatalogIntegrityError, match="official L2"):
        repo.put_local_profile("controller-a", record.vendor, record.identifier,
                               {**profile, "state": "SUPPORTED"}, actor="owner")
    assert repo.read_active().revision_sha256 == initial


def test_readers_observe_complete_revision_during_publish(publisher_fixture, tmp_path: Path) -> None:
    repo, initial, record, l1, _ = publisher_fixture
    stage = repo.stage_revision([{"record": asdict(record), "qualification": l1}], actor="owner")
    observed: list[tuple[str, int]] = []
    failures: list[Exception] = []
    def reader() -> None:
        try:
            for _ in range(25):
                snapshot = repo.read_active()
                observed.append((snapshot.revision_sha256, snapshot.size))
        except Exception as exc:
            failures.append(exc)
    threads = [threading.Thread(target=reader) for _ in range(3)]
    for thread in threads:
        thread.start()
    published = repo.publish_staged(stage, actor="owner")
    for thread in threads:
        thread.join()
    assert not failures
    assert set(observed) <= {(initial, repo.read_active().size - 1), (published, repo.read_active().size)}


def test_customer_and_official_same_exact_icpn_coexist_across_publish_rollback(
    publisher_fixture, initial_product_artifact, tmp_path: Path, monkeypatch,
) -> None:
    """Official and LOCAL are independent namespaces, not identity conflicts."""
    repo, _, future_official_record, l1, _ = publisher_fixture
    product, initial = _controller(initial_product_artifact, tmp_path, monkeypatch)
    entries = [
        {"record": {"vendor": "LocalVendor", "identifier": "CUSTOM-A"},
         "profile": {"profile_id": "customer-profile-a", "operations": ["program"]}},
        {"record": {"vendor": "LocalVendor", "identifier": "CUSTOM-B"},
         "profile": {"profile_id": "customer-profile-b", "operations": ["erase", "verify"]}},
    ]
    product.save_local_records(entries, actor="customer")
    before = product.local_records()
    assert len(before) == 2
    assert all(row["origin"] == "LOCAL" and row["verification"] == "UNVERIFIED" for row in before)
    # Re-installing the same Official artifact keeps customer records.
    assert _install(repo, product, tmp_path) == initial
    assert product.local_records() == before

    change = [{"record": asdict(future_official_record), "qualification": l1}]
    # Create the LOCAL identity after validation/staging to also prove that
    # an Official release can proceed if customers create matching ICPNs later.
    assert repo.validate_changes(change)[0]["status"] == "ADDED"
    stage = repo.stage_revision(change, actor="publisher")
    local_same_key = {
        "record": {"vendor": future_official_record.vendor,
                   "identifier": future_official_record.identifier},
        "profile": {"profile_id": "customer-custom-profile", "operations": ["program"]},
    }
    local_save = product.save_local_records([local_same_key], actor="customer")
    assert local_save[0]["revision"] == 1
    preserved = product.local_records()
    repo.publish_staged(stage, actor="publisher")
    published = _install(repo, product, tmp_path)
    assert published != initial
    assert product.local_records() == preserved
    assert CatalogSqliteShadowRepository(product.path).local_records() == preserved

    same_key = future_official_record.identifier
    status, payload = selector.search_response(f"q={same_key}")
    assert status == 200, payload
    official = next(row for row in payload["results"] if row["icpn"] == same_key)
    customer = next(row for row in payload["local_results"] if row["record"]["identifier"] == same_key)
    assert official["catalog_level"] == 1
    assert official["job_selectable"] is False
    assert customer["origin"] == "LOCAL"
    assert customer["verification"] == "UNVERIFIED"
    assert customer["profile"]["profile_id"] == "customer-custom-profile"
    assert all(row["origin"] == "LOCAL" for row in preserved)

    # Repeat LOCAL save on an already-Official identity: both must remain intact.
    assert product.save_local_records([local_same_key], actor="customer")[0]["change"] == "UNCHANGED"
    assert product.read_active().revision_sha256 == published
    assert product.local_records() == preserved

    product.rollback(initial, actor="publisher")
    assert product.local_records() == preserved
    assert product.read_active().revision_sha256 == initial
    # Re-installing a previously published Official snapshot must still be legal.
    second = _install(repo, product, tmp_path)
    assert second == published
    assert product.local_records() == preserved
    assert selector.search_response(f"q={same_key}")[0] == 200


def test_customer_profile_links_to_existing_official_ic_without_identity_or_qualification_change(
    initial_product_artifact, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    product, initial = _controller(initial_product_artifact, tmp_path, monkeypatch)
    official = product.read_active().catalog.resolve("STMicroelectronics", "STM32F103C8T6")
    assert official is not None
    customer = {
        "record": {"vendor": official.vendor, "identifier": official.identifier,
                   "family": "Customer F1", "package": "LQFP48", "flash_size": "64 KiB"},
        "profile": {"profile_id": "customer-f1-profile", "provider_id": "customer-vendor",
                    "operations": ["erase", "program"], "source_evidence": ["customer-provenance-1"]},
    }
    product.save_local_records([customer], actor="owner")
    original = product.local_records()[0]
    before = product.read_active()
    assert product.linked_customer_profiles() == []
    with pytest.raises(DeviceCatalogIntegrityError, match="same-IC confirmation"):
        product.link_local_to_official(
            official.vendor, official.identifier, expected_local_revision=1,
            confirmed_same_ic=False, actor="owner",
        )
    with pytest.raises(DeviceCatalogIntegrityError, match="revision changed"):
        product.link_local_to_official(
            official.vendor, official.identifier, expected_local_revision=2,
            confirmed_same_ic=True, actor="owner",
        )
    assert product.local_records() == [original]

    linked = product.link_local_to_official(
        official.vendor, official.identifier, expected_local_revision=1,
        confirmed_same_ic=True, actor="owner",
    )
    assert linked == {
        "manufacturer": official.vendor, "exact_icpn": official.identifier,
        "ic_origin": "OFFICIAL", "profile_origin": "CUSTOMER",
        "link_status": "ACTIVE", "local_revision": 1, "profile_id": "customer-f1-profile",
    }
    assert product.local_records() == []
    with pytest.raises(DeviceCatalogIntegrityError, match="already linked to Official IC"):
        product.save_local_records([customer], actor="owner")
    retained = CatalogSqliteShadowRepository(product.path).linked_customer_profiles()[0]
    assert retained["record"] == original["record"]
    assert retained["profile"] == original["profile"]
    assert retained["revision"] == original["revision"]
    assert retained["ic_origin"] == "OFFICIAL"
    assert retained["profile_origin"] == "CUSTOMER"
    assert retained["verification"] == "UNVERIFIED"
    assert retained["official_link"]["official_revision_at_link"] == initial
    assert product.read_active().revision_sha256 == before.revision_sha256
    assert product.read_active().qualifications == before.qualifications
    assert [e["action"] for e in product.history()["audit"]].count("LOCAL_LINK_OFFICIAL") == 1
    with pytest.raises(DeviceCatalogIntegrityError, match="not found"):
        product.link_local_to_official(
            official.vendor, official.identifier, expected_local_revision=1,
            confirmed_same_ic=True, actor="owner",
        )
    status, response = selector.search_response("q=STM32F103C8T6&limit=1")
    assert status == 200
    result = response["results"][0]
    assert result["ic_origin"] == "OFFICIAL"
    assert result["linked_customer_profile"] == {
        "origin": "CUSTOMER", "profile_id": "customer-f1-profile",
        "local_revision": 1, "verification": "UNVERIFIED",
    }
    assert result["programming_qualification"] == before.qualifications[
        (official.vendor.casefold(), official.identifier.casefold())
    ]
    assert result["job_selectable"] is before.qualifications[
        (official.vendor.casefold(), official.identifier.casefold())
    ]["job_selectable"]


def test_link_does_not_allow_nonofficial_ic_and_survives_official_rollback(
    publisher_fixture, initial_product_artifact, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _, future, l1, _ = publisher_fixture
    product, initial = _controller(initial_product_artifact, tmp_path, monkeypatch)
    customer = {
        "record": {"vendor": future.vendor, "identifier": future.identifier,
                   "family": "Customer exact F1", "package": "LQFP48", "flash_size": "64 KiB"},
        "profile": {"profile_id": "customer-custom-f1", "operations": ["program"]},
    }
    product.save_local_records([customer], actor="owner")
    with pytest.raises(DeviceCatalogIntegrityError, match="must be published"):
        product.link_local_to_official(
            future.vendor, future.identifier, expected_local_revision=1,
            confirmed_same_ic=True, actor="owner",
        )
    assert product.local_records()[0]["profile"]["profile_id"] == "customer-custom-f1"

    changes = [{"record": asdict(future), "qualification": l1}]
    repo.publish_staged(repo.stage_revision(changes, actor="publisher"), actor="publisher")
    published = _install(repo, product, tmp_path)
    assert product.read_active().revision_sha256 == published
    product.link_local_to_official(
        future.vendor, future.identifier, expected_local_revision=1,
        confirmed_same_ic=True, actor="owner",
    )
    assert product.linked_customer_profiles()[0]["link_status"] == "ACTIVE"
    product.rollback(initial, actor="publisher")
    preserved = product.linked_customer_profiles()[0]
    assert preserved["link_status"] == "PENDING_OFFICIAL"
    assert preserved["ic_origin"] == "CUSTOMER"
    assert preserved["profile"]["profile_id"] == "customer-custom-f1"
    assert product.local_records() == []
    pending_status, pending = selector.search_response("q=STM32F103C8T6-TEST-EXACT")
    assert pending_status == 200
    assert any(item["record"]["identifier"] == future.identifier for item in pending["local_results"])
    assert not any(item["identifier"] == future.identifier for item in pending["results"])
    revived = _install(repo, product, tmp_path)
    assert revived == published
    assert product.linked_customer_profiles()[0]["link_status"] == "ACTIVE"
    assert product.linked_customer_profiles()[0]["profile"] == preserved["profile"]


def test_management_local_batch_atomic_preview_and_selector_refresh(publisher_fixture, initial_product_artifact, tmp_path: Path, monkeypatch) -> None:
    repo, engineering_initial, official_record, l1, _ = publisher_fixture
    product, initial = _controller(initial_product_artifact, tmp_path, monkeypatch)
    entry = {"record": {"vendor": "LocalVendor", "identifier": "LOCAL123", "family": "Demo", "package": "QFN", "flash_size": "64 KB"},
             "profile": {"profile_id": "custom-v1", "operations": ["erase", "program"]}}
    assert product.save_local_records([entry], actor="test", dry_run=True)[0]["change"] == "ADDED"
    assert product.local_records() == []
    saved = product.save_local_records([entry], actor="test")
    assert saved[0]["revision"] == 1
    assert product.save_local_records([entry], actor="test")[0]["change"] == "UNCHANGED"
    assert product.local_records()[0]["revision"] == 1
    assert CatalogSqliteShadowRepository(product.path).local_records()[0]["profile"]["profile_id"] == "custom-v1"
    response = selector.search_response("q=LOCAL123")[1]
    assert response["local_results"][0]["verification"] == "UNVERIFIED"
    assert response["results"] == []
    changed = json.loads(json.dumps(entry)); changed["profile"]["profile_id"] = "custom-v2"
    product.save_local_records([changed], actor="test")
    assert product.local_records()[0]["revision"] == 2
    forged = json.loads(json.dumps(entry)); forged["record"]["identifier"] = "FORGED1"; forged["profile"]["catalog_level"] = 2
    with pytest.raises(DeviceCatalogIntegrityError):
        product.save_local_records([entry, forged], actor="test")
    assert len(product.local_records()) == 1
    official = json.loads(json.dumps(entry)); official["record"].update(vendor="STMicroelectronics", identifier="STM32F103C8T6")
    coexistence = product.save_local_records([official], actor="test", dry_run=True)
    assert coexistence[0]["change"] == "ADDED"
    assert coexistence[0]["origin"] == "LOCAL"
    assert coexistence[0]["verification"] == "UNVERIFIED"
    assert len(product.local_records()) == 1
    assert product.read_active().revision_sha256 == initial
    official_changes = [{"record": asdict(official_record), "qualification": l1}]
    assert repo.validate_changes(official_changes)[0]["status"] == "ADDED"
    assert repo.read_active().revision_sha256 == engineering_initial
    repo.publish_staged(repo.stage_revision(official_changes, actor="test"), actor="test")
    published = _install(repo, product, tmp_path)
    assert published != initial
    assert product.local_records()[0]["revision"] == 2
    assert selector.search_response("q=STM32F103C8T6-TEST-EXACT")[1]["total_count"] == 1
    assert product.history()["active_revision"] == published
    assert any(change["status"] == "REMOVED" for change in product.diff_revision(initial))
    product.rollback(initial, actor="test")
    assert product.local_records()[0]["revision"] == 2
    product.delete_local_record("LocalVendor", "LOCAL123", actor="test")
    assert product.local_records() == []
    assert product.read_active().revision_sha256 == initial

@pytest.mark.parametrize("mutation", ["payload", "actor", "parent"])
def test_staged_approval_binding_rejects_substitution(publisher_fixture, tmp_path: Path, mutation: str) -> None:
    repo, initial, record, l1, _ = publisher_fixture
    changes = [{"record": asdict(record), "qualification": l1}]
    stage = repo.stage_revision(changes, actor="owner")
    assert repo.stage_revision(changes, actor="owner") == stage
    actor = "owner"
    expected = initial
    if mutation == "parent":
        other = replace(record, identifier=record.identifier + "-OTHER")
        other_stage = repo.stage_revision([{"record": asdict(other), "qualification": l1}], actor=actor)
        expected = repo.publish_staged(other_stage, actor=actor)
        with pytest.raises(DeviceCatalogIntegrityError, match="stale"):
            repo.publish_staged(stage, actor=actor)
    with sqlite3.connect(repo.path) as conn:
        if mutation == "payload":
            changes[0]["record"]["identifier"] += "-ALTERED"
            conn.execute("UPDATE catalog_staging SET changes_json=? WHERE stage_id=?", (json.dumps(changes), stage))
        elif mutation == "actor":
            actor = "different-owner"
            conn.execute("UPDATE catalog_staging SET actor=? WHERE stage_id=?", (actor, stage))
        else:
            conn.execute("UPDATE catalog_staging SET parent_revision=? WHERE stage_id=?", (expected, stage))
        count = conn.execute("SELECT count(*) FROM catalog_audit_events WHERE action='PUBLISH'").fetchone()[0]
    with pytest.raises(DeviceCatalogIntegrityError, match="approval fingerprint mismatch"):
        repo.publish_staged(stage, actor=actor)
    assert repo.read_active().revision_sha256 == expected
    with sqlite3.connect(repo.path) as conn:
        assert conn.execute("SELECT count(*) FROM catalog_audit_events WHERE action='PUBLISH'").fetchone()[0] == count


def test_stage_identity_is_bound_to_actor_and_parent(publisher_fixture, tmp_path: Path) -> None:
    repo, initial, record, l1, _ = publisher_fixture
    changes = [{"record": asdict(record), "qualification": l1}]
    owner_stage = repo.stage_revision(changes, actor="owner")
    other_stage = repo.stage_revision(changes, actor="other")
    assert owner_stage != other_stage
    published = repo.publish_staged(other_stage, actor="other")
    assert published != initial
    restaged = repo.stage_revision(changes, actor="owner")
    assert restaged != owner_stage
    with pytest.raises(DeviceCatalogIntegrityError, match="stale"):
        repo.publish_staged(owner_stage, actor="owner")
    assert repo.publish_staged(restaged, actor="owner") != published

def test_product_export_is_fresh_complete_and_revision_bound(tmp_path: Path, monkeypatch) -> None:
    from plasma_web.catalog_product_projection import project_product_qualification, project_product_record

    repo = CatalogEngineeringRepository(tmp_path / "engineering.sqlite3")
    registry = get_default_programming_qualification_registry()
    source_revision = repo.import_verified_manifest(default_catalog_manifest_path(), qualification_registry=registry)
    target = tmp_path / "product.sqlite3"
    with pytest.raises(DeviceCatalogIntegrityError, match="source revision mismatch"):
        repo.export_product_snapshot(target, expected_source_revision="0" * 64, actor="owner")
    assert not target.exists()
    revision = repo.export_product_snapshot(target, expected_source_revision=source_revision, actor="owner")
    assert repo.read_active().revision_sha256 == source_revision
    original = target.read_bytes()
    with pytest.raises(DeviceCatalogIntegrityError, match="already exists"):
        repo.export_product_snapshot(target, expected_source_revision=source_revision, actor="owner")
    assert target.read_bytes() == original
    with sqlite3.connect(target) as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert not tables.intersection({"catalog_evidence", "catalog_staging"})
        assert {"controller_overlays", "programming_profiles", "programming_profile_revisions"} <= tables
    artifact = CatalogEngineeringRepository(target)
    with pytest.raises(DeviceCatalogIntegrityError, match="expected revision mismatch"):
        artifact.read_product_snapshot(expected_revision="0" * 64)
    assert artifact.read_active().revision_sha256 == revision
    # Independently compare the live engineering display (what the Research
    # Publisher resolves from source evidence) with the real Product Selector
    # consumer of the exported artifact, not the projection against itself.
    source = repo.read_active()
    product_view = read_selector_view(str(target), True)
    from urllib.parse import urlencode
    def collect(path, view):
        with monkeypatch.context() as patcher:
            patcher.setenv(selector.SQLITE_SELECTOR_DB_ENV, str(path))
            patcher.setattr(selector, "read_selector_view", lambda _path, include_active_revision: view if include_active_revision else view[:3])
            items = {}
            for vendor in sorted({r.vendor for r in view[0].records}):
                offset = 0
                while True:
                    status, payload = selector.search_response(urlencode(
                        {"q": vendor, "limit": 100, "offset": offset}))
                    assert status == 200, payload
                    for item in payload["results"]:
                        key = (item["vendor"], item["icpn"])
                        items[key] = item
                    offset += 100
                    if offset >= payload["total_count"]:
                        break
            return items
    product_items = collect(target, product_view)
    source_items = {}
    for record in source.catalog.records:
        q = source.qualifications[(record.vendor.casefold(), record.identifier.casefold())]
        if q["catalog_level"] >= 1:
            source_items[(record.vendor, record.icpn or record.identifier)] = (
                q, engineering_display.prepare_product_display(record, q))
    assert source_items.keys() == product_items.keys()
    assert len(product_items) == sum(product_view[2][str(level)] for level in (1, 2, 3))
    def retained_fields(actual, expected):
        if isinstance(actual, dict):
            assert isinstance(expected, dict)
            for field, value in actual.items():
                if field in ("software_build_evidence", "qualified_hardware_operations"):
                    assert value == []
                elif field == "source" and value == {}:
                    continue
                else:
                    assert field in expected, field
                    retained_fields(value, expected[field])
        elif isinstance(actual, list):
            assert isinstance(expected, list) and len(actual) == len(expected)
            for left, right in zip(actual, expected):
                retained_fields(left, right)
        else:
            assert actual == expected
    for key, actual in product_items.items():
        source_q, display = source_items[key]
        assert actual["catalog"]["active_revision_sha256"] == revision
        q = dict(actual["programming_qualification"])
        q.pop("product_display")
        retained_fields(q, source_q)
        for field in ("manufacturer_device_basic_profile", "nxp_manufacturer_device_profile",
                      "microchip_ic_information", "backend_candidate", "backend_source_reference",
                      "backend_providers", "upstream_openocd_evidence", "selected_profile"):
            assert (actual[field] is None) == (display.get(field) is None), (key, field)
            retained_fields(actual[field], display.get(field))
    # Reject engineering import into a product DB before opening sources.
    with pytest.raises(DeviceCatalogIntegrityError, match="engineering Catalog operation"):
        artifact.import_verified_manifest(tmp_path / "missing-manifest.json")
    assert target.read_bytes() == original
    # The Product storage class has no engineering operation and never reads
    # an engineering (v1-v4) database.
    product_runtime = CatalogSqliteShadowRepository(repo.path)
    assert not hasattr(product_runtime, "import_verified_manifest")
    with pytest.raises(DeviceCatalogIntegrityError, match="clean replacement required"):
        product_runtime.read_active()
    seeded = CatalogSqliteShadowRepository(tmp_path / "first-install.sqlite3")
    with pytest.raises(DeviceCatalogIntegrityError, match="expected revision mismatch"):
        seeded.seed_product_snapshot(target, expected_revision="0" * 64, actor="owner")
    assert not seeded.path.exists()
    assert seeded.seed_product_snapshot(target, expected_revision=revision, actor="owner") == revision
    assert seeded.read_active().revision_sha256 == revision
    with pytest.raises(DeviceCatalogIntegrityError, match="target already exists"):
        seeded.seed_product_snapshot(target, expected_revision=revision, actor="owner")
    # An artifact read must not use the source registry, manifest or CAS.
    def unexpected(*args, **kwargs):
        raise AssertionError("engineering source accessed")
    monkeypatch.setattr("catalog.qualification.programming_qualification.get_default_programming_qualification_registry", unexpected)
    monkeypatch.setattr(DeviceCatalog, "from_manifest", unexpected)
    monkeypatch.setattr(CatalogEngineeringRepository, "_read_evidence", unexpected)
    snapshot = artifact.read_product_snapshot(expected_revision=revision)
    assert snapshot.catalog.records == tuple(project_product_record(r) for r in registry._catalog.records)
    assert len(snapshot.qualifications) == snapshot.size
    for record in snapshot.catalog.records:
        key = (record.vendor.casefold(), record.identifier.casefold())
        actual = dict(snapshot.qualifications[key])
        assert "product_display" in actual
        actual.pop("product_display")
        assert actual == project_product_qualification(
            record, registry.describe(record.vendor, record.identifier))
    monkeypatch.setenv(selector.SQLITE_SELECTOR_DB_ENV, str(target))
    for name in ("get_default_backend_candidate_registry", "default_pinned_upstream",
                 "get_default_openocd_provider_registry", "get_default_ic_support_resolver",
                 "get_default_manufacturer_device_basic_resolver", "get_default_nxp_manufacturer_device_evidence",
                 "_microchip_ic_information", "microchip_upstream_openocd_evidence"):
        monkeypatch.setattr(engineering_display, name, unexpected)
    for query in ("STM32F103C8T6", "STM32H5", "STM32C5", "MCX", "ATSAML", "PIC32MX"):
        status, payload = selector.search_response(f"q={query}&limit=3")
        assert status == 200, payload
        assert payload["results"]
        for item in payload["results"]:
            key = (item["vendor"].casefold(), item["identifier"].casefold())
            display = snapshot.qualifications[key]["product_display"]
            assert all(item[name] == value for name, value in display.items())
    from plasma_manager.programming_profiles import _default_electrical
    electrical = _default_electrical("STM32F103C8T6")
    assert electrical is not None
    assert electrical["icpn"] == "STM32F103C8T6"
    assert electrical["sha256"]
    with sqlite3.connect(target) as conn:
        conn.execute("UPDATE catalog_records SET qualification_json='{}' WHERE ordinal=0")
    with pytest.raises(DeviceCatalogIntegrityError, match="digest/row count mismatch"):
        artifact.read_product_snapshot(expected_revision=revision)


def test_product_export_rejects_noncanonical_unpublished_qualification(tmp_path: Path) -> None:
    registry = get_default_programming_qualification_registry()
    class Altered:
        _catalog = registry._catalog
        def describe(self, vendor, icpn):
            q = registry.describe(vendor, icpn)
            if icpn == "STM32F103C8T6":
                q["reviewed"] = False
            return q
    repo = CatalogEngineeringRepository(tmp_path / "untrusted.sqlite3")
    revision = repo.import_verified_manifest(default_catalog_manifest_path(), qualification_registry=Altered())
    target = tmp_path / "product.sqlite3"
    with pytest.raises(DeviceCatalogIntegrityError, match="unapproved engineering qualification drift"):
        repo.export_product_snapshot(target, expected_source_revision=revision, actor="owner")
    assert not target.exists()

def test_current_product_update_rollback_and_profile_recovery(publisher_fixture, tmp_path: Path, monkeypatch) -> None:
    engineering, initial, record, l1, _ = publisher_fixture
    product = CatalogEngineeringRepository(tmp_path / "product.sqlite3")
    old = engineering.export_product_snapshot(product.path, expected_source_revision=initial, actor="owner")
    stage = engineering.stage_revision([{"record": asdict(record), "qualification": l1}], actor="owner")
    published = engineering.publish_staged(stage, actor="owner")
    artifact = tmp_path / "update.sqlite3"
    new = engineering.export_product_snapshot(artifact, expected_source_revision=published, actor="owner")

    def unexpected(*args, **kwargs):
        raise AssertionError("engineering evidence accessed")

    monkeypatch.setattr(CatalogEngineeringRepository, "_verify_snapshot_evidence", unexpected)
    monkeypatch.setattr("catalog.qualification.programming_qualification.get_default_programming_qualification_registry", unexpected)
    profile = {"profile_id": "local-v1", "official": False, "execution_authorized": False, "catalog_level": 1}
    product.put_local_profile("controller-a", record.vendor, record.identifier, profile, actor="owner")
    payload = "{}"
    saved = product.create_programming_profile(exact_icpn=record.identifier, display_name="Customer",
                                               base_route_id="test", snapshot_json=payload,
                                               snapshot_sha256=hashlib.sha256(payload.encode()).hexdigest(), actor="owner")
    with pytest.raises(DeviceCatalogIntegrityError, match="stale product Catalog parent"):
        product.install_product_revision(artifact, expected_revision=new, expected_parent="0" * 64, actor="owner")
    with pytest.raises(DeviceCatalogIntegrityError, match="expected revision mismatch"):
        product.install_product_revision(artifact, expected_revision="0" * 64, expected_parent=old, actor="owner")
    assert product.read_active().revision_sha256 == old
    with pytest.raises(DeviceCatalogIntegrityError, match="engineering Catalog operation"):
        product.stage_revision([{"record": asdict(record), "qualification": l1}], actor="owner")
    assert product.install_product_revision(artifact, expected_revision=new, expected_parent=old, actor="owner") == new
    assert product.install_product_revision(artifact, expected_revision=new, expected_parent=old, actor="owner") == new
    assert product.read_active().catalog.resolve(record.vendor, record.identifier) is not None
    product.rollback(old, actor="owner")
    assert product.read_active().catalog.resolve(record.vendor, record.identifier) is None
    assert product.get_local_profile("controller-a", record.vendor, record.identifier) == profile
    assert product.programming_profile(saved["profile_id"]) == saved
    backup = tmp_path / "backup.sqlite3"
    trusted_backup_sha256 = product.backup_to(backup)
    assert trusted_backup_sha256 == hashlib.sha256(backup.read_bytes()).hexdigest()
    with pytest.raises(DeviceCatalogIntegrityError, match="current-format backup"):
        product.restore_from(engineering.path, actor="owner")
    assert product.read_active().revision_sha256 == old
    product.delete_programming_profile(saved["profile_id"], expected_revision=1, actor="owner")
    with pytest.raises(DeviceCatalogIntegrityError, match="trusted backup SHA-256 required"):
        product.restore_from(backup, actor="owner")
    with pytest.raises(DeviceCatalogIntegrityError, match="trusted backup SHA-256 mismatch"):
        product.restore_from(backup, actor="owner", expected_backup_sha256="0" * 64)
    # A structurally valid backup with modified local data is not trusted.
    modified = tmp_path / "modified.sqlite3"
    modified.write_bytes(backup.read_bytes())
    with sqlite3.connect(modified) as conn:
        conn.execute("UPDATE controller_overlays SET profile_json='{}'")
    with pytest.raises(DeviceCatalogIntegrityError, match="trusted backup SHA-256 mismatch"):
        product.restore_from(modified, actor="owner", expected_backup_sha256=trusted_backup_sha256)
    assert product.programming_profiles() == []
    assert product.read_active().revision_sha256 == old
    product.restore_from(backup, actor="owner", expected_backup_sha256=trusted_backup_sha256)
    assert product.programming_profile(saved["profile_id"]) == saved
    assert product.read_active().revision_sha256 == old
    assert len(product.history()["revisions"]) == 2
    with sqlite3.connect(product.path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 5
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name IN ('catalog_evidence','catalog_staging')").fetchall()

def test_data_only_display_retains_exact_manufacturer_baseline_without_route_escalation() -> None:
    # Exercise display preparation only: the synthetic changed qualification
    # below is not an approved promotion or publication.
    registry = get_default_programming_qualification_registry()
    record = registry._catalog.resolve("STMicroelectronics", "STM32F103C8T6")
    assert record is not None
    canonical = registry.describe(record.vendor, record.identifier)
    original = engineering_display.prepare_product_display(record, canonical)
    assert original["selected_profile"]["icpn"] == record.identifier
    published = replace(record, catalog_revision_sha256="1" * 64)
    q = dict(canonical, data_only_publication=True)
    assert engineering_display.prepare_product_display(
        published, q, canonical_record=record, canonical_qualification=canonical) == original
    changed = dict(q, catalog_level=2, ppu_ready=False, ppu_readiness_source=None)
    display = engineering_display.prepare_product_display(
        published, changed, canonical_record=record, canonical_qualification=canonical)
    for key in ("manufacturer_device_basic_profile", "nxp_manufacturer_device_profile", "selected_profile"):
        assert display[key] == original[key]
    assert display["backend_candidate"] is None
    assert display["backend_source_reference"] is None
    assert display["backend_providers"] == []
    assert display["upstream_openocd_evidence"] is None
    wrong = replace(published, package="WRONG_PACKAGE")
    assert engineering_display.prepare_product_display(
        wrong, q, canonical_record=record, canonical_qualification=canonical)["selected_profile"] is None


def test_stm32g0_308_isolated_sqlite_import_stage_publish_rollback(tmp_path: Path) -> None:
    """The official G0 delta is atomic and preserves prior L2/L3 in engineering SQLite."""
    from collections import Counter

    catalog = get_default_device_catalog()
    registry = get_default_programming_qualification_registry()
    packet = json.loads((Path(__file__).resolve().parents[2] /
        "release/openocd-qualification/plasma-openocd-5088-stm32g0-20261202-v1.json").read_text())
    promoted = {r["icpn"] for r in packet["records"]}
    blocked = {r["icpn"] for r in packet["blocked_candidates"]}

    class BeforeG0:
        _catalog = catalog

        def describe(self, vendor, icpn):
            q = registry.describe(vendor, icpn)
            if icpn not in promoted:
                return q
            q = json.loads(json.dumps(q))
            q.update(state="CANDIDATE", reviewed=False, catalog_level=1,
                     catalog_level_state="PROGRAMMING_CANDIDATE", job_selectable=False,
                     provider=None, programming=None, operations={})
            q.pop("qualification_gaps", None)
            return q

    repo = CatalogEngineeringRepository(tmp_path / "g0-qualification.sqlite3")
    initial = repo.import_verified_manifest(default_catalog_manifest_path(),
                                            qualification_registry=BeforeG0())
    before = repo.read_active()
    prior = {key: q for key, q in before.qualifications.items() if q["catalog_level"] >= 2}
    assert Counter(q["catalog_level"] for q in before.qualifications.values()) == {
        0: 204, 1: manifest_count() - 204 - (2154 - 308) - 77, 2: 2154 - 308, 3: 77}
    changes = []
    for icpn in sorted(promoted):
        record = catalog.resolve("STMicroelectronics", icpn)
        q = json.loads(json.dumps(registry.describe(record.vendor, record.identifier)))
        _reviewed_l2_packet(record, q, tmp_path / f"{icpn}.json")
        changes.append({"record": asdict(record), "qualification": q})
    assert len(repo.validate_changes(changes)) == 308
    bad = json.loads(json.dumps(changes[0]))
    bad["qualification"]["programming"]["flash_geometry"]["page_count"] += 1
    with pytest.raises(DeviceCatalogIntegrityError):
        repo.stage_revision([bad], actor="g0-test")
    stage = repo.stage_revision(changes, actor="g0-test")
    assert repo.read_active().revision_sha256 == initial
    published = repo.publish_staged(stage, actor="g0-test")
    assert published != initial
    after = repo.read_active()
    assert Counter(q["catalog_level"] for q in after.qualifications.values()) == {
        0: 204, 1: manifest_count() - 204 - 2154 - 77, 2: 2154, 3: 77}
    assert all(after.qualifications[key] == value for key, value in prior.items())
    assert all(after.qualifications[("stmicroelectronics", x.casefold())]["catalog_level"] == 1
               for x in blocked)
    repo.rollback(initial, actor="g0-test")
    assert repo.read_active().revision_sha256 == initial


def test_stm32f4_387_isolated_sqlite_import_stage_publish_rollback(tmp_path: Path) -> None:
    """Four reviewed F4 batches publish atomically while prior L2/L3 survives."""
    from collections import Counter

    catalog = get_default_device_catalog()
    registry = get_default_programming_qualification_registry()
    packet = json.loads((Path(__file__).resolve().parents[2] /
        "release/openocd-qualification/plasma-openocd-5088-stm32f4-20261202-v1.json").read_text())
    promoted = {r["icpn"] for r in packet["records"]}
    assert len(promoted) == 387

    class BeforeF4:
        _catalog = catalog

        def describe(self, vendor, icpn):
            q = registry.describe(vendor, icpn)
            if icpn not in promoted:
                return q
            q = json.loads(json.dumps(q))
            q.update(state="CANDIDATE", reviewed=False, catalog_level=1,
                     catalog_level_state="PROGRAMMING_CANDIDATE", job_selectable=False,
                     provider=None, programming=None, operations={})
            q.pop("qualification_gaps", None)
            return q

    repo = CatalogEngineeringRepository(tmp_path / "f4-qualification.sqlite3")
    initial = repo.import_verified_manifest(default_catalog_manifest_path(),
                                            qualification_registry=BeforeF4())
    before = repo.read_active()
    prior = {key: q for key, q in before.qualifications.items() if q["catalog_level"] >= 2}
    assert Counter(q["catalog_level"] for q in before.qualifications.values()) == {
        0: 204, 1: manifest_count() - 204 - (2154 - 387) - 77, 2: 2154 - 387, 3: 77}
    changes = []
    for icpn in sorted(promoted):
        record = catalog.resolve("STMicroelectronics", icpn)
        q = json.loads(json.dumps(registry.describe(record.vendor, record.identifier)))
        _reviewed_l2_packet(record, q, tmp_path / f"{icpn}.json")
        changes.append({"record": asdict(record), "qualification": q})
    assert len(repo.validate_changes(changes)) == 387
    for mutation in (lambda g: g["variants"][0]["sectors"][1].update(address="0x08000001"),
                     lambda g: g["variants"][0]["sectors"][0].update(size_bytes=1)):
        bad = json.loads(json.dumps(changes[0]))
        mutation(bad["qualification"]["programming"]["flash_geometry"])
        with pytest.raises(DeviceCatalogIntegrityError):
            repo.stage_revision([bad], actor="f4-test")
    stage = repo.stage_revision(changes, actor="f4-test")
    assert repo.read_active().revision_sha256 == initial
    published = repo.publish_staged(stage, actor="f4-test")
    assert published != initial
    after = repo.read_active()
    assert Counter(q["catalog_level"] for q in after.qualifications.values()) == {
        0: 204, 1: manifest_count() - 204 - 2154 - 77, 2: 2154, 3: 77}
    assert all(after.qualifications[key] == value for key, value in prior.items())
    repo.rollback(initial, actor="f4-test")
    assert repo.read_active().revision_sha256 == initial


def test_stm32f2_105_isolated_sqlite_import_stage_publish_rollback(tmp_path: Path) -> None:
    """Reviewed F2 exact candidates publish atomically while prior L2/L3 survives."""
    from collections import Counter

    catalog = get_default_device_catalog()
    registry = get_default_programming_qualification_registry()
    packet = json.loads((Path(__file__).resolve().parents[2] /
        "release/openocd-qualification/plasma-openocd-5088-stm32f2-20261203-v1.json").read_text())
    promoted = {r["icpn"] for r in packet["records"]}
    assert len(promoted) == 105

    class BeforeF2:
        _catalog = catalog

        def describe(self, vendor, icpn):
            q = registry.describe(vendor, icpn)
            if icpn not in promoted:
                return q
            q = json.loads(json.dumps(q))
            q.update(state="CANDIDATE", reviewed=False, catalog_level=1,
                     catalog_level_state="PROGRAMMING_CANDIDATE", job_selectable=False,
                     provider=None, programming=None, operations={})
            q.pop("qualification_gaps", None)
            return q

    repo = CatalogEngineeringRepository(tmp_path / "f2-qualification.sqlite3")
    initial = repo.import_verified_manifest(default_catalog_manifest_path(),
                                            qualification_registry=BeforeF2())
    before = repo.read_active()
    prior = {key: q for key, q in before.qualifications.items() if q["catalog_level"] >= 2}
    assert Counter(q["catalog_level"] for q in before.qualifications.values()) == {
        0: 204, 1: manifest_count() - 204 - (2154 - 105) - 77, 2: 2154 - 105, 3: 77}
    changes = []
    for icpn in sorted(promoted):
        record = catalog.resolve("STMicroelectronics", icpn)
        q = json.loads(json.dumps(registry.describe(record.vendor, record.identifier)))
        _reviewed_l2_packet(record, q, tmp_path / f"{icpn}.json")
        changes.append({"record": asdict(record), "qualification": q})
    assert len(repo.validate_changes(changes)) == 105
    for mutation in (lambda g: g["variants"][0]["sectors"][1].update(address="0x08000001"),
                     lambda g: g["variants"][0]["sectors"][0].update(size_bytes=1)):
        bad = json.loads(json.dumps(changes[0]))
        mutation(bad["qualification"]["programming"]["flash_geometry"])
        with pytest.raises(DeviceCatalogIntegrityError):
            repo.stage_revision([bad], actor="f2-test")
    stage = repo.stage_revision(changes, actor="f2-test")
    assert repo.read_active().revision_sha256 == initial
    published = repo.publish_staged(stage, actor="f2-test")
    assert published != initial
    after = repo.read_active()
    assert Counter(q["catalog_level"] for q in after.qualifications.values()) == {
        0: 204, 1: manifest_count() - 204 - 2154 - 77, 2: 2154, 3: 77}
    assert all(after.qualifications[key] == value for key, value in prior.items())
    repo.rollback(initial, actor="f2-test")
    assert repo.read_active().revision_sha256 == initial


def test_catalog_fingerprint_streaming_preserves_canonical_digest():
    from plasma_web.catalog_sqlite_repository import _digest
    for metadata, rows in [({}, []), ({"vendor": "測試", "count": 2},
                            [("st", "abc", '{"x":"\\n"}', None),
                             ("nxp", "xyz", '{"x":"µ"}', "{}")])]:
        assert CatalogEngineeringRepository._fingerprint(metadata, rows) == _digest({"metadata": metadata, "rows": rows})
