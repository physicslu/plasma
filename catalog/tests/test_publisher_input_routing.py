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


def test_promotion_report_and_research_test_ownership_do_not_duplicate() -> None:
    promotion = ROOT / ".github/workflows/catalog-promotion-framework.yml"
    body = promotion.read_text(encoding="utf-8")
    assert "CROSS_MANUFACTURER_PROMOTION_FRAMEWORK_PASS" in body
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


def test_catalog_delta_accepts_only_an_additive_binding() -> None:
    runtime = _load("qual_binding_runtime", ROOT / "controller/packaging/tools/control-station-runtime.py")
    old = b"def qualification_source_bindings(catalog):\n    yield existing(catalog)\n"
    new = old + (
        b"    from catalog.qualification.next_route import qualification_source_bindings as next_binding\n"
        b"    yield from next_binding(catalog)\n"
    )
    check = runtime._added_qualification_binding
    assert check(old, new) == "catalog/qualification/next_route.py"
    assert check(old, new.replace(b"existing(catalog)", b"different(catalog)")) is None
    assert check(old, new.replace(b"as next_binding", b"as existing").replace(b"from next_binding", b"from existing")) is None
    assert check(old, new + b"\ndef changed_common_rule(): pass\n") is None
    assert check(old, new.replace(b"yield from next_binding(catalog)", b"yield from next_binding(another)")) is None


def test_catalog_delta_accepts_only_the_bounded_provenance_rewrite() -> None:
    runtime = _load("provenance_ast_runtime", ROOT / "controller/packaging/tools/control-station-runtime.py")
    reader = b'''def locked_bytes(root, name, expected):
    raw = (root / name).read_bytes()
    _require(git_blob(raw) == expected, "source lock drift: " + name)
    return raw
'''
    providers = b'''from catalog.qualification.data_qualification import (
    load_qualification_providers, lpc_iap_programming,
)
class Bindings:
    def pin(packet, q, locks):
        qualified = ("probe", "erase", "program", "read", "verify")
        a = load(_L4_ARTIFACTS, packet["engine_input_locks"]["artifact_pins_blob_sha1"])
        b = json.loads(locked(_L4_ARTIFACTS, locks[_L4_ARTIFACTS]))
        prior, engine, artifact = (load(p, q["repo_locks"][p]) for p in (_S32K144_PRIOR, _L4_ENGINE, _L4_ARTIFACTS))
        prior, engine, artifact = (load(p, q["repo_locks"][p]) for p in (_S32K146_PRIOR, _L4_ENGINE, _L4_ARTIFACTS))
'''
    after_reader = reader.replace(b'    _require(', b'''    if git_blob(raw) != expected and name == ARTIFACTS:
        from catalog.catalog_engineering_repository import _equivalent_historical_engine_pin
        return _equivalent_historical_engine_pin(root, raw, expected)
    _require(''')
    after_providers = providers.replace(b"load_qualification_providers, ", b"load_qualification_providers, locked_json, ")
    after_providers = after_providers.replace(b'load(_L4_ARTIFACTS, packet', b'locked_json(root, _L4_ARTIFACTS, packet')
    after_providers = after_providers.replace(b'json.loads(locked(_L4_ARTIFACTS, locks[_L4_ARTIFACTS]))',
                                              b'locked_json(root, _L4_ARTIFACTS, locks[_L4_ARTIFACTS])')
    for prior in (b"_S32K144_PRIOR", b"_S32K146_PRIOR"):
        after_providers = after_providers.replace(
            b'prior, engine, artifact = (load(p, q["repo_locks"][p]) for p in (' + prior + b', _L4_ENGINE, _L4_ARTIFACTS))',
            b'prior, engine = (load(p, q["repo_locks"][p]) for p in (' + prior + b', _L4_ENGINE))\n'
            b'        artifact = locked_json(root, _L4_ARTIFACTS, q["repo_locks"][_L4_ARTIFACTS])')
    baseline = (reader, providers)
    check = runtime._provenance_reader_rewrite
    assert check(baseline, (after_reader, after_providers))
    assert not check(baseline, (after_reader.replace(b'name == ARTIFACTS', b'True'), after_providers))
    assert not check(baseline, (after_reader, after_providers.replace(b'"verify"', b'"unlock"')))
    assert not check(baseline, (after_reader, after_providers.replace(b'q["repo_locks"]', b'packet')))
    assert not check(baseline, (after_reader, after_providers + b'\ndef unexpected(): pass\n'))


def test_archive_only_engine_repin_reuses_accepted_qualification(tmp_path, monkeypatch) -> None:
    """Catalog acceptance only: a new archive identity is not new IC evidence.

    Create a local synthetic commit from the actual checkout. The changed pin
    stands for a repacked archive; no binary, artifact trust, or device
    qualification is asserted by this fixture. Export both real Git trees.
    """
    import hashlib
    import sqlite3
    import pytest
    from catalog.catalog_engineering_repository import publish_product_catalog, validate_accepted_catalog_delta
    from plasma_web.device_catalog import DeviceCatalogIntegrityError
    from catalog.qualification import programming_qualification

    runtime = _load("repin_catalog_runtime", ROOT / "controller/packaging/tools/control-station-runtime.py")
    repo = tmp_path / "repo"
    subprocess.run(["git", "clone", "--quiet", "--shared", "--no-checkout", str(ROOT), str(repo)],
                   check=True, timeout=120)

    def git(*args, data=None):
        return subprocess.check_output(
            ["git", "--no-replace-objects", "-C", str(repo),
             "-c", "user.name=Catalog regression", "-c", "user.email=catalog-regression@example.invalid", *args],
            input=data, timeout=120).decode().strip()

    base = git("rev-parse", "HEAD")
    assert base == subprocess.check_output(
        ["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()
    before, after = tmp_path / "before", tmp_path / "after"
    before.mkdir()
    after.mkdir()
    runtime._export_canonical_catalog(repo, before)
    pin = "release/plasma-openocd-engine-artifacts.json"
    document = json.loads((before / pin).read_bytes())
    document["artifacts"]["armv7l"]["artifact_sha256"] = hashlib.sha256(
        b"synthetic archive-only repin").hexdigest()
    raw = (json.dumps(document, indent=2) + "\n").encode()
    git("read-tree", base)
    blob = git("hash-object", "-w", "--stdin", data=raw)
    git("update-index", "--cacheinfo", f"100644,{blob},{pin}")
    tree = git("write-tree")
    candidate = git("commit-tree", tree, "-p", base, "-m", "Synthetic archive-only repin")
    git("update-ref", "HEAD", candidate, base)
    runtime._export_canonical_catalog(repo, after)
    assert (after / pin).read_bytes() == raw

    from plasma_web.device_catalog import DeviceCatalog
    git("checkout-index", "--all", "--force")
    for source in (after, repo):
        catalog = DeviceCatalog.from_manifest(source / runtime.CATALOG_MANIFEST_RELATIVE)
        for provider in (programming_qualification._Stm32L4QualificationProvider,
                         programming_qualification._NxpS32k144SourceOnlyProvider):
            assert provider(catalog, source).reviewed_exact_keys

    def forbidden(*args, **kwargs):
        raise AssertionError("archive-only repin must not initialize qualifications")

    monkeypatch.setattr(programming_qualification, "ProgrammingQualificationRegistry", forbidden)
    monkeypatch.setattr(programming_qualification, "qualification_source_bindings", forbidden)
    result = validate_accepted_catalog_delta(
        before / runtime.CATALOG_MANIFEST_RELATIVE,
        after / runtime.CATALOG_MANIFEST_RELATIVE, {pin})
    expected = DeviceCatalog.from_manifest(before / runtime.CATALOG_MANIFEST_RELATIVE).size
    assert result == {"qualified": [], "unchanged": expected,
                      "software_provider_initializations": 0, "candidate_route_initializations": 0}

    # Exercise the actual Publisher with the same provider entry points forbidden.
    snapshots = []
    for source in (before, after):
        file = tmp_path / (source.name + ".sqlite3")
        revision = publish_product_catalog(source / runtime.CATALOG_MANIFEST_RELATIVE,
                                           file, actor="engineering-publisher")
        with sqlite3.connect(file.as_uri() + "?mode=ro", uri=True) as db:
            assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            assert not db.execute("PRAGMA foreign_key_check").fetchall()
            records = db.execute(
                "SELECT vendor_key, icpn_key, record_json, qualification_json "
                "FROM catalog_records ORDER BY vendor_key, icpn_key").fetchall()
            assert len(records) == expected
            assert all(json.loads(q)["execution_authorized"] is False for _, _, _, q in records)
        snapshots.append((revision, records))
    assert snapshots[0] == snapshots[1]

    source_lock = next(proof["data"][pin]
                       for shard in (before / runtime.CATALOG_MANIFEST_RELATIVE).parent.glob("accepted/*/*.json")
                       for _, proof, _ in json.loads(shard.read_bytes()) if pin in proof["data"])
    history = after / ".catalog-engine-pin-history" / source_lock
    original = (before / pin if source_lock == git("rev-parse", f"{base}:{pin}")
                else before / ".catalog-engine-pin-history" / source_lock)
    assert history.read_bytes() == original.read_bytes()

    # These are engineering dependencies, not the interchangeable archive.
    for field in ("binary_sha256", "build_inputs_sha256", "payload_sha256", "admission_sha256"):
        altered = json.loads(raw)
        altered["artifacts"]["armv7l"][field] = "a" * 64
        (after / pin).write_text(json.dumps(altered), encoding="utf-8")
        with pytest.raises(DeviceCatalogIntegrityError, match="source lock drift"):
            validate_accepted_catalog_delta(
                before / runtime.CATALOG_MANIFEST_RELATIVE,
                after / runtime.CATALOG_MANIFEST_RELATIVE, {pin})
    (after / pin).write_bytes(raw)
    history.write_bytes(b"forged provenance")
    with pytest.raises(DeviceCatalogIntegrityError, match="source lock drift"):
        validate_accepted_catalog_delta(
            before / runtime.CATALOG_MANIFEST_RELATIVE,
            after / runtime.CATALOG_MANIFEST_RELATIVE, {pin})
    history.unlink()
    with pytest.raises(DeviceCatalogIntegrityError, match="missing historical Engine pin"):
        validate_accepted_catalog_delta(
            before / runtime.CATALOG_MANIFEST_RELATIVE,
            after / runtime.CATALOG_MANIFEST_RELATIVE, {pin})

    # An authentic Git object at the wrong path is not pin provenance. Bind
    # the false proof to a reachable, well-formed pin blob under another path.
    wrong_path = "release/catalog-evidence-lookalike.json"
    forged = json.loads(raw)
    forged["artifacts"]["armv7l"]["artifact_sha256"] = hashlib.sha256(b"wrong Git path").hexdigest()
    forged_blob = git("hash-object", "-w", "--stdin", data=json.dumps(forged).encode())
    shard = next(p for p in (before / runtime.CATALOG_MANIFEST_RELATIVE).parent.glob("accepted/*/*.json")
                 if any(pin in proof["data"] for _, proof, _ in json.loads(p.read_bytes())))
    groups = json.loads(shard.read_bytes())
    next(proof for _, proof, _ in groups if pin in proof["data"])["data"][pin] = forged_blob
    shard_blob = git("hash-object", "-w", "--stdin", data=json.dumps(groups).encode())
    git("read-tree", candidate)
    git("update-index", "--add", "--cacheinfo", f"100644,{forged_blob},{wrong_path}")
    git("update-index", "--cacheinfo", f"100644,{shard_blob},{shard.relative_to(before)}")
    invalid = git("commit-tree", git("write-tree"), "-p", candidate, "-m", "Wrong proof path")
    with pytest.raises(runtime.RuntimePackagingError, match="cannot verify historical Engine pin export") as refused:
        runtime._export_committed_trees(repo, tmp_path / "invalid", runtime.CATALOG_TREES, ref=invalid)
    assert "missing from committed path ancestry" in str(refused.value.__cause__)
