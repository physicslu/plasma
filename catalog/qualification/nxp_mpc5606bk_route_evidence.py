"""Source-locked, metadata-only MPC5606BK L1 admissions (no PLASMA backend)."""

import hashlib
import re

from plasma_web.device_catalog import DeviceCatalog, DeviceCatalogIntegrityError
from catalog.qualification.route_evidence_admission import AdmittedRouteCandidateRegistry, RouteEvidence


IDENTITY_URL = "https://www.nxp.com/products/MPC560xB?tab=Package_Quality_Tab"
CODE_FLASH_GUIDE = "https://www.nxp.com/docs/pcn_attachments/16234_MPC5606BRM_Rev2.pdf"
ROUTE_URL = "https://www.pemicro.com/downloads/flash_algorithm/FlashAlgorithms_Internal_FREESCALE_QORIVVAP.cfm"
PROVIDER_ID = "pemicro-progppcnexus-qorivva-jtag-research"
IDENTITY_SHA256 = "6ed00958066b1b9ae6f23e85b4498a172dacacd01301df909a701476601cb0a0"
ROUTE_SHA256 = "599829de9798cf468f9e457e7a5a9e47e0b4c1dd6b5f5e6dcc935d8891bc28b2"
CODE_FLASH_GUIDE_SHA256 = "dffcd22ddb63f5d556862c1be523bf82d5938adb78345aa2780b22aa053f341a"
COHORT_SHA256 = "2ee787d2bc6cefdb22a81bc57f3bc4ddfcb3336d87a0c5c15f0dd3006e4719a5"
SOURCE_TYPE = "official_nxp_exact_material_and_reviewed_pemicro_cflash"
# Tool publisher's version is retained exactly, including its marker if present.
_ALGORITHMS = {
    "MPC5606BK": ('NXP_MPC5606BK_1x32x256k_CFlash.pcp', '1.13', 1024),
}


def admitted_nxp_mpc5606bk_programming_routes(catalog: DeviceCatalog) -> AdmittedRouteCandidateRegistry:
    rows = sorted(
        (r for r in catalog.records if (r.vendor, r.family) == ("NXP", "MPC5606BK")),
        key=lambda row: row.identifier,
    )
    if not rows:
        return AdmittedRouteCandidateRegistry(catalog, ())
    if len(rows) != 18 or len({row.identifier for row in rows}) != 18:
        raise DeviceCatalogIntegrityError("MPC5606BK admission: exact 18-row cohort drifted")

    reviewed = []
    exact_identity = []
    material_numbers = set()
    for row in rows:
        source = row.source_reference or ""
        base = row.base_device or ""
        algorithm = _ALGORITHMS.get(base)
        material = re.search(r"Material/12NC ([0-9]{12}), Active;", source)
        point = "https://www.nxp.com/webapp/chemical-content/"
        if (
            algorithm is None or material is None or material[1] in material_numbers
            or row.mapping_status != "no_mapping" or row.target_config
            or row.source_type != SOURCE_TYPE or row.source_authority != IDENTITY_URL
            or f"manufacturer HTML SHA256 {IDENTITY_SHA256};" not in source
            or f"basePartNumber={base};" not in source
            or point not in source or CODE_FLASH_GUIDE not in source
            or row.package not in {"LQFP100", "LQFP144", "LQFP176"}
            or row.pin_count != row.package[4:]
            or row.flash_size != f"{algorithm[2]} KiB"
            or not re.match(r"^SPC5606BK[A-Z0-9]+$", row.identifier)
        ):
            raise DeviceCatalogIntegrityError("MPC5606BK admission: identity or route drift: " + row.identifier)
        material_numbers.add(material[1])
        exact_identity.append("|".join((row.identifier, base, row.package or "", row.flash_size, source)))
        reviewed.append(RouteEvidence(
            manufacturer="NXP", exact_icpn=row.identifier, base_device=base,
            identity_source=IDENTITY_URL, identity_sha256=IDENTITY_SHA256,
            base_device_source=source,
            provider_id=PROVIDER_ID, provider_version=algorithm[1],
            provider_source_commit="", route_kind="OFFICIAL_PATH",
            route_source_path=ROUTE_URL, route_source_blob="", route_source_sha256=ROUTE_SHA256,
            applicability="VERIFIED_BASE_DEVICE",
            applicability_source=(
                f"PEmicro official PROGPPCNEXUS / Qorivva JTAG: {algorithm[0]} {algorithm[1]}; "
                f"{algorithm[2]} KiB normal on-chip Code Flash of {base}; "
                f"NXP MPC5606BK Reference Manual Table 2-1 {CODE_FLASH_GUIDE} SHA256 {CODE_FLASH_GUIDE_SHA256}. "
                "Not an OpenOCD mapping; excludes Data Flash, EEPROM, external Flash, OTP, TestFlash, shadow and protected regions."
            ),
        ))
    if hashlib.sha256("\n".join(exact_identity).encode()).hexdigest() != COHORT_SHA256:
        raise DeviceCatalogIntegrityError("MPC5606BK admission: reviewed identity custody digest drift")
    return AdmittedRouteCandidateRegistry(catalog, tuple(reviewed))
