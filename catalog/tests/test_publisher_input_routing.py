"""Every input the Engineering Publisher actually uses must trigger Catalog CI.

Inputs are observed, not inferred from directory names: a real publish runs
under a Python audit hook that records every repository file it opens, and
the Python side is the Publisher's static import closure used by the
Component Artifact Cache key.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from fnmatch import fnmatchcase
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/python-icpn-sqlite.yml"

_TRACE = r"""
import json, os, sys, tempfile
from pathlib import Path
root = Path(sys.argv[1]).resolve()
opened = set()
def hook(event, args):
    if event == "open" and isinstance(args[0], (str, bytes, os.PathLike)):
        try:
            path = Path(os.fsdecode(args[0])).resolve()
        except (OSError, ValueError):
            return
        if path.is_relative_to(root):
            opened.add(path.relative_to(root).as_posix())
sys.addaudithook(hook)
sys.path[:0] = json.loads(sys.argv[2])
os.environ["PLASMA_DEVICE_CATALOG_MANIFEST"] = str(root / "data/device-catalog/production/icpn-v1-manifest.json")
os.environ["PLASMA_IC_SUPPORT_ROOT"] = str(root / "data/ic-support")
os.environ["PLASMA_RUNTIME_EVIDENCE_ROOT"] = str(root)
from catalog.catalog_engineering_repository import publish_product_catalog
with tempfile.TemporaryDirectory() as temporary:
    publish_product_catalog(Path(os.environ["PLASMA_DEVICE_CATALOG_MANIFEST"]),
                            Path(temporary) / "product.sqlite3", actor="input-trace")
print(json.dumps(sorted(p for p in opened if "__pycache__" not in p)))
"""


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _patterns(event: str, workflow: Path = WORKFLOW) -> list[str]:
    section = workflow.read_text(encoding="utf-8").split(f"  {event}:\n", 1)[1]
    result, in_paths = [], False
    for line in section.splitlines():
        if line and not line.startswith("    "):
            break
        if line == "    paths:":
            in_paths = True
            continue
        if line.startswith("    ") and not line.startswith("      "):
            in_paths = False
        if in_paths and line.strip().startswith('- "'):
            result.append(line.strip().split('"', 2)[1])
    assert result, event
    return result


def _routes(patterns: list[str], path: str) -> bool:
    selected = False
    for pattern in patterns:
        if fnmatchcase(path, pattern.lstrip("!")):
            selected = not pattern.startswith("!")
    return selected


def test_every_traced_publisher_input_triggers_catalog_ci() -> None:
    cache = _load("publisher_routing_cache", ROOT / "tools/ci/component-artifact-cache.py")
    runtime = _load("publisher_routing_runtime", ROOT / "controller/packaging/tools/control-station-runtime.py")
    roots = [str(ROOT), *json.loads(runtime._python_source_roots(ROOT))]
    completed = subprocess.run([sys.executable, "-I", "-B", "-c", _TRACE, str(ROOT), json.dumps(roots)],
                               cwd=ROOT, capture_output=True, text=True, check=True, timeout=900)
    opened = json.loads(completed.stdout.strip().splitlines()[-1])
    data = [p for p in opened if not p.endswith(".py")]
    python = [p for p in opened if p.endswith(".py")]
    closure = set(cache.catalog_import_closure(ROOT))
    # The static closure that keys the Catalog artifact covers every Python
    # source the real publish loaded from the repository.
    assert set(python) <= closure, sorted(set(python) - closure)
    assert len(data) > 100, len(data)
    for event in ("push", "pull_request"):
        patterns = _patterns(event)
        unrouted = sorted(p for p in (*data, *closure) if not _routes(patterns, p))
        assert not unrouted, (event, unrouted)


def test_ctd_exact_row_filter_for_multiple_manufacturers(monkeypatch) -> None:
    # The family tests run independently in ordinary Research. Re-running
    # them here rebuilt their shared providers before reaching the filter.
    # Keep only this unit check of the existing selection/counter contract.
    import catalog_admission_expectations as expectations
    from plasma_web.device_catalog import get_default_device_catalog

    exact = {("NXP", "MC9S12XEG128CAL"), ("Microchip", "ATSAML10D14A-MF"),
             ("Microchip", "PIC32MX110F016B-I/ML")}
    rows = [row for row in get_default_device_catalog().records
            if (row.vendor, row.family) in {("NXP", "S12XE"),
                                           ("Microchip", "SAML1X"), ("Microchip", "PIC32MX")}]
    with monkeypatch.context() as isolated:
        isolated.setenv("CTD_EXACT_QUALIFICATION_SCOPE", json.dumps(sorted(exact)))
        isolated.setattr(expectations, "EXACT_SCOPE_SEEN", set())
        isolated.setattr(expectations, "EXACT_SCOPE_EXECUTED", set())
        filtered = expectations.qualification_rows(rows)
        assert {(row.vendor, row.identifier) for row in filtered} == exact
        assert len(expectations.EXACT_SCOPE_SEEN) == len(rows) > len(exact)
        assert len(expectations.EXACT_SCOPE_EXECUTED) == len(exact)


def test_promotion_report_and_research_test_ownership_do_not_duplicate() -> None:
    promotion = ROOT / ".github/workflows/catalog-promotion-framework.yml"
    body = promotion.read_text(encoding="utf-8")
    assert "CROSS_MANUFACTURER_PROMOTION_FRAMEWORK_PASS" not in body
    assert "python -m catalog.qualification.catalog_promotion_framework " not in body
    shared = WORKFLOW.read_text(encoding="utf-8")
    assert shared.count("CROSS_MANUFACTURER_PROMOTION_FRAMEWORK_PASS") == 1
    assert '--product-catalog-dir "$PLASMA_PRODUCT_CATALOG_DIR"' in shared
    assert shared.index("Verify product Catalog snapshot") < shared.index("Emit deterministic coverage")
    assert "python catalog/tests/" not in body
    assert "for test_file in catalog/tests/" not in body
    # Each promotion trigger has an equal or broader ICPN test-owner path.
    # The report job can stay independent without silently losing test coverage.
    for event in ("push", "pull_request"):
        owner = _patterns(event)
        for pattern in _patterns(event, promotion):
            assert _routes(owner, pattern), (event, pattern)
        for test in (ROOT / "catalog/tests").glob("test_nxp_*_l1_admission*.py"):
            assert _routes(owner, test.relative_to(ROOT).as_posix())


def test_ctd_sqlite_responsibility_inventory_is_explicit_and_fail_safe() -> None:
    import ast
    from conftest import CTD_ROLES, SQLITE_RESPONSIBILITIES, catalog_test_responsibilities

    path = "catalog/tests/test_catalog_sqlite_repository.py"
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    nodes = {node.name for node in tree.body
             if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
             and node.name.startswith("test_")}
    assert set(SQLITE_RESPONSIBILITIES) == nodes
    assert all(roles and len(set(roles)) == len(roles) and set(roles) <= set(CTD_ROLES)
               for roles in SQLITE_RESPONSIBILITIES.values())
    assert catalog_test_responsibilities(path, "test_readers_observe_complete_revision_during_publish") == ("transaction",)
    assert set(catalog_test_responsibilities(path, "test_current_l2_batch_transaction_contract")) == {"qualification", "transaction"}
    assert catalog_test_responsibilities(path, "unknown_new_test") == CTD_ROLES
    assert catalog_test_responsibilities("catalog/tests/test_future_vendor.py", "test_unknown") == CTD_ROLES


def test_scope_or_tampered_plan_never_substitutes_for_accepted_test_evidence() -> None:
    planner = _load("ctd_fail_closed_planner", ROOT / "catalog/tools/catalog-family-delta.py")
    for plan in (
        {"mode": "scoped", "unaffected_exact_count": 1,
         "ignore": ["catalog/tests/test_changed.py"],
         "product_ignore": ["software/python/tests/test_changed.py"]},
        {"mode": "all", "ignore": []},
        {"mode": "scoped", "ignore": ["catalog/tests/test_future_vendor.py"]},
    ):
        executable = planner.executable_pytest_plan(plan)
        assert executable["ignore"] == []
        assert executable["product_ignore"] == []
        assert executable["reuse"].startswith("NOT_VERIFIED")
        assert executable["proposed_ignore"] == plan.get("ignore", [])


def test_ctd_requires_accepted_test_receipt_before_replaying_comparison(monkeypatch) -> None:
    planner = _load("ctd_receipt_first", ROOT / "catalog/tools/catalog-family-delta.py")
    base, head = "a" * 40, "b" * 40
    selected = {"mode": "scoped", "unaffected_exact_count": 15,
                "exact_affected": [["nxp", "added1"]],
                "ignore": ["catalog/tests/test_nxp_s12xe_l1_admission.py"]}
    observed = []

    def receipt(revision):
        observed.append(("verify receipt", revision))
        return None

    def compare(before, after, plan):
        observed.append(("compare the actual trees", before, after))
        assert plan is selected
        return plan

    monkeypatch.setattr(planner, "research_pytest_plan", lambda *_: selected)
    monkeypatch.setattr(planner, "accepted_baseline", receipt)
    monkeypatch.setattr(planner, "verified_research_plan", compare)
    result = planner.prepare_research_plan(base, head)
    assert observed == [("verify receipt", base)]
    assert result["mode"] == "all" and result["ignore"] == result["product_ignore"] == []
    assert not result.get("accepted_baseline")
    monkeypatch.setattr(planner, "accepted_baseline", lambda _: {"merged": base})
    result = planner.prepare_research_plan(base, head)
    assert observed[-1] == ("compare the actual trees", base, head)
    assert result["reuse"] == "VERIFIED" and result["ignore"] == selected["ignore"]


def test_ctd_prepared_plan_requires_accepted_baseline_and_exact_digest(tmp_path, monkeypatch) -> None:
    import hashlib
    planner = _load("ctd_bound_planner", ROOT / "catalog/tools/catalog-family-delta.py")
    base, head = "a" * 40, "b" * 40
    proposed = {"mode": "scoped", "unaffected_exact_count": 15,
                "exact_affected": [["nxp", "added1"]],
                "ignore": ["catalog/tests/test_nxp_s12xe_l1_admission.py"],
                "product_ignore": ["software/python/tests/test_device_catalog_stm32f3.py"]}
    accepted = {"merged": base, "run_id": 10, "artifact_id": 12}
    verified = planner.executable_pytest_plan(proposed, accepted)
    assert verified["reuse"] == "VERIFIED"
    assert verified["ignore"] == proposed["ignore"]
    assert verified["product_ignore"] == proposed["product_ignore"]
    assert not planner.executable_pytest_plan({"mode": "all", "ignore": ["x"]}, accepted)["ignore"]
    assert not planner.executable_pytest_plan({**proposed, "unaffected_exact_count": 0}, accepted)["ignore"]
    for key, forbidden in (
        ("ignore", "catalog/tests/test_catalog_sqlite_repository.py"),
        ("ignore", "catalog/tests/test_future_vendor.py"),
        ("product_ignore", "software/python/tests/test_manager_sqlite_selector.py"),
        ("product_ignore", "catalog/tests/test_nxp_s12xe_l1_admission.py"),
    ):
        bad = {**proposed, key: [forbidden]}
        blocked = planner.executable_pytest_plan(bad, accepted)
        assert blocked["ignore"] == blocked["product_ignore"] == []
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    assert planner.accepted_baseline(base) is None

    path = tmp_path / "plan.json"
    bound = {**verified, "base": base, "head": head, "checkout": head}
    monkeypatch.setattr(planner.subprocess, "run",
                        lambda args, **kw: subprocess.CompletedProcess(args, 0))

    def write(plan):
        path.write_text(json.dumps(plan), encoding="utf-8")
        return hashlib.sha256(path.read_bytes()).hexdigest()

    digest = write(bound)
    assert planner.prepared_executable_plan(path, base, head, head, digest) == bound
    for identity in ((base, head, head, ""), (base, head, head, "0" * 64),
                     (base, head, "c" * 40, digest), ("c" * 40, head, head, digest)):
        fallback = planner.prepared_executable_plan(path, *identity)
        assert fallback["ignore"] == fallback["product_ignore"] == []
    for changed in ({**bound, "accepted_baseline": {"merged": "c" * 40}},
                    {**bound, "reuse": "NOT_VERIFIED"},
                    {**bound, "unaffected_exact_count": 0},
                    {**bound, "mode": "all"},
                    {**bound, "ignore": "invalid"},
                    {**bound, "ignore": ["catalog/tests/test_catalog_sqlite_repository.py"]},
                    {**bound, "ignore": ["catalog/tests/test_future_vendor.py"]},
                    {**bound, "product_ignore": ["software/python/tests/test_manager_sqlite_selector.py"]}):
        fallback = planner.prepared_executable_plan(path, base, head, head, write(changed))
        assert fallback["ignore"] == fallback["product_ignore"] == []
    write(bound)
    path.write_text(json.dumps({**bound, "ignore": ["tampered.py"]}), encoding="utf-8")
    assert not planner.prepared_executable_plan(path, base, head, head, digest)["ignore"]


def test_exact_only_reuse_needs_accepted_scope_and_sanitized_environment(tmp_path, monkeypatch) -> None:
    import hashlib
    planner = _load("ctd_exact_only_planner", ROOT / "catalog/tools/catalog-family-delta.py")
    base, head = "a" * 40, "b" * 40
    accepted = {"merged": base, "run_id": 10, "artifact_id": 12}
    scoped = planner.executable_pytest_plan(
        {"mode": "scoped", "unaffected_exact_count": 15, "exact_affected": [["nxp", "added1"]],
         "ignore": [], "product_ignore": []},
        accepted,
    )
    bound = {**scoped, "base": base, "head": head, "checkout": head}
    path = tmp_path / "plan.json"
    monkeypatch.setenv("CTD_EXACT_QUALIFICATION_SCOPE", '[["nxp","injected"]]')
    monkeypatch.setattr(planner.subprocess, "run",
                        lambda args, **kw: subprocess.CompletedProcess(args, 0))

    def read(plan):
        raw = json.dumps(plan).encode()
        path.write_bytes(raw)
        return planner.prepared_executable_plan(path, base, head, head, hashlib.sha256(raw).hexdigest())

    verified = read(bound)
    assert verified["reuse"] == "VERIFIED"
    assert verified["ignore"] == verified["product_ignore"] == []
    scope = planner.pytest_environment(research_plan=verified)["CTD_EXACT_QUALIFICATION_SCOPE"]
    assert json.loads(scope) == [["nxp", "added1"]]
    assert "CTD_EXACT_QUALIFICATION_SCOPE" not in planner.pytest_environment()

    for tampered in ({**bound, "accepted_baseline": {"merged": "c" * 40}},
                     {k: v for k, v in bound.items() if k != "accepted_baseline"},
                     {**bound, "unaffected_exact_count": 0}):
        fallback = read(tampered)
        assert fallback["mode"] == "all" and fallback["reuse"].startswith("NOT_VERIFIED")
        assert "CTD_EXACT_QUALIFICATION_SCOPE" not in planner.pytest_environment(research_plan=fallback)

    monkeypatch.setattr(planner.subprocess, "run",
                        lambda args, **kw: subprocess.CompletedProcess(args, 1))
    fallback = read(bound)
    assert fallback["reason"] == "dirty tracked checkout"
    assert "CTD_EXACT_QUALIFICATION_SCOPE" not in planner.pytest_environment(research_plan=fallback)
