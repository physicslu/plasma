from __future__ import annotations
from product_catalog_fixture import product_catalog_artifact, product_catalog_inputs

import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[3]
RUNTIME_SCRIPT = ROOT / "controller" / "packaging" / "tools" / "control-station-runtime.py"
RELEASE_SCRIPT = ROOT / "controller" / "packaging" / "tools" / "control-station-release.py"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


runtime = _load(RUNTIME_SCRIPT, "control_station_runtime_test")
release = _load(RELEASE_SCRIPT, "control_station_release_test")


def _standalone(tmp_path: Path) -> Path:
    root = tmp_path / "standalone"
    modules = root / "node_modules" / "vinext"
    modules.mkdir(parents=True)
    (root / "server.js").write_text("console.log('standalone');\n", encoding="utf-8")
    (root / "package.json").write_text('{"private":true,"type":"module"}\n', encoding="utf-8")
    (modules / "package.json").write_text('{"name":"vinext"}\n', encoding="utf-8")
    return root


def test_control_station_release_accepts_validated_console_runtime_node_modules(tmp_path: Path) -> None:
    runtime_dir = tmp_path / "runtime"
    runtime.build_legacy_fixture(**product_catalog_inputs(),
        repo_root=ROOT,
        standalone_console=_standalone(tmp_path),
        output_dir=runtime_dir,
    )

    artifact = release.build_control_station_release(
        repo_root=ROOT,
        runtime_dir=runtime_dir,
        output_dir=tmp_path / "releases",
        platform_name="linux",
        architecture="x86_64",
        legacy_fixture=True,
        git_sha="a" * 40,
        build_timestamp="2026-08-30T00:00:00Z",
    )

    assert artifact.is_file()
    assert Path(str(artifact) + ".sha256").is_file()


def test_control_station_release_rejects_node_modules_outside_console(tmp_path: Path) -> None:
    runtime_dir = tmp_path / "runtime"
    runtime.build_legacy_fixture(**product_catalog_inputs(),
        repo_root=ROOT,
        standalone_console=_standalone(tmp_path),
        output_dir=runtime_dir,
    )
    bad = runtime_dir / "manager" / "node_modules"
    bad.mkdir()
    (bad / "unexpected.js").write_text("bad\n", encoding="utf-8")

    with pytest.raises(release.ControlStationReleaseError, match="only allowed under console/node_modules"):
        release.build_control_station_release(
            repo_root=ROOT,
            runtime_dir=runtime_dir,
            output_dir=tmp_path / "releases",
            platform_name="linux",
            architecture="x86_64",
            legacy_fixture=True,
            git_sha="a" * 40,
            build_timestamp="2026-08-30T00:00:00Z",
        )


@pytest.mark.skipif(sys.platform != "linux", reason="local Control Station installer is Linux-only")
def test_local_control_station_release_catalog_contains_only_product_data(tmp_path: Path) -> None:
    """Exercise the release routes with the Catalog the existing CI Publisher already verified."""
    from plasma_web.catalog_sqlite_repository import CatalogSqliteShadowRepository

    artifact, revision = product_catalog_artifact()
    shutil.copyfile(artifact, tmp_path / "product.sqlite3")
    (tmp_path / "product-revision.json").write_text(json.dumps({"revision_sha256": revision}))
    # This is the same archive function used by the local installer. The
    # packaging test is not a second source-qualification entry point.
    installer = ROOT / "utilities/plasmactl/backends/plasmactl-local-control-station"
    block = installer.read_text().split("export_release_programming_routes() {", 1)[1]
    function = "export_release_programming_routes() {" + block.split("\nexport_release_catalog() {", 1)[0]
    subprocess.run(
        ["bash", "-c", f'set -euo pipefail\nrepo_root="$1"\n{function}\nexport_release_programming_routes "$2"',
         "export-release-routes", str(ROOT), str(tmp_path)], check=True, timeout=60,
    )
    snapshot = CatalogSqliteShadowRepository(tmp_path / "product.sqlite3").read_product_snapshot(expected_revision=revision)
    assert snapshot.size
    assert {entry.name for entry in tmp_path.iterdir()} == {"product.sqlite3", "product-revision.json", "data"}
    assert {entry.name for entry in (tmp_path / "data").iterdir()} == {"opf"}
    assert {entry.name for entry in (tmp_path / "data" / "opf").iterdir()} == {"programming-routes"}
    assert (tmp_path / "data" / "opf" / "programming-routes").is_dir()
