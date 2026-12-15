from collections import Counter
from dataclasses import replace

import pytest

from catalog.qualification.nxp_k32l2_route_evidence import (
    admitted_nxp_k32l2_programming_routes, qualification_rows,
)
from catalog.catalog_engineering_repository import _read_accepted_results
from catalog_admission_expectations import frozen_route_catalog
from plasma_web.device_catalog import (DeviceCatalog, DeviceCatalogIntegrityError,
                                       default_catalog_manifest_path, get_default_device_catalog)


def test_k32l2_exact_pflash_routes_are_candidates_only():
    catalog = get_default_device_catalog()
    frozen = frozen_route_catalog("../research/nxp-k32l2-16-commercial-v5.csv")
    candidates = admitted_nxp_k32l2_programming_routes(frozen)
    rows = qualification_rows(frozen)
    accepted = _read_accepted_results(default_catalog_manifest_path(), catalog)
    assert Counter(r.identifier[:8] for r in rows) == {
        "K32L2A31": 2, "K32L2A41": 2, "K32L2B11": 4, "K32L2B21": 4, "K32L2B31": 4,
    }
    route_hashes = set()
    for row in rows:
        route = candidates.lookup(row)
        assert route["route_kind"] == "OFFICIAL_PATH"
        assert route["applicability"] == "EXACT_ICPN"
        assert route["route_source_url"].endswith(f"/{row.identifier}/index.cfm")
        assert "Cyclone / SWD" in route["applicability_source"]
        assert "_pflash.arp" in route["applicability_source"]
        assert not route["executable"]
        assert not route["production_binding_authorized"]
        route_hashes.add(route["route_source_sha256"])
        q = accepted[("nxp", row.identifier.casefold())][4]
        assert q["catalog_level"] == 1
        assert q["selector_visible"]
        assert not q["job_selectable"]
        assert not q["execution_authorized"]
        assert not q["physical_programming_qualified"]
        assert row.mapping_status == "no_mapping"
    assert len(route_hashes) == 16
    assert candidates.lookup(catalog.resolve("NXP", "MCXE245VLH")) is None


def test_k32l2_frozen_routes_do_not_claim_a_new_order_in_the_live_family():
    rows = frozen_route_catalog("../research/nxp-k32l2-16-commercial-v5.csv").records
    reviewed = next(row for row in rows if row.identifier == "K32L2A31VLH1A")
    additional = replace(reviewed, identifier="K32L2A31VLH1A-UNREVIEWED")
    expanded = DeviceCatalog((*rows, additional), status="production")
    candidates = admitted_nxp_k32l2_programming_routes(expanded)
    assert candidates.lookup(reviewed) is not None
    assert candidates.lookup(additional) is None


def test_k32l2_altered_exact_identity_or_route_fails_closed():
    rows = list(frozen_route_catalog("../research/nxp-k32l2-16-commercial-v5.csv").records)
    i = next(i for i, r in enumerate(rows) if r.identifier == "K32L2A31VLH1A")
    for fields in ({"source_reference": "unreviewed exact page"}, {"flash_size": "512 kB"},
                   {"pin_count": "100"}, {"target_config": "tcl/target/klx.cfg"}):
        altered = rows.copy()
        altered[i] = replace(rows[i], **fields)
        with pytest.raises(DeviceCatalogIntegrityError, match="identity or route drift"):
            admitted_nxp_k32l2_programming_routes(DeviceCatalog(altered, status="production"))
    with pytest.raises(DeviceCatalogIntegrityError, match="reviewed exact cohort changed"):
        admitted_nxp_k32l2_programming_routes(DeviceCatalog(rows[:i] + rows[i+1:], status="production"))
