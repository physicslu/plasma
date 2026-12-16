"""MCX N exact ROM ISP evidence must remain non-executable and fail closed."""
from collections import Counter
from dataclasses import replace

import pytest

from catalog_admission_expectations import frozen_route_catalog
from plasma_web.device_catalog import DeviceCatalog, DeviceCatalogIntegrityError, get_default_device_catalog
from catalog.qualification.nxp_mcxn_route_evidence import (
    WORKFLOW_SHA256, WORKFLOW_URL, admitted_nxp_mcxn_official_programming_routes,
)
from software.python.tests.product_catalog_fixture import product_qualification


def test_reviewed_mcxn_cohort_exposes_only_l1_routes():
    cat = frozen_route_catalog("../research/nxp-mcx-196-commercial-v5.csv")
    routes = admitted_nxp_mcxn_official_programming_routes(cat)

    rows = [r for r in cat.records if r.vendor == "NXP" and r.identifier.startswith("MCXN")]
    assert Counter(r.identifier[4:6] for r in rows) == {
        "23": 6, "24": 3, "52": 4, "53": 6, "54": 6, "94": 6,
    }
    for row in rows:
        route = routes.lookup(row)
        assert route["route_kind"] == "OFFICIAL_PATH"
        assert route["route_source_url"] == WORKFLOW_URL
        assert route["route_source_sha256"] == WORKFLOW_SHA256
        assert route["applicability"] == "VERIFIED_FAMILY"
        assert "ROM ISP over UART" in route["applicability_source"]
        assert route["executable"] is False
        q = product_qualification("NXP", row.identifier)
        assert q["catalog_level"] == 1 and q["state"] == "CANDIDATE"
        assert q["selector_visible"] is True
        assert q["job_selectable"] is q["execution_authorized"] is q["hardware_runtime_ready"] is False
    assert routes.lookup(cat.resolve("NXP", "MCXA185VLH")) is None
    assert routes.lookup(get_default_device_catalog().resolve("NXP", "K32L2A31VLH1A")) is None


def test_route_evidence_fails_closed_on_missing_order_or_spoofed_identity():
    entries = list(frozen_route_catalog("../research/nxp-mcx-196-commercial-v5.csv").records)
    i = next(i for i, r in enumerate(entries) if r.identifier == "MCXN236VKLT" and r.vendor == "NXP")
    with pytest.raises(DeviceCatalogIntegrityError, match="cohort drifted"):
        admitted_nxp_mcxn_official_programming_routes(DeviceCatalog(entries[:i] + entries[i+1:], status="production"))
    for change in (
        {"source_reference": "unreviewed page"}, {"mapping_status": "mapped"},
        {"source_authority": "https://example.invalid/MCXN236VKLT"}, {"base_device": "MCXN236"},
    ):
        tampered = entries.copy()
        tampered[i] = replace(tampered[i], **change)
        with pytest.raises(DeviceCatalogIntegrityError, match="invalid exact identity"):
            admitted_nxp_mcxn_official_programming_routes(DeviceCatalog(tampered, status="production"))
