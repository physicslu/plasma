"""Offline SQLite authority for legacy Phase 42/43 REST Catalog regression tests.

Only the REST tests get a qualified, explicit Catalog. Missing-DB/fail-closed
tests outside these legacy modules remain unconfigured by design.
"""
from __future__ import annotations

import sys
from pathlib import Path

# Standalone unittest and pytest importlib collection use the same test-only helpers.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import pytest

from .ppu_control_plane_fixture import staged_control_plane

# RAO M2-01: PS control-plane sources live under ps/<root>/ and are installed flat.
# Modules imported by name (ppu_site_worker, ppu_unified_deployment, ...) resolve
# from the staged installed layout, exactly as on the PPU. The staged protected
# Root code tree beside it (#1817 P1: <install>/../privileged/fpga-root) goes
# first, so the Root portion of the pl.hil namespace (fpga_image_root/guard/
# admission) is the copy the Bootstrap's B2 qualification trusts; other pl.hil
# modules still resolve from the checkout portion.
sys.path.insert(0, str(staged_control_plane()))
sys.path.insert(0, str(staged_control_plane().parent / "privileged" / "fpga-root"))


@pytest.fixture(autouse=True)
def _staged_root_tree_is_root_owned(monkeypatch):
    """Host confinement only: the staged protected Root tree is seen as
    root-owned, as on a PPU, so the real Root code verifier runs unchanged."""
    import json
    from .ppu_control_plane_fixture import root_owned_view
    tree = staged_control_plane().parent / "privileged" / "fpga-root"
    # On a PPU the Root runs with -B; this test process may have imported the
    # staged tree with bytecode on, so drop what the release did not pin.
    pinned = json.loads((tree / ".plasma-privileged-code.json").read_text())["files"]
    for cached in list(tree.rglob("__pycache__/*")):
        if cached.relative_to(tree).as_posix() not in pinned:
            cached.unlink()
    root_owned_view(monkeypatch, tree)


@pytest.fixture(scope="session")
def _phase_rest_qualified_catalog(tmp_path_factory: pytest.TempPathFactory) -> Path:
    from product_catalog_fixture import seed_product_catalog

    database = tmp_path_factory.mktemp("phase-rest-qualified-catalog") / "catalog.db"
    seed_product_catalog(database)
    return database


@pytest.fixture(autouse=True)
def _provision_legacy_phase_rest_catalog(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = request.module.__name__.rsplit(".", 1)[-1]
    if not module.startswith(("test_device_catalog_phase42", "test_device_catalog_phase43")):
        return
    if "rest_catalog" not in request.node.name:
        return
    database = request.getfixturevalue("_phase_rest_qualified_catalog")
    monkeypatch.setenv("PLASMA_CATALOG_SQLITE_DB", str(database))


def _journal_residue(kind_values: dict, state: dict) -> list[str]:
    """``kind[key.field]`` where the durable image differs from memory."""
    import json
    found = []
    for kind, values in kind_values.items():
        current, durable = json.loads(json.dumps(values)), state.get(kind, {})
        for key in sorted(set(current) | set(durable)):
            now, then = current.get(key) or {}, durable.get(key) or {}
            found += [f"{kind}[{key}.{name}]" for name in sorted(set(now) | set(then))
                      if now.get(name) != then.get(name)]
    return found


# CI routing keeps slow packaging and ICPN/SQLite qualification out of the
# ordinary SW/PPU regression. Local pytest (no --plasma-ci-suite) still runs all
# tests. The categories are disjoint and own the test selection in one place.
from fnmatch import fnmatchcase

_CI_PACKAGING_FILES = frozenset({
    "test_control_station_runtime.py",
    "test_control_station_release.py",
    "test_macos_control_station_installer.py",
    "test_windows_control_station_installer.py",
    "test_product_release.py",
    "test_product_release_canonical_paths.py",
})
# Dedicated long-session Batch Coordinator / Journal stress cases; ordinary
# programming CI still covers short Repeat/Retry/Stop/SAFE_OFF regressions.
_CI_BATCH_STRESS_CASES = frozenset({
    "test_t04_repeat_100_accumulates_every_cycle",
    "test_long_session_keeps_every_cycle_with_bounded_memory_and_journal",
    "test_t21_status_and_history_reads_stay_bounded",
})
_CI_PACKAGING_MANAGER_CASES = frozenset({
    "test_packaged_manager_serves_selector_from_its_own_catalog",
    "test_catalog_export_is_raw_git_blob_bytes_even_with_autocrlf",
})
# Research and Qualification tests live in catalog/tests (Catalog CI). These
# are the Product consumers of the Catalog artifact (Selector, Manager, REST).
_CI_ICPN_SQLITE_PATTERNS = (
    "test_device_catalog*.py",
    "test_manager_sqlite_selector.py",
    "test_manager_device_selector.py",
)
# The slowest files of the ordinary regression run in two parallel jobs. A file
# that is not listed stays in "general", which always runs.
# Manager and PPU Runtime together.
_CI_INTEGRATION_FILES = frozenset({
    "test_ack_replay_isolation.py",
    "test_fpga_bundle_production_path.py",
    "test_lom_p2a2_p0_runtime_readiness.py",
    "test_lom_p2a2_p0_runtime_reconcile.py",
    "test_manager_bootstrap_rest.py",
    "test_programming_batch_lanes.py",
    "test_programming_batch_repeat.py",
    "test_programming_batch_targets.py",
    "test_programming_profile_editor.py",
    "test_programming_site_admission.py",
    "test_reservation_long_batch.py",
    "test_reservation_slow_storage.py",
    "test_wo2_f2_m2_batch_once.py",
})
# PS/PPU only. This job removes controller/manager before it tests, so a listed
# test that needs the Manager fails.
_CI_PS_PPU_FILES = frozenset({
    "test_c3_programming_operations.py",
    "test_c3_rest_flash_cycle.py",
    "test_client_server.py",
    "test_lom_p2a2_p0_bootstrap_stdlib.py",
    "test_opf_4a_openocd_reference.py",
    "test_ppu_asset_execution_gate1.py",
    "test_ppu_b3_fpga_load_gate1.py",
    "test_ppu_bootstrap_deployment.py",
    "test_ppu_bundle_v3_smoke_execution_gate1.py",
    "test_ppu_fpga_static_qualification_gate1.py",
    "test_ppu_full_copy_deployment.py",
    "test_ppu_network_activation.py",
    "test_ppu_open_provider_contract.py",
    "test_ppu_package_receive_admission_pr1.py",
    "test_ppu_single_active_asset_set_gate1.py",
    "test_ppu_stage_c2_package_launcher.py",
    "test_ppu_stage_c3_site_worker.py",
    "test_ppu_stage_c_production_integration.py",
    "test_receipt_end_of_life.py",
    "test_reserved_identity_admission.py",
    "test_runtime_slow_storage.py",
    "test_runtime_status_ack_index.py",
    "test_site_configuration_rest.py",
    "test_site_job_admission.py",
    "test_site_session_lifecycle.py",
    "test_swd_native_c_compilation.py",
    "test_z2_python_runtime_artifact.py",
})
_CI_FILE_SUITES = {"integration": _CI_INTEGRATION_FILES, "ps-ppu": _CI_PS_PPU_FILES}


def _plasma_ci_test_suite(item: pytest.Item) -> str:
    filename = item.path.name
    test_name = getattr(item, "originalname", None) or item.name.split("[", 1)[0]
    if filename == "test_mock_cd_browser_contract.py":
        return "mock-browser"
    if filename == "test_mock_cd_contract.py":
        return "mock-cd"
    if filename == "test_workflow_rationalization.py":
        return "ci-governance"
    if filename == "test_programming_batch_repeat.py" and test_name in _CI_BATCH_STRESS_CASES:
        return "batch-stress"
    if filename in _CI_PACKAGING_FILES or (
        filename == "test_manager_device_selector.py"
        and test_name in _CI_PACKAGING_MANAGER_CASES
    ):
        return "packaging"
    if any(fnmatchcase(filename, pattern) for pattern in _CI_ICPN_SQLITE_PATTERNS):
        return "icpn-sqlite"
    for suite, files in _CI_FILE_SUITES.items():
        if filename in files:
            return suite
    return "general"


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--plasma-ci-suite",
        choices=("general", "integration", "ps-ppu", "icpn-sqlite", "packaging", "batch-stress", "mock-browser", "mock-cd", "ci-governance"),
        default=None,
        help="Select a disjoint PLASMA CI test suite; absent means all tests",
    )


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    # Unlisted test files may import the Manager, which the ps-ppu job removes.
    files = _CI_FILE_SUITES.get(config.getoption("--plasma-ci-suite"))
    if files and collection_path.name.startswith("test_") and collection_path.name not in files:
        return True
    return None


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    suite = config.getoption("--plasma-ci-suite")
    if suite is None:
        return
    selected = [item for item in items if _plasma_ci_test_suite(item) == suite]
    deselected = [item for item in items if _plasma_ci_test_suite(item) != suite]
    if deselected:
        config.hook.pytest_deselected(items=deselected)
    items[:] = selected
