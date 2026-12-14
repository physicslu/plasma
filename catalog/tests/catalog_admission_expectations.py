"""Test-only aggregate expectations from the canonical sources and accepted Git ledger."""
import json
from collections import Counter
from functools import lru_cache

from plasma_web.device_catalog import default_catalog_manifest_path, get_default_device_catalog

def manifest_count(vendor=None):
    sources = json.loads(default_catalog_manifest_path().read_text(encoding="utf-8"))["sources"]
    return sum(s["row_count"] for s in sources if vendor is None or s["manufacturer"] == vendor)


def mapped_count(vendor=None):
    return sum(r.mapping_status == "mapped" for r in get_default_device_catalog().records
               if vendor is None or r.vendor == vendor)


@lru_cache(maxsize=1)
def accepted_results():
    from catalog.catalog_engineering_repository import _read_accepted_results

    return _read_accepted_results(default_catalog_manifest_path(), get_default_device_catalog())


@lru_cache(maxsize=1)
def _accepted_counts():
    accepted = accepted_results()
    return Counter(
        (row.vendor, row.mapping_status == "mapped",
         accepted[(row.vendor.casefold(), row.identifier.casefold())][4]["catalog_level"])
        for row in get_default_device_catalog().records
    )


def accepted_level_counts(vendor=None, *, mapped=None):
    """Independent live level expectations from the accepted Git ledger."""
    levels = {str(level): 0 for level in range(4)}
    for (owner, is_mapped, level), count in _accepted_counts().items():
        if (vendor is None or owner == vendor) and (mapped is None or is_mapped == mapped):
            levels[str(level)] += count
    return levels


def accepted_l2_count(vendor=None, *, mapped=None):
    return accepted_level_counts(vendor, mapped=mapped)["2"]


def nxp_l1_count():
    counts = accepted_level_counts("NXP")
    return sum(counts[str(level)] for level in (1, 2, 3))


# Independent expected set from frozen L1 identity/driver inventory.
def nxp_lpc111x_initial_l2_keys():
    root = default_catalog_manifest_path().resolve().parents[3]
    packet = json.loads((root / 'data/device-catalog/research/nxp-lpc111x-81-l1-source-review-v1.json').read_text())
    held = {'LPC1110FD20,529', 'LPC1110FD20Y', 'LPC1112FHI33/102,5'}
    return {r['icpn'] for r in packet['rows'] if r['icpn'] not in held
            and not any(i.startswith('0x000') for i in r['part_ids'])}


def copy_verified_selector_fixture(target):
    """Read-only admission tests share the Product fixture, never its mutable DB.

    The existing Product test helper validates the revision and publishes only
    once per process (or consumes the exact-input CI component). Each test
    class still receives its own fresh SQLite file. Publication transaction
    tests continue to call the Engineering Publisher independently.
    """
    from pathlib import Path
    from shutil import copyfile
    from software.python.tests.product_catalog_fixture import product_catalog_artifact
    from plasma_web.catalog_sqlite_repository import CatalogSqliteShadowRepository

    target = Path(target)
    artifact, revision = product_catalog_artifact()
    if target.exists():
        raise FileExistsError(target)
    copyfile(artifact, target)
    CatalogSqliteShadowRepository(target).read_product_snapshot(expected_revision=revision)
    return revision


def nxp_lpc111x_l2_keys():
    return nxp_lpc111x_initial_l2_keys() | {
        "LPC1110FD20,529", "LPC1110FD20Y", "LPC1112FHI33/102,5",
    }
