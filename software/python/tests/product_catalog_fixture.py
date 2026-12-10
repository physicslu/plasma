"""Product tests consume a verified Product Catalog artifact, never research.

CI restores (or explicitly publishes) the artifact and exports
``PLASMA_PRODUCT_CATALOG_DIR`` holding ``product.sqlite3`` and
``product-revision.json``. A developer run without it invokes the existing
Engineering Publisher CLI once per process, as a separate program; no research
module is imported into the Product test process.
"""
from __future__ import annotations

import functools
import json
import os
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

from plasma_web.catalog_sqlite_repository import CatalogSqliteShadowRepository

PRODUCT_CATALOG_DIR_ENV = "PLASMA_PRODUCT_CATALOG_DIR"
_REPO = Path(__file__).resolve().parents[3]


@functools.lru_cache(maxsize=1)
def product_catalog_artifact() -> tuple[Path, str]:
    supplied = os.environ.get(PRODUCT_CATALOG_DIR_ENV)
    if supplied:
        root = Path(supplied)
        artifact = root / "product.sqlite3"
        revision = json.loads((root / "product-revision.json").read_text(encoding="utf-8"))["revision_sha256"]
    else:
        root = Path(tempfile.mkdtemp(prefix="plasma-product-catalog-"))
        artifact = root / "product.sqlite3"
        completed = subprocess.run(
            [sys.executable, str(_REPO / "controller/packaging/tools/control-station-runtime.py"),
             "publish-catalog", "--output", str(artifact)],
            cwd=_REPO, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False,
        )
        if completed.returncode:
            raise RuntimeError(f"Engineering Publisher failed:\n{completed.stderr[-4000:]}")
        revision = json.loads(completed.stdout.strip().splitlines()[-1])["revision_sha256"]
    # The artifact is verified before any Product test trusts it.
    CatalogSqliteShadowRepository(artifact).read_product_snapshot(expected_revision=revision)
    return artifact, revision


def seed_product_catalog(target: Path, *, actor: str = "product-test") -> str:
    """Install the verified artifact as a fresh Controller Product database."""
    artifact, revision = product_catalog_artifact()
    return CatalogSqliteShadowRepository(Path(target)).seed_product_snapshot(
        artifact, expected_revision=revision, actor=actor)


@functools.lru_cache(maxsize=1)
def product_snapshot():
    artifact, revision = product_catalog_artifact()
    return CatalogSqliteShadowRepository(artifact).read_product_snapshot(expected_revision=revision)


def product_qualification(vendor: str, identifier: str) -> dict:
    return product_snapshot().qualifications[(vendor.casefold(), identifier.casefold())]


def product_level_counts() -> dict[str, int]:
    counts = Counter(str(q["catalog_level"]) for q in product_snapshot().qualifications.values())
    return {str(level): counts.get(str(level), 0) for level in range(4)}


def product_catalog_inputs() -> dict:
    """Keyword arguments for a Product build that consumes the verified artifact."""
    artifact, revision = product_catalog_artifact()
    return {"catalog_artifact": artifact, "catalog_revision": revision}
