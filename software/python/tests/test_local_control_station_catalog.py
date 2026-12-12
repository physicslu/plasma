"""Release-content acceptance using the general CI job's verified Catalog."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest
from product_catalog_fixture import product_catalog_artifact


ROOT = Path(__file__).resolve().parents[3]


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
