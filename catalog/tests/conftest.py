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


# CTD-01: explicit reviewed responsibilities, not a filename-based skip rule.
# A mixed contract belongs to all relevant roles. Unreviewed nodes are shared
# and may not be excluded by responsibility. Collection never implies reuse.
CTD_ROLES = ("research", "qualification", "transaction", "product")
SQLITE_RESPONSIBILITIES = {
    "test_real_production_manifest_full_records_metadata_and_search_parity": ("transaction", "product"),
    "test_shadow_captures_unmodified_l0_to_l3_projections_and_never_execution": ("qualification", "transaction"),
    "test_shadow_rejects_different_qualification_catalog": ("qualification", "transaction"),
    "test_shadow_duplicate_identity_aborts_without_changing_active_revision": ("transaction",),
    "test_shadow_rejects_mutated_sqlite_rows_or_missing_db": ("transaction", "product"),
    "test_incompatible_schema_fails_closed": ("transaction", "product"),
    "test_publisher_baseline_clones_are_independent": ("transaction",),
    "test_data_only_publish_l1_search_rollback_and_audit": ("qualification", "transaction", "product"),
    "test_l1_to_l2_requires_evidence_and_known_provider_profile": ("qualification", "transaction"),
    "test_l1_to_l2_uses_existing_exact_provider_applicability": ("qualification", "transaction"),
    "test_rollback_rejects_cross_revision_l3_loss_without_audit": ("qualification", "transaction"),
    "test_historical_ufqfpn36_route_rejects_corrected_vfqfpn36_identity": ("qualification", "transaction"),
    "test_xl_exact_twenty_isolated_publish_and_rollback": ("qualification", "transaction"),
    "test_low_density_twelve_publish_from_l1_without_active_profile": ("qualification", "transaction"),
    "test_locked_source_admits_new_profile_without_python_exact_registry": ("qualification", "transaction"),
    "test_v2_schema_upgrade_keeps_revisions_and_audit": ("transaction",),
    "test_official_exact_source_requires_manufacturer_https_and_bounded_redirect": ("research", "transaction"),
    "test_rejected_publication_keeps_active_and_local_namespace_isolated": ("transaction",),
    "test_readers_observe_complete_revision_during_publish": ("transaction",),
    "test_customer_and_official_same_exact_icpn_coexist_across_publish_rollback": ("transaction", "product"),
    "test_customer_profile_links_to_existing_official_ic_without_identity_or_qualification_change": ("transaction", "product"),
    "test_link_does_not_allow_nonofficial_ic_and_survives_official_rollback": ("transaction", "product"),
    "test_management_local_batch_atomic_preview_and_selector_refresh": ("transaction", "product"),
    "test_staged_approval_binding_rejects_substitution": ("transaction",),
    "test_stage_identity_is_bound_to_actor_and_parent": ("transaction",),
    "test_product_export_is_fresh_complete_and_revision_bound": ("transaction", "product"),
    "test_product_export_rejects_noncanonical_unpublished_qualification": ("qualification", "transaction"),
    "test_current_product_update_rollback_and_profile_recovery": ("transaction", "product"),
    "test_data_only_display_retains_exact_manufacturer_baseline_without_route_escalation": ("qualification", "product"),
    "test_current_l2_batch_transaction_contract": ("qualification", "transaction"),
    "test_current_stm32_held_qualification_is_not_promoted": ("qualification",),
    "test_catalog_fingerprint_streaming_preserves_canonical_digest": ("transaction",),
}


def catalog_test_responsibilities(path, name):
    if path == "catalog/tests/test_catalog_sqlite_repository.py":
        return SQLITE_RESPONSIBILITIES.get(name, CTD_ROLES)
    # Other modules stay conservative until their actual dependencies have
    # been reviewed. Do not infer responsibility from manufacturer names.
    return CTD_ROLES


def pytest_configure(config):
    for role in CTD_ROLES:
        config.addinivalue_line("markers", f"ctd_{role}: reviewed or conservatively shared CTD-01 responsibility")


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(items):
    for item in items:
        path = item.path.relative_to(ROOT).as_posix()
        name = getattr(item, "originalname", None) or item.name.split("[", 1)[0]
        for role in catalog_test_responsibilities(path, name):
            item.add_marker(f"ctd_{role}")


def pytest_collection_finish(session):
    from collections import Counter
    import json

    # Count exact collected nodes after existing manufacturer exclusions;
    # mixed-role nodes appear once per applicable role. No new exclusions.
    counts = Counter()
    for item in session.items:
        for role in CTD_ROLES:
            if item.get_closest_marker(f"ctd_{role}"):
                counts[role] += 1
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    if reporter:
        reporter.write_line("CTD_RESPONSIBILITY_COLLECTION " + json.dumps({
            "selected_nodes": len(session.items),
            "role_counts": dict(sorted(counts.items())),
            "policy": "classification-only; no responsibility-based CI exclusions",
        }, sort_keys=True))


def pytest_terminal_summary(terminalreporter):
    from catalog_admission_expectations import EXACT_SCOPE_SEEN, EXACT_SCOPE_EXECUTED
    if EXACT_SCOPE_SEEN:
        terminalreporter.write_line("CTD_EXACT_QUALIFICATION_EXECUTION " + json.dumps({
            "eligible_icpns": len(EXACT_SCOPE_SEEN),
            "executed_icpns": len(EXACT_SCOPE_EXECUTED),
            "reused_icpns": len(EXACT_SCOPE_SEEN - EXACT_SCOPE_EXECUTED),
        }, sort_keys=True))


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
