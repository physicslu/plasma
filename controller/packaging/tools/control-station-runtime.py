#!/usr/bin/env python3
"""Build and validate the source-tree-independent Control Station runtime payload.

This is a build-side packaging tool. It does not install services, mutate a host,
change product configuration, access a PPU, touch FPGA/PL state, or program ICs.
"""

from __future__ import annotations

import argparse
import atexit
import functools
import importlib.metadata
import hashlib
import importlib.util
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipapp
import zipfile
from pathlib import Path
from typing import Mapping, Sequence


REPO_ROOT = Path(__file__).resolve().parents[3]
RUNTIME_SCHEMA_VERSION = 1
WHEEL_RUNTIME_SCHEMA_VERSION = 2
ROLE = "control-station"
ASSET_NOTICES = "ASSET-NOTICES.txt"
ASSET_NOTICES_SHA256 = "7319373467d0bec07a2f2fdfaa6d634dcf77ab6d388d8333e63c94125e7ab008"

FORBIDDEN_RUNTIME_SEGMENTS = {".git", ".hg", ".svn", ".wrangler", "tests"}
FORBIDDEN_RUNTIME_BASENAMES = {
    ".env",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "vite.config.ts",
    "next.config.ts",
}


# Engineering publication is build-side only and runs the Research Catalog
# (catalog/, importable from RESEARCH_SOURCE_ROOT). The runtime consumes a verified
# Product SQLite seed plus the independent executable Programming Routes.
RESEARCH_SOURCE_ROOT = "."
DEVICE_SELECTOR_MODULE = "plasma_web.legacy_device_selector"
MANAGER_CATALOG_DIR = "catalog"
CATALOG_MANIFEST_RELATIVE = "data/device-catalog/production/icpn-v1-manifest.json"
PRODUCT_CATALOG_FILE = "product.sqlite3"
PRODUCT_CATALOG_REVISION_FILE = "product-revision.json"
ROUTES_RELATIVE = "data/opf/programming-routes"
_PUBLISH_CATALOG = r"""
import json, os, sys
from pathlib import Path
root, python_roots, target, repo, observe = sys.argv[1:6]
sys.path[:0] = json.loads(python_roots)
os.environ["PLASMA_DEVICE_CATALOG_MANIFEST"] = str(Path(root) / "data/device-catalog/production/icpn-v1-manifest.json")
os.environ["PLASMA_IC_SUPPORT_ROOT"] = str(Path(root) / "data/ic-support")
os.environ["PLASMA_RUNTIME_EVIDENCE_ROOT"] = root
accepted = None
changed_dependencies = ()
prior_scope = ()
source_trees = [Path(root), Path(repo)]
if len(sys.argv) > 6:
    old_root, artifact, old_revision, old_scope, *changed_dependencies = sys.argv[6:]
    prior_scope = json.loads(old_scope)
    accepted = (Path(old_root) / "data/device-catalog/production/icpn-v1-manifest.json",
                Path(artifact), old_revision)
    source_trees.insert(0, Path(old_root))
opened = set()
def record_input(event, args):
    if event != "open" or not isinstance(args[0], (str, bytes)):
        return
    try:
        path = Path(os.fsdecode(args[0])).resolve()
    except (OSError, ValueError):
        return
    if "__pycache__" in path.parts or ".git" in path.parts:
        return
    for tree in source_trees:
        if path.is_relative_to(tree) and path != tree:
            opened.add(path.relative_to(tree).as_posix())
            break
if observe == "true":
    sys.addaudithook(record_input)
from catalog.catalog_engineering_repository import publish_product_catalog
trace = {}
revision = publish_product_catalog(Path(os.environ["PLASMA_DEVICE_CATALOG_MANIFEST"]), Path(target),
                                   actor="engineering-publisher", accepted_base=accepted,
                                   changed_dependencies=tuple(changed_dependencies),
                                   prior_dependency_scope=prior_scope, qualification_trace=trace)
trace["publisher_inputs"] = sorted(opened)
print(json.dumps({"revision_sha256": revision, "qualification_execution": trace}))
"""
_SELECTOR_TRACE = r"""
import importlib, json, os, sys
from pathlib import Path
root, python_roots, artifact, revision = sys.argv[1:]
sys.path[:0] = json.loads(python_roots)
for name in ("PLASMA_DEVICE_CATALOG_MANIFEST", "PLASMA_IC_SUPPORT_ROOT", "PLASMA_RUNTIME_EVIDENCE_ROOT"):
    os.environ.pop(name, None)
from plasma_web.catalog_sqlite_repository import CatalogSqliteShadowRepository
database = Path(root) / "product.sqlite3"
CatalogSqliteShadowRepository(database).seed_product_snapshot(Path(artifact), expected_revision=revision, actor="release-packager")
(Path(root) / "product-revision.json").write_text(json.dumps({"revision_sha256": revision}) + "\n", encoding="utf-8")
os.environ["PLASMA_CATALOG_SQLITE_DB"] = str(database)
selector = importlib.import_module("plasma_web.legacy_device_selector")
counts = selector.warm()
from urllib.parse import urlencode
snapshot = CatalogSqliteShadowRepository(database).read_product_snapshot(expected_revision=revision)
expected = {(r.vendor, r.identifier) for r in snapshot.catalog.records
            if snapshot.qualifications[(r.vendor.casefold(), r.identifier.casefold())]["catalog_level"] >= 1}
records = set()
for vendor in sorted({vendor for vendor, _ in expected}):
    offset = 0
    while True:
        status, page = selector.search_response(urlencode({"q": vendor, "limit": 100, "offset": offset}))
        if status != 200:
            raise SystemExit(f"selector sweep failed: HTTP {status} {page}")
        records.update((row["vendor"], row["identifier"]) for row in page["results"])
        offset += 100
        if offset >= page["total_count"]:
            break
if records != expected or len(records) != sum(counts[str(level)] for level in (1, 2, 3)):
    raise SystemExit("incomplete product Selector sweep")
routes_root = Path(root) / "data/opf/programming-routes"
os.environ["PLASMA_PROGRAMMING_ROUTES_ROOT"] = str(routes_root)
importlib.import_module("plasma_manager.programming")
importlib.import_module("plasma_manager.programming_profiles")
bundle_v3 = importlib.import_module("plasma_opf.bundle_v3")
if not bundle_v3.load_routes(routes_root):
    raise SystemExit("no Programming Routes found")
files = ["product.sqlite3", "product-revision.json"] + [
    p.relative_to(root).as_posix() for p in routes_root.rglob("*") if p.is_file()
]
modules = sorted(m for m in sys.modules if m.split(".")[0] in ("plasma_core", "plasma_web", "plasma_opf"))
print(json.dumps({"files": sorted(files), "modules": modules, "records": len(records), "revision_sha256": revision}))
"""


class RuntimePackagingError(ValueError):
    """Raised when a Control Station runtime payload violates its contract."""


def _read_json(path: Path) -> dict[str, object]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimePackagingError(f"cannot read JSON file {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise RuntimePackagingError(f"JSON root must be an object: {path}")
    return value


def _runtime_versions(repo_root: Path) -> tuple[str, str]:
    package = _read_json(repo_root / "controller" / "web" / "package.json")
    engines = package.get("engines")
    if not isinstance(engines, dict) or not isinstance(engines.get("node"), str):
        raise RuntimePackagingError("controller/web/package.json must declare engines.node")
    node_requirement = str(engines["node"])

    pyproject_path = repo_root / "software" / "python" / "pyproject.toml"
    try:
        pyproject = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
        python_requirement = str(pyproject["project"]["requires-python"])
    except (OSError, KeyError, TypeError, tomllib.TOMLDecodeError) as exc:
        raise RuntimePackagingError(f"cannot determine Python runtime requirement: {exc}") from exc
    return node_requirement, python_requirement


def _validate_standalone_console(path: Path) -> None:
    if not path.is_dir():
        raise RuntimePackagingError(f"standalone Console directory does not exist: {path}")
    server = path / "server.js"
    if not server.is_file() or server.stat().st_size <= 0:
        raise RuntimePackagingError("standalone Console must contain a non-empty server.js")

    for item in path.rglob("*"):
        relative = item.relative_to(path)
        parts = {part.casefold() for part in relative.parts}
        forbidden = parts & FORBIDDEN_RUNTIME_SEGMENTS
        if forbidden:
            raise RuntimePackagingError(
                f"standalone Console contains source/development segment {sorted(forbidden)[0]!r}: "
                f"{relative.as_posix()}"
            )
        basename = item.name.casefold()
        if basename in FORBIDDEN_RUNTIME_BASENAMES or basename.startswith(".env."):
            raise RuntimePackagingError(
                f"standalone Console contains prohibited source/config file: {relative.as_posix()}"
            )
        if item.is_symlink():
            raise RuntimePackagingError(
                f"standalone Console symlinks are not allowed in the product payload: "
                f"{relative.as_posix()}"
            )


def _yaml_package_dir() -> Path:
    spec = importlib.util.find_spec("yaml")
    locations = list(spec.submodule_search_locations or ()) if spec is not None else []
    if len(locations) != 1:
        raise RuntimePackagingError(
            "PyYAML must be installed in the build environment to package Manager runtime"
        )
    package_dir = Path(locations[0]).resolve()
    if not (package_dir / "__init__.py").is_file():
        raise RuntimePackagingError(f"invalid PyYAML package directory: {package_dir}")
    return package_dir


def _pyyaml_license() -> tuple[str, str]:
    try:
        distribution = importlib.metadata.distribution("PyYAML")
        version = distribution.version
    except importlib.metadata.PackageNotFoundError as exc:
        raise RuntimePackagingError("PyYAML distribution metadata is unavailable") from exc

    license_text = distribution.read_text("LICENSE")
    if not license_text:
        for file in distribution.files or ():
            if Path(str(file)).name.upper().startswith("LICENSE"):
                candidate = distribution.locate_file(file)
                if candidate.is_file():
                    license_text = candidate.read_text(encoding="utf-8")
                    break
    if not license_text:
        raise RuntimePackagingError("PyYAML license text is unavailable in the build environment")
    return version, license_text


# Catalog loaders verify SHA-256 / Git blob identity, so the shipped files must
# be the committed bytes, never a working tree rewritten by checkout settings
# (e.g. CRLF on Windows runners).
# docs/evidence is exported only so the L3 physical-compatibility loader can
# replay-check its referenced receipts; the trace still ships only files read.
# Individual docs/architecture files are exported when a Catalog source lock
# makes a loader read them (STM32F103 XL documentary review, #1551).
CATALOG_TREES = (
    "data",
    "release",
    "docs/evidence",
    "docs/architecture/stm32f103-high-xl-l2-data-only-gap-audit-20261127.md",
)


def _export_canonical_catalog(repo_root: Path, destination: Path) -> None:
    """Engineering source export only; never copied into the product payload."""
    _export_committed_trees(repo_root, destination, CATALOG_TREES)


def _export_committed_trees(repo_root: Path, destination: Path, trees: Sequence[str]) -> None:
    try:
        archive = subprocess.run(
            # No EOL conversion: archive output must be the raw committed blobs.
            ["git", "-C", str(repo_root), "-c", "core.autocrlf=false", "-c", "core.eol=lf",
             "archive", "--format=tar", "HEAD", "--", *trees],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, timeout=300,
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimePackagingError(f"cannot export committed Catalog data with git archive: {exc}") from exc
    import io

    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as bundle:
        if hasattr(tarfile, "data_filter"):
            bundle.extractall(destination, filter="data")
        else:  # git archive output from this repository; no links or absolute members
            bundle.extractall(destination)


def _python_source_roots(repo_root: Path, *, research: bool = False) -> str:
    tool = _wheelhouse_tool()
    roots = tool.package_source_roots(tool.package_sources(repo_root / "software/python"))
    # Only the Engineering Publisher sees the Research root; Product traces do not.
    return json.dumps(([str((repo_root / RESEARCH_SOURCE_ROOT).resolve())] if research else []) + roots)




def _prior_catalog_dependency_scope(repo: Path, changed: tuple[str, ...]) -> str:
    """Resolve prior exact membership using its authenticated checkout, not PR code."""
    if not changed:
        return "[]"
    probe = r"""
import json, os, sys
from pathlib import Path
root = Path(sys.argv[1])
sys.path[:0] = json.loads(sys.argv[2])
os.environ["PLASMA_DEVICE_CATALOG_MANIFEST"] = str(root / "data/device-catalog/production/icpn-v1-manifest.json")
from plasma_web.device_catalog import get_default_device_catalog
from catalog.qualification.programming_qualification import qualification_source_bindings
catalog = get_default_device_catalog()
changed = set(sys.argv[3:])
print(json.dumps(sorted((sorted(paths), sorted(exact())) for paths, exact, _, _ in
                        qualification_source_bindings(catalog, root) if changed.intersection(paths))))
"""
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", probe, str(repo),
         _python_source_roots(repo, research=True), *changed],
        cwd=repo, text=True, capture_output=True, timeout=300)
    if result.returncode:
        details = result.stderr.strip().splitlines()
        detail = ": " + details[-1] if details else ""
        raise RuntimePackagingError("EQ-01 accepted predecessor Exact dependency scope is unproved" + detail)
    return result.stdout.strip()


def _catalog_dependency_changes(repo: Path, previous: Path, key: str) -> tuple[str, ...]:
    from contextlib import suppress

    spec = importlib.util.spec_from_file_location(
        "_catalog_publisher_input_proof", repo / "tools/ci/component-artifact-cache.py")
    cache = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = cache
    try:
        spec.loader.exec_module(cache)
        current = cache.catalog_inputs(repo)
        if cache.key_for(current) == key:
            return ()
        baseline = cache.catalog_inputs(previous)
        if cache.key_for(baseline) != key:
            raise RuntimePackagingError("EQ-01 accepted predecessor dependency bytes cannot be proved")
        changed = set()
        for component in ("files", "exported_inputs"):
            before, after = baseline.pop(component), current.pop(component)
            changed.update(path for path in before.keys() | after.keys() if before.get(path) != after.get(path))
        if baseline != current or not changed:
            raise RuntimePackagingError("EQ-01 unproved shared Catalog dependency change")
        return tuple(sorted(changed))
    finally:
        with suppress(KeyError):
            del sys.modules[spec.name]


def publish_catalog(repo: Path, target: Path, report: Path | None = None) -> str:
    """Publish committed inputs with the verified PR base; the report is optional."""
    repo, target = repo.resolve(), target.resolve()
    if target.exists() or (report is not None and report.exists()):
        raise RuntimePackagingError("refusing to overwrite Catalog outputs")

    def invoke(source: Path, accepted: tuple[str, ...] = ()) -> dict:
        _export_canonical_catalog(repo, source)
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-c", _PUBLISH_CATALOG, str(source),
             _python_source_roots(repo, research=True), str(target), str(repo),
             "true" if report is not None else "false", *accepted],
            cwd=source, check=True, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=900)
        return json.loads(result.stdout.strip().splitlines()[-1])

    def rev(commit: str) -> str:
        return subprocess.check_output(["git", "-C", str(repo), "rev-parse", commit], text=True).strip()

    def finish(published: dict, checkout: str, base: str | None = None) -> str:
        revision = published["revision_sha256"]
        if report is not None:
            observed = {**published["qualification_execution"], "checkout_sha": checkout,
                        "candidate_product_revision": revision}
            if base is not None:
                observed["base_sha"] = base
            with report.open("x", encoding="utf-8") as stream:
                json.dump(observed, stream, sort_keys=True)
                stream.write("\n")
        return revision

    try:
        event = os.environ.get("GITHUB_EVENT_NAME")
        if not event:
            # Explicit engineering-source generation, not hosted publication.
            with tempfile.TemporaryDirectory(prefix="plasma-catalog-publish-") as temporary:
                return finish(invoke(Path(temporary)), rev("HEAD"))

        context = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
        repository = os.environ["GITHUB_REPOSITORY"]
        head = rev("HEAD")
        if head != os.environ["GITHUB_SHA"]:
            raise RuntimePackagingError("EQ-01 publication event checkout mismatch")
        if event == "pull_request":
            pr = context["pull_request"]
            base = rev("HEAD^1")
            if (pr["base"]["ref"] != "main" or pr["base"]["sha"] != base or pr["head"]["sha"] != rev("HEAD^2")
                    or pr["head"]["repo"]["full_name"] != repository or pr["base"]["repo"]["full_name"] != repository):
                raise RuntimePackagingError("EQ-01 PR parent, checkout or repository mismatch")
        elif event == "push" and os.environ.get("GITHUB_REF") == "refs/heads/main":
            base = rev("HEAD^1")
            if (context["ref"] != "refs/heads/main" or context["before"] != base or context["after"] != head
                    or context["repository"]["full_name"] != repository):
                raise RuntimePackagingError("EQ-01 main push parent, checkout or repository mismatch")
        elif event == "workflow_dispatch" and os.environ.get("GITHUB_REF") == "refs/heads/main":
            if context["repository"]["full_name"] != repository:
                raise RuntimePackagingError("EQ-01 main dispatch repository mismatch")
            base = head
        else:
            raise RuntimePackagingError("EQ-01 no trusted Catalog predecessor for this publication event")
        if subprocess.run(["git", "-C", str(repo), "diff", "--quiet", "HEAD", "--"], check=False).returncode:
            raise RuntimePackagingError("EQ-01 requires a clean tracked checkout")
        with tempfile.TemporaryDirectory(prefix="plasma-eq01-catalog-") as temporary:
            temp = Path(temporary)
            base_source = temp / "base"
            source = temp / "candidate"
            source.mkdir()
            subprocess.run(["git", "-C", str(repo), "worktree", "add", "--detach", str(base_source), base],
                           check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                payload = temp / "verified-base"
                receipt = temp / "trusted-receipt.json"
                cache = [sys.executable, str(repo / "tools/ci/component-artifact-cache.py")]
                restored = subprocess.run(
                    [*cache, "restore", "--repo", str(base_source), "--component", "icpn-catalog",
                     "--expected-main-sha", base, "--payload", str(payload), "--receipt", str(receipt)],
                    check=True, text=True, stdout=subprocess.PIPE, timeout=900,
                )
                if restored.stdout.strip() != "HIT":
                    raise RuntimePackagingError("EQ-01 accepted-main Catalog artifact unavailable")
                dependencies = _catalog_dependency_changes(
                    repo, base_source, _read_json(receipt)["build_inputs_sha256"])
                prev = json.loads((payload / PRODUCT_CATALOG_REVISION_FILE).read_text())["revision_sha256"]
                before_scope = _prior_catalog_dependency_scope(base_source, dependencies)
                published = invoke(source, (str(base_source), str(payload / PRODUCT_CATALOG_FILE),
                                            prev, before_scope, *dependencies))
                return finish(published, head, base)
            finally:
                subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", str(base_source)],
                               check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    except (OSError, subprocess.SubprocessError, ValueError, IndexError, KeyError) as exc:
        raise RuntimePackagingError(f"EQ-01 publication failed: {getattr(exc, 'stderr', '') or exc}") from exc


@functools.lru_cache(maxsize=4)
def _trace_device_selector(repo_root: Path, artifact: Path, revision: str) -> dict[str, object]:
    canonical = Path(tempfile.mkdtemp(prefix="plasma-manager-product-"))
    atexit.register(shutil.rmtree, canonical, True)
    _export_committed_trees(repo_root, canonical, (ROUTES_RELATIVE,))
    try:
        completed = subprocess.run(
            [sys.executable, "-I", "-B", "-c", _SELECTOR_TRACE,
             str(canonical), _python_source_roots(repo_root), str(artifact), revision],
            cwd=canonical, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, timeout=900, check=True,
        )
        trace = json.loads(completed.stdout.strip().splitlines()[-1])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError) as exc:
        detail = getattr(exc, "stderr", "") or ""
        raise RuntimePackagingError(f"Manager Product Catalog trace failed: {detail[-1500:]}") from exc
    files = trace.get("files")
    if not isinstance(files, list) or PRODUCT_CATALOG_FILE not in files or not trace.get("records"):
        raise RuntimePackagingError("Manager Product Catalog trace found no public records")
    trace["canonical_root"] = str(canonical)
    return trace


def _manager_entrypoint(*, legacy_fixture: bool = False) -> str:
    return (
        "import json\n"
        "import os\n"
        "import sys\n"
        "from pathlib import Path\n"
        f"_catalog = Path(sys.argv[0]).resolve().parent / {MANAGER_CATALOG_DIR!r}\n"
        f"os.environ.setdefault('PLASMA_PROGRAMMING_ROUTES_ROOT', str(_catalog / {ROUTES_RELATIVE!r}))\n"
        "if len(sys.argv) == 3 and sys.argv[1] == '--seed-catalog':\n"
        "    from plasma_web.catalog_sqlite_repository import CatalogSqliteShadowRepository\n"
        f"    _revision = json.loads((_catalog / {PRODUCT_CATALOG_REVISION_FILE!r}).read_text(encoding='utf-8'))['revision_sha256']\n"
        f"    CatalogSqliteShadowRepository(Path(sys.argv[2])).seed_product_snapshot(_catalog / {PRODUCT_CATALOG_FILE!r}, expected_revision=_revision, actor='control-station-installer')\n"
        "    sys.exit(0)\n"
        + ("from plasma_manager.bootstrap_server import legacy_fixture_main as main\n"
         if legacy_fixture else "from plasma_manager.asgi import main\n") + "main()\n"
    )


def _copy_device_selector_catalog(repo_root: Path, files: Sequence[str], destination: Path) -> None:
    for relative in files:
        source = repo_root / relative
        if not source.is_file() or source.is_symlink():
            raise RuntimePackagingError(f"Device Selector Catalog file is not a regular file: {relative}")
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)


def _copy_traced_module(module: str, sources: dict[str, Path], app_root: Path) -> None:
    parts = module.split(".")
    relative = Path(*parts)
    # Resolve the most specific explicitly mapped package, not merely the
    # first segment. A native namespace parent has no source __init__.py.
    for length in range(len(parts), 0, -1):
        package = ".".join(parts[:length])
        if package in sources:
            candidate = sources[package].joinpath(*parts[length:])
            break
    else:
        raise RuntimePackagingError(f"unknown traced module: {module}")
    package_init = candidate / "__init__.py"
    if package_init.is_file():
        source = package_init
        target = app_root / relative / "__init__.py"
    elif candidate.is_dir() and any(name.startswith(module + ".") for name in sources):
        (app_root / relative).mkdir(parents=True, exist_ok=True)
        return
    else:
        source = candidate.with_suffix(".py")
        target = app_root / relative.with_suffix(".py")
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    # Preserve existing module CLIs when the traced module becomes a package.
    if module in {"plasma_web.catalog_sqlite_repository", "plasma_server.mock_ppu",
                  "plasma_server.mock_fleet_role"}:
        shutil.copyfile(candidate / "__main__.py", target.parent / "__main__.py")


def _build_manager_zipapp(repo_root: Path, destination: Path, artifact: Path, revision: str) -> tuple[str, str]:
    sources = _wheelhouse_tool().package_sources(repo_root / "software/python")
    manager_source = sources["plasma_manager"]
    yaml_source = _yaml_package_dir()
    pyyaml_version, license_text = _pyyaml_license()

    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="plasma-manager-zipapp-") as temporary:
        app_root = Path(temporary)
        shutil.copytree(manager_source, app_root / "plasma_manager")
        trace = _trace_device_selector(repo_root, artifact, revision)
        for module in trace["modules"]:
            _copy_traced_module(str(module), sources, app_root)
        _copy_device_selector_catalog(
            Path(str(trace["canonical_root"])), trace["files"], destination.parent / MANAGER_CATALOG_DIR
        )
        shutil.copytree(
            yaml_source,
            app_root / "yaml",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
        )
        (app_root / "__main__.py").write_text(_manager_entrypoint(legacy_fixture=True), encoding="utf-8")
        zipapp.create_archive(app_root, destination, compressed=True)

    if not destination.is_file() or destination.stat().st_size <= 0:
        raise RuntimePackagingError("Manager zipapp was not created")
    with zipfile.ZipFile(destination, "r") as archive:
        names = set(archive.namelist())
        entrypoint = archive.read("__main__.py").decode("utf-8") if "__main__.py" in names else ""
    required = {
        "__main__.py",
        "plasma_manager/server.py",
        "plasma_manager/bootstrap_server.py",
        "plasma_manager/programming.py",
        "plasma_opf/bundle_v3.py",
        "yaml/__init__.py",
    }
    missing = sorted(required - names)
    if missing:
        raise RuntimePackagingError(f"Manager zipapp is incomplete: missing {missing}")
    if "from plasma_manager.bootstrap_server import legacy_fixture_main as main" not in entrypoint:
        raise RuntimePackagingError("Manager zipapp must start through bootstrap_server")
    return pyyaml_version, license_text


def _runtime_manifest(
    *, node_requirement: str, python_requirement: str, pyyaml_version: str
) -> dict[str, object]:
    return {
        "schema_version": RUNTIME_SCHEMA_VERSION,
        "role": ROLE,
        "processes": {
            "console": {
                "runtime": "node",
                "runtime_requirement": node_requirement,
                "entrypoint": "console/server.js",
                "environment": [
                    "HOST",
                    "PORT",
                    "PLASMA_FLEET_UI_ENABLED",
                    "PLASMA_MANAGER_API_URL",
                    "PLASMA_MANAGER_PPU_ALIAS",
                ],
            },
            "manager": {
                "runtime": "python",
                "runtime_requirement": python_requirement,
                "entrypoint": "manager/manager.pyz",
                "arguments": ["--config", "<manager-config>"],
                "device_selector_catalog": f"manager/{MANAGER_CATALOG_DIR}",
            },
        },
        "packaging": {
            "console": "vinext-standalone",
            "manager": "python-zipapp",
        },
        "third_party": {
            "PyYAML": {
                "version": pyyaml_version,
                "license": "manager/THIRD_PARTY_LICENSES/PyYAML.txt",
            }
        },
    }


def _wheelhouse_tool():
    spec = importlib.util.spec_from_file_location(
        "plasma_control_station_wheelhouse", REPO_ROOT / "controller" / "utilities" / "install" / "control-station-wheelhouse.py"
    )
    if spec is None or spec.loader is None:
        raise RuntimePackagingError("Controller wheelhouse tooling is unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _wheelhouse_identity(directory: Path) -> dict[str, object]:
    lock = directory / "requirements.lock"
    if not lock.is_file() or lock.is_symlink():
        raise RuntimePackagingError("Controller wheelhouse lock is missing or unsafe")
    try:
        expected = _wheelhouse_tool().lock_bytes(directory)
    except (ValueError, OSError, zipfile.BadZipFile) as exc:
        raise RuntimePackagingError(f"invalid Controller wheelhouse: {exc}") from exc
    if lock.read_bytes() != expected:
        raise RuntimePackagingError("Controller wheelhouse lock mismatch")
    allowed = {"requirements.lock"} | {p.name for p in directory.glob("*.whl")}
    if {p.name for p in directory.iterdir()} != allowed:
        raise RuntimePackagingError("unexpected Controller wheelhouse content")
    return {
        "lock_sha256": hashlib.sha256(expected).hexdigest(),
        "wheel_count": len(allowed) - 1,
    }


def _build_wheel_runtime(repo_root: Path, output_dir: Path, wheelhouse: Path,
                         node_requirement: str, python_requirement: str,
                         artifact: Path, revision: str) -> dict[str, object]:
    identity = _wheelhouse_identity(wheelhouse)
    manager = output_dir / "manager"
    manager.mkdir()
    shutil.copytree(wheelhouse, manager / "wheelhouse")
    shutil.copyfile(repo_root / "controller" / "utilities" / "install" / "control-station-wheelhouse.py", manager / "prepare-venv.py")
    trace = _trace_device_selector(repo_root, artifact, revision)
    _copy_device_selector_catalog(
        Path(str(trace["canonical_root"])), trace["files"], manager / MANAGER_CATALOG_DIR
    )
    # Launcher stays outside site-packages so installed Catalog paths are explicit.
    launcher = _manager_entrypoint()
    (manager / "run-manager.py").write_text(launcher, encoding="utf-8")
    platform_name, architecture = host_target()
    manifest = _runtime_manifest(
        node_requirement=node_requirement, python_requirement=python_requirement,
        pyyaml_version="",
    )
    manifest["schema_version"] = WHEEL_RUNTIME_SCHEMA_VERSION
    manifest["packaging"]["manager"] = "offline-wheelhouse-venv"
    manifest["processes"]["manager"].update({
        "entrypoint": "manager/run-manager.py",
        "installer": "manager/prepare-venv.py",
        "wheelhouse": "manager/wheelhouse",
        "target": {"platform": platform_name, "architecture": architecture,
                   "python_abi": sys.implementation.cache_tag},
        **identity,
    })
    records, notices = _wheelhouse_tool().wheel_license_inventory(wheelhouse)
    license_root = manager / "THIRD_PARTY_LICENSES"
    license_root.mkdir()
    for name, content in notices.items():
        target = license_root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    asset_notices = (repo_root / "controller" / "packaging" / "common" / ASSET_NOTICES).read_bytes()
    if hashlib.sha256(asset_notices).hexdigest() != ASSET_NOTICES_SHA256:
        raise RuntimePackagingError("bundled Swagger/ReDoc asset notices are missing or modified")
    (license_root / ASSET_NOTICES).write_bytes(asset_notices)
    manifest["third_party"] = records
    return manifest


def _validate_wheel_runtime(runtime_dir: Path, manifest: Mapping[str, object],
                            manager: Mapping[str, object]) -> None:
    if manager.get("entrypoint") != "manager/run-manager.py" or manager.get("installer") != "manager/prepare-venv.py":
        raise RuntimePackagingError("Controller wheel runtime entrypoint is invalid")
    if manager.get("wheelhouse") != "manager/wheelhouse":
        raise RuntimePackagingError("Controller wheelhouse path is invalid")
    target = _require_mapping(manager.get("target"), "manager.target")
    if target.get("platform") not in {"linux", "macos", "windows"} or target.get("architecture") not in {"x86_64", "arm64"}:
        raise RuntimePackagingError("Controller wheel target is invalid")
    if target["platform"] == "windows" and target["architecture"] != "x86_64":
        raise RuntimePackagingError("Windows ARM64 is not a supported Controller target")
    if not isinstance(target.get("python_abi"), str) or not target["python_abi"].startswith("cpython-"):
        raise RuntimePackagingError("Controller wheel Python ABI is invalid")
    root = runtime_dir / "manager"
    if (root / "manager.pyz").exists():
        raise RuntimePackagingError("wheel runtime must not carry a parallel Manager zipapp")
    for name in ("run-manager.py", "prepare-venv.py"):
        if not (root / name).is_file():
            raise RuntimePackagingError(f"Controller wheel runtime missing {name}")
    identity = _wheelhouse_identity(root / "wheelhouse")
    if any(manager.get(key) != value for key, value in identity.items()):
        raise RuntimePackagingError("Controller wheel runtime identity mismatch")
    records, notices = _wheelhouse_tool().wheel_license_inventory(root / "wheelhouse")
    if manifest.get("third_party") != records:
        raise RuntimePackagingError("Controller wheel license inventory mismatch")
    license_root = root / "THIRD_PARTY_LICENSES"
    actual = {p.relative_to(license_root).as_posix() for p in license_root.rglob("*") if p.is_file()}
    if (actual != set(notices) | {ASSET_NOTICES}
            or any((license_root / path).read_bytes() != data for path, data in notices.items())
            or hashlib.sha256((license_root / ASSET_NOTICES).read_bytes()).hexdigest() != ASSET_NOTICES_SHA256):
        raise RuntimePackagingError("Controller wheel license payload mismatch")


def build_runtime(*, repo_root: Path, standalone_console: Path, output_dir: Path,
                  wheelhouse: Path, catalog_artifact: Path, catalog_revision: str) -> Path:
    """Build the sole new product format. Qualification is external CI evidence."""
    if wheelhouse is None:
        raise RuntimePackagingError("new Control Station release requires a wheelhouse")
    return _build_runtime(repo_root=repo_root, standalone_console=standalone_console,
                          output_dir=output_dir, catalog_artifact=catalog_artifact,
                          catalog_revision=catalog_revision, wheelhouse=wheelhouse)


def build_legacy_fixture(*, repo_root: Path, standalone_console: Path, output_dir: Path,
                         catalog_artifact: Path, catalog_revision: str) -> Path:
    """Test-only historical zipapp fixture; never reachable from Publisher CLI."""
    return _build_runtime(repo_root=repo_root, standalone_console=standalone_console,
                          output_dir=output_dir, catalog_artifact=catalog_artifact,
                          catalog_revision=catalog_revision, wheelhouse=None)


def _build_runtime(*, repo_root: Path, standalone_console: Path, output_dir: Path,
                   catalog_artifact: Path, catalog_revision: str,
                   wheelhouse: Path | None) -> Path:
    repo_root = repo_root.resolve()
    standalone_console = standalone_console.resolve()
    output_dir = output_dir.resolve()
    if output_dir.exists():
        raise RuntimePackagingError(f"refusing to overwrite runtime output: {output_dir}")

    _validate_standalone_console(standalone_console)
    node_requirement, python_requirement = _runtime_versions(repo_root)

    # The Product build consumes an independent, already verified Catalog
    # artifact. Producing one is the separate Engineering Publisher step.
    if catalog_artifact is None or not catalog_revision:
        raise RuntimePackagingError("Product build requires --catalog-artifact and --catalog-revision")
    catalog_artifact = catalog_artifact.resolve()
    output_dir.mkdir(parents=True)
    try:
        shutil.copytree(standalone_console, output_dir / "console")
        if wheelhouse is not None:
            manifest = _build_wheel_runtime(repo_root, output_dir, wheelhouse.resolve(),
                                            node_requirement, python_requirement, catalog_artifact, catalog_revision)
        else:
            pyyaml_version, license_text = _build_manager_zipapp(
                repo_root, output_dir / "manager" / "manager.pyz", catalog_artifact, catalog_revision
            )
            license_dir = output_dir / "manager" / "THIRD_PARTY_LICENSES"
            license_dir.mkdir(parents=True, exist_ok=True)
            (license_dir / "PyYAML.txt").write_text(license_text, encoding="utf-8")
            manifest = _runtime_manifest(
                node_requirement=node_requirement,
                python_requirement=python_requirement,
                pyyaml_version=pyyaml_version,
            )
        (output_dir / "control-station-runtime.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        validate_runtime(output_dir)
    except Exception:
        shutil.rmtree(output_dir, ignore_errors=True)
        raise
    return output_dir


def _require_mapping(value: object, field: str) -> Mapping[str, object]:
    if not isinstance(value, dict):
        raise RuntimePackagingError(f"{field} must be an object")
    return value


def validate_runtime(runtime_dir: Path) -> dict[str, object]:
    runtime_dir = runtime_dir.resolve()
    if not runtime_dir.is_dir():
        raise RuntimePackagingError(f"runtime directory does not exist: {runtime_dir}")
    manifest = _read_json(runtime_dir / "control-station-runtime.json")
    if manifest.get("schema_version") not in {RUNTIME_SCHEMA_VERSION, WHEEL_RUNTIME_SCHEMA_VERSION}:
        raise RuntimePackagingError(
            f"unsupported Control Station runtime schema: {manifest.get('schema_version')!r}"
        )
    if manifest.get("role") != ROLE:
        raise RuntimePackagingError("runtime manifest must identify role='control-station'")

    processes = _require_mapping(manifest.get("processes"), "processes")
    if set(processes) != {"console", "manager"}:
        raise RuntimePackagingError("runtime manifest must define exactly console and manager")
    console = _require_mapping(processes["console"], "processes.console")
    manager = _require_mapping(processes["manager"], "processes.manager")
    if console.get("runtime") != "node" or console.get("entrypoint") != "console/server.js":
        raise RuntimePackagingError("Console runtime contract is invalid")
    if manager.get("runtime") != "python":
        raise RuntimePackagingError("Manager runtime contract is invalid")

    _validate_standalone_console(runtime_dir / "console")
    if manifest.get("schema_version") == WHEEL_RUNTIME_SCHEMA_VERSION:
        _validate_wheel_runtime(runtime_dir, manifest, manager)
    else:
        if manager.get("entrypoint") != "manager/manager.pyz":
            raise RuntimePackagingError("Manager zipapp entrypoint is invalid")
        manager_app = runtime_dir / "manager" / "manager.pyz"
        if not manager_app.is_file() or manager_app.stat().st_size <= 0:
            raise RuntimePackagingError("Manager runtime is missing manager/manager.pyz")
        try:
            with zipfile.ZipFile(manager_app, "r") as archive:
                names = set(archive.namelist())
                entrypoint = archive.read("__main__.py").decode("utf-8") if "__main__.py" in names else ""
        except zipfile.BadZipFile as exc:
            raise RuntimePackagingError("Manager runtime is not a valid Python zipapp") from exc
        required_manager_files = {
            "__main__.py",
            "plasma_manager/server.py",
            "plasma_manager/bootstrap_server.py",
            "plasma_manager/programming.py",
            "plasma_opf/bundle_v3.py",
            "yaml/__init__.py",
        }
        if not required_manager_files <= names:
            raise RuntimePackagingError("Manager zipapp is missing required modules")
        if "from plasma_manager.bootstrap_server import legacy_fixture_main as main" not in entrypoint:
            raise RuntimePackagingError("Manager zipapp entrypoint does not expose Bootstrap routes")

    catalog = runtime_dir / "manager" / MANAGER_CATALOG_DIR
    if not (catalog / PRODUCT_CATALOG_FILE).is_file() or not (catalog / PRODUCT_CATALOG_REVISION_FILE).is_file():
        raise RuntimePackagingError("Manager Product Catalog seed is missing")
    if any(p.is_file() and p.relative_to(catalog).as_posix() not in (PRODUCT_CATALOG_FILE, PRODUCT_CATALOG_REVISION_FILE)
           and not p.relative_to(catalog).as_posix().startswith(ROUTES_RELATIVE + "/") for p in catalog.rglob("*")):
        raise RuntimePackagingError("engineering files in Manager Product Catalog payload")

    if manifest.get("schema_version") == RUNTIME_SCHEMA_VERSION:
        third_party = _require_mapping(manifest.get("third_party"), "third_party")
        pyyaml = _require_mapping(third_party.get("PyYAML"), "third_party.PyYAML")
        license_path = pyyaml.get("license")
        if license_path != "manager/THIRD_PARTY_LICENSES/PyYAML.txt":
            raise RuntimePackagingError("PyYAML license path is invalid")
        if not (runtime_dir / str(license_path)).is_file():
            raise RuntimePackagingError("PyYAML license text is missing from runtime payload")

    for item in runtime_dir.rglob("*"):
        relative = item.relative_to(runtime_dir)
        parts = {part.casefold() for part in relative.parts}
        forbidden = parts & FORBIDDEN_RUNTIME_SEGMENTS
        if forbidden:
            raise RuntimePackagingError(
                f"runtime payload contains source/development segment {sorted(forbidden)[0]!r}: "
                f"{relative.as_posix()}"
            )
        basename = item.name.casefold()
        if basename in FORBIDDEN_RUNTIME_BASENAMES or basename.startswith(".env."):
            raise RuntimePackagingError(
                f"runtime payload contains prohibited source/config file: {relative.as_posix()}"
            )
        if item.is_symlink():
            raise RuntimePackagingError(f"runtime payload symlinks are not allowed: {relative.as_posix()}")

    return manifest


def host_target() -> tuple[str, str]:
    system = platform.system()
    platform_name = {"Darwin": "macos", "Linux": "linux", "Windows": "windows"}.get(system)
    if platform_name is None:
        raise RuntimePackagingError(f"unsupported Control Station host OS: {system}")
    machine = platform.machine().strip().lower()
    architecture = {
        "amd64": "x86_64",
        "x86_64": "x86_64",
        "x64": "x86_64",
        "aarch64": "arm64",
        "arm64": "arm64",
    }.get(machine)
    if architecture is None:
        raise RuntimePackagingError(f"unsupported Control Station host architecture: {machine}")
    if platform_name == "windows" and architecture != "x86_64":
        raise RuntimePackagingError("Windows ARM64 is not a supported v1 Control Station target")
    return platform_name, architecture


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build and validate Plasma Control Station runtime payloads")
    subparsers = parser.add_subparsers(dest="command", required=True)

    build_parser = subparsers.add_parser("build")
    build_parser.add_argument("--standalone-console", required=True, type=Path)
    build_parser.add_argument("--output-dir", required=True, type=Path)
    build_parser.add_argument("--repo-root", type=Path, default=REPO_ROOT)
    build_parser.add_argument("--wheelhouse", type=Path, required=True,
                              help="verified platform-specific Controller wheelhouse")
    build_parser.add_argument("--catalog-artifact", type=Path, required=True,
                              help="verified Product Catalog artifact from publish-catalog or the trusted cache")
    build_parser.add_argument("--catalog-revision", required=True)
    publish_parser = subparsers.add_parser("publish-catalog")
    publish_parser.add_argument("--repo-root", type=Path, default=REPO_ROOT)
    publish_parser.add_argument("--output", type=Path, required=True)
    publish_parser.add_argument("--qualification-trace", type=Path)

    validate_parser = subparsers.add_parser("validate")
    validate_parser.add_argument("runtime_dir", type=Path)

    subparsers.add_parser("host-target")

    args = parser.parse_args(argv)
    try:
        if args.command == "build":
            runtime = build_runtime(
                repo_root=args.repo_root,
                standalone_console=args.standalone_console,
                output_dir=args.output_dir,
                catalog_artifact=args.catalog_artifact, catalog_revision=args.catalog_revision,
                wheelhouse=args.wheelhouse,
            )
            print(runtime)
            return 0
        if args.command == "publish-catalog":
            revision = publish_catalog(args.repo_root, args.output, args.qualification_trace)
            print(json.dumps({"revision_sha256": revision}))
            return 0
        if args.command == "validate":
            print(json.dumps(validate_runtime(args.runtime_dir), indent=2, sort_keys=True))
            return 0
        if args.command == "host-target":
            platform_name, architecture = host_target()
            print(json.dumps({"platform": platform_name, "architecture": architecture}, sort_keys=True))
            return 0
    except (RuntimePackagingError, OSError) as exc:
        print(f"control-station-runtime: {exc}", file=sys.stderr)
        return 2
    raise AssertionError(f"unhandled command: {args.command}")


if __name__ == "__main__":
    raise SystemExit(main())
