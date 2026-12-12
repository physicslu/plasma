"""Source-backed L1 routes for the existing Canonical NXP MCX N cohort."""
from __future__ import annotations

import hashlib
import re

from plasma_web.device_catalog import DeviceCatalog, DeviceCatalogIntegrityError
from catalog.qualification.route_evidence_admission import AdmittedRouteCandidateRegistry, RouteEvidence


VERSION = "26.09"
WORKFLOW_URL = "https://mcuxpresso.nxp.com/secure/26.09/06_processor_specific_workflow.html"
WORKFLOW_SHA256 = "a1f2b53d9ae7829ef4995754d9980ff25352dc16c2de0acbf8595fe9e63a359a"
PROCESSORS_URL = "https://mcuxpresso.nxp.com/secure/26.09/release_notes.html"
PROCESSORS_SHA256 = "56144fb88f4dbb8641b95b603e8b1edf9666b10742cad26891f62f2fe5949ed4"
COHORT_SHA256 = "d32e2f086ddaa901767d066a90ba655d5feab2e6d1e73527d855fc87af3afcb3"
_IDENTITY_SHA = re.compile(r"manufacturer HTML SHA256 ([0-9a-f]{64});")
_FAMILY = re.compile(r"MCXN(23|24|52|53|54|94)\dV(?:DF|KL|PB)T")


def qualification_rows(catalog: DeviceCatalog):
    rows = [r for r in catalog.records if r.vendor == "NXP" and r.family == "MCX"
            and r.identifier.startswith("MCXN")]
    if not rows:
        return ()
    names = sorted(r.identifier for r in rows)
    if len(names) != 31 or hashlib.sha256("\n".join(names).encode()).hexdigest() != COHORT_SHA256:
        raise DeviceCatalogIntegrityError("MCX N admission: reviewed 31-order cohort drifted")
    return tuple(rows)


def qualification_evidence(catalog: DeviceCatalog) -> tuple[RouteEvidence, ...]:
    chosen = []
    for row in qualification_rows(catalog):
        family = _FAMILY.fullmatch(row.identifier)
        source = row.source_reference or ""
        identity_sha = _IDENTITY_SHA.search(source)
        if (family is None or row.base_device != row.identifier or row.mapping_status != "no_mapping"
                or row.target_config or row.source_type != "official_nxp_independent_exact_part_html_replay"
                or row.source_authority != f"https://www.nxp.com/part/{row.identifier}"
                or f"page /part/{row.identifier};" not in source or identity_sha is None):
            raise DeviceCatalogIntegrityError("MCX N admission: invalid exact identity " + row.identifier)
        chosen.append(RouteEvidence(
            manufacturer="NXP", exact_icpn=row.identifier, base_device=row.base_device,
            identity_source=row.source_authority, identity_sha256=identity_sha.group(1),
            base_device_source=source, provider_id="nxp-mcuxpresso-sec-official-isp-programming-research",
            provider_version=VERSION, provider_source_commit="", route_kind="OFFICIAL_PATH",
            route_source_path=WORKFLOW_URL, route_source_blob="", route_source_sha256=WORKFLOW_SHA256,
            applicability="VERIFIED_FAMILY", applicability_source=(
                f"NXP SEC {VERSION} supported processors {PROCESSORS_URL} sha256={PROCESSORS_SHA256}; "
                f"MCXN{family.group(1)}x exact order-to-family mapping; ordinary internal application Flash "
                "using ROM ISP over UART. Candidate only; no protected or configuration Flash, "
                "fuses, external Flash, execution or PLASMA runtime qualification."
            ),
        ))
    return tuple(chosen)


def admitted_nxp_mcxn_official_programming_routes(catalog: DeviceCatalog) -> AdmittedRouteCandidateRegistry:
    return AdmittedRouteCandidateRegistry(catalog, qualification_evidence(catalog))
