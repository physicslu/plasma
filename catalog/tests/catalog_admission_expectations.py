"""Test-only expected aggregate counts from independently admitted source descriptors.

Frozen L0/L2/L3 and family-specific expectations remain explicit in their tests.
An additive L1 admission changes the population, not the protected qualifications.
"""
import json
import os

from plasma_web.device_catalog import default_catalog_manifest_path, get_default_device_catalog

EXACT_SCOPE_SEEN = set()
EXACT_SCOPE_EXECUTED = set()


def qualification_rows(rows):
    """Run exact assertions on the verified CTD delta; keep aggregate guards intact.

    The CI runner supplies this only after its prepared plan and accepted-base
    evidence pass. Direct test runs have no scope and check every row.
    """
    scope = os.environ.get("CTD_EXACT_QUALIFICATION_SCOPE")
    if scope is None:
        return rows
    keys = {(vendor.casefold(), identifier.casefold())
            for vendor, identifier in json.loads(scope)}
    rows = list(rows)
    EXACT_SCOPE_SEEN.update((row.vendor.casefold(), row.identifier.casefold()) for row in rows)
    selected = [row for row in rows if (row.vendor.casefold(), row.identifier.casefold()) in keys]
    EXACT_SCOPE_EXECUTED.update((row.vendor.casefold(), row.identifier.casefold()) for row in selected)
    return selected


def manifest_count(vendor=None):
    sources = json.loads(default_catalog_manifest_path().read_text(encoding="utf-8"))["sources"]
    return sum(s["row_count"] for s in sources if vendor is None or s["manufacturer"] == vendor)


def mapped_count(vendor=None):
    return sum(r.mapping_status == "mapped" for r in get_default_device_catalog().records
               if vendor is None or r.vendor == vendor)


def nxp_l1_count():
    return manifest_count("NXP") - 101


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
