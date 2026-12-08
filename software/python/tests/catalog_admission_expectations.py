"""Test-only expected aggregate counts from independently admitted source descriptors.

Frozen L0/L2/L3 and family-specific expectations remain explicit in their tests.
An additive L1 admission changes the population, not the protected qualifications.
"""
import json

from plasma_web.device_catalog import default_catalog_manifest_path, get_default_device_catalog


def manifest_count(vendor=None):
    sources = json.loads(default_catalog_manifest_path().read_text(encoding="utf-8"))["sources"]
    return sum(s["row_count"] for s in sources if vendor is None or s["manufacturer"] == vendor)


def mapped_count(vendor=None):
    return sum(r.mapping_status == "mapped" for r in get_default_device_catalog().records
               if vendor is None or r.vendor == vendor)


def nxp_l1_count():
    return manifest_count("NXP") - 101
