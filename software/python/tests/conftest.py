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
    import shutil
    from .ppu_control_plane_fixture import root_owned_view
    tree = staged_control_plane().parent / "privileged" / "fpga-root"
    # On a PPU the Root runs with -B; this test process may have imported the
    # staged tree with bytecode on, so drop it before the tree is verified.
    for cache in list(tree.rglob("__pycache__")):
        shutil.rmtree(cache, ignore_errors=True)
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


@pytest.fixture(autouse=True)
def _dirty_set_journal_equivalence(monkeypatch: pytest.MonkeyPatch):
    """G1-A: after every durable journal write, the production log must equal
    the full working set. A change whose entity was not marked dirty shows up
    here as residue. Test-only: production never runs this comparison."""
    try:
        from plasma_manager import production_log, programming, programming_batch
    except ImportError:
        yield
        return
    import json
    import threading
    residue: list[str] = []
    #: What each thread's latest successful sync was given (its barrier).
    synced: dict[int, dict] = {}
    log_sync = production_log.ProductionLog.sync

    def recorded_sync(self, changed, **kwargs):
        before = json.loads(json.dumps(changed))
        written = log_sync(self, changed, **kwargs)
        # Lanes change a running Batch's units without this lock; a value
        # that moved during the write is marked so (None), never assumed.
        after = json.loads(json.dumps(changed))
        synced[threading.get_ident()] = {
            kind: {key: value if after.get(kind, {}).get(key) == value else None
                   for key, value in values.items()} for kind, values in before.items()}
        return written

    workflow_write = programming.BundleProgrammingWorkflow._write_journal_locked
    batch_write = programming_batch.ProgrammingBatchCoordinator._write_journal_locked

    def checked_workflow(self, *args, **kwargs):
        workflow_write(self, *args, **kwargs)
        if self.production_log is not None:
            starts = sorted(self._starts.values(), key=lambda s: s["issued_at"])
            residue.extend(f"workflow:{kind}" for kind in _journal_residue({
                "run": {r.run_id: r.journal_dict() for r in self._runs.values()},
                "start": {s["start_id"]: programming._journal_start(s) for s in starts},
            }, self.production_log._state))

    def checked_batch(self, *args, **kwargs):
        batch_write(self, *args, **kwargs)
        if self.production_log is not None:
            owned = list(self._batches.values())
            kept = sorted((b for b in owned if b["outcome"] not in (None, "OUTCOME_UNKNOWN")),
                          key=lambda b: b["created_at"])[-programming_batch.MAX_BATCHES_RETAINED:]
            kept += [b for b in owned if b["outcome"] in (None, "OUTCOME_UNKNOWN")]
            # A finished Batch is compared only when marked dirty, so its
            # durable image must equal memory now. A running Batch needs no
            # mark: this very barrier must have carried its head and every
            # unit (always checked), and stored exactly the value it was given
            # (checked unless a lane provably changed that unit during the
            # write: lanes change a running Batch outside this lock).
            state = self.production_log._state
            given = synced.pop(threading.get_ident(), {})
            heads, units, members = {}, {}, {"batch": set(), "unit": set()}
            for batch in kept:
                head, parts = production_log.split_batch(batch)
                members["batch"].add(batch["batch_id"])
                members["unit"].update(parts)
                if batch["outcome"] not in (None, "OUTCOME_UNKNOWN"):
                    heads[batch["batch_id"]] = head
                    units.update(parts)
                    continue
                carried = {"batch": [batch["batch_id"]], "unit": list(parts)}
                for kind, keys in carried.items():
                    for key in keys:
                        if key not in given.get(kind, {}):
                            residue.append(f"batch:running {kind}[{key}] not carried")
                        elif (given[kind][key] is not None
                              and given[kind][key] != state.get(kind, {}).get(key)):
                            residue.append(f"batch:running {kind}[{key}] stored differently")
            residue.extend(f"batch:{kind}:members" for kind in members
                           if members[kind] != set(state.get(kind, {})))
            residue.extend(f"batch:{kind}" for kind in _journal_residue(
                {"batch": heads, "unit": units},
                {kind: {key: state.get(kind, {}).get(key) for key in values}
                 for kind, values in (("batch", heads), ("unit", units))}))

    monkeypatch.setattr(production_log.ProductionLog, "sync", recorded_sync)
    monkeypatch.setattr(programming.BundleProgrammingWorkflow, "_write_journal_locked",
                        checked_workflow)
    monkeypatch.setattr(programming_batch.ProgrammingBatchCoordinator, "_write_journal_locked",
                        checked_batch)
    yield
    assert not residue, f"journal writes left unwritten changes: {sorted(set(residue))}"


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
    return "general"


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--plasma-ci-suite",
        choices=("general", "icpn-sqlite", "packaging", "batch-stress", "mock-browser", "mock-cd", "ci-governance"),
        default=None,
        help="Select a disjoint PLASMA CI test suite; absent means all tests",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    suite = config.getoption("--plasma-ci-suite")
    if suite is None:
        return
    selected = [item for item in items if _plasma_ci_test_suite(item) == suite]
    deselected = [item for item in items if _plasma_ci_test_suite(item) != suite]
    if deselected:
        config.hook.pytest_deselected(items=deselected)
    items[:] = selected
