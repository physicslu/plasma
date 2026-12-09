"""Source-locked, metadata-only MPC5746C L1 admissions (no PLASMA backend)."""

import hashlib
import re

from plasma_web.device_catalog import DeviceCatalog, DeviceCatalogIntegrityError
from catalog.qualification.route_evidence_admission import AdmittedRouteCandidateRegistry, RouteEvidence


IDENTITY_URL = "https://www.nxp.com/products/MPC574xB-C-G?tab=Package_Quality_Tab"
CODE_FLASH_GUIDE = "https://www.nxp.com/docs/en/data-sheet/MPC5746C.pdf"
ROUTE_URL = "https://www.pemicro.com/downloads/flash_algorithm/FlashAlgorithms_Internal_FREESCALE_QORIVVAP.cfm"
PROVIDER_ID = "pemicro-progppcnexus-qorivva-jtag-research"
IDENTITY_SHA256 = "fb09abdb190065d181ca0e7f6a9126debc2370fb6eadbf64941af4c2227fc1f4"
ROUTE_SHA256 = "599829de9798cf468f9e457e7a5a9e47e0b4c1dd6b5f5e6dcc935d8891bc28b2"
CODE_FLASH_GUIDE_SHA256 = "0113e4b297b64208ff1d78976206840bd96186204072dfad595c8cfddef2559c"
COHORT_SHA256 = "e663821e963bac083f4729df70f14b2b32d847ed84695cc73d2236fc1f49d187"
SOURCE_TYPE = "official_nxp_exact_material_and_reviewed_pemicro_cflash"
# Tool publisher's version is retained exactly, including its marker if present.
_ALGORITHMS = {
    "MPC5746C": ('NXP_MPC5746C_1x32x736k_CFlash.pcp', '1.06', 2560),
}


def admitted_nxp_mpc5746c_programming_routes(catalog: DeviceCatalog) -> AdmittedRouteCandidateRegistry:
    rows = sorted(
        (r for r in catalog.records if (r.vendor, r.family) == ("NXP", "MPC5746C")),
        key=lambda row: row.identifier,
    )
    if not rows:
        return AdmittedRouteCandidateRegistry(catalog, ())
    if len(rows) != 34 or len({row.identifier for row in rows}) != 34:
        raise DeviceCatalogIntegrityError("MPC5746C admission: exact 34-row cohort drifted")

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
            or row.package not in {"HLQFP176", "LBGA100", "LBGA256"}
            or row.pin_count != re.search(r"[0-9]+$", row.package)[0]
            or row.flash_size != f"{algorithm[2]} KiB"
            or not re.match(r"^SPC?5746C[A-Z0-9]+$", row.identifier)
        ):
            raise DeviceCatalogIntegrityError("MPC5746C admission: identity or route drift: " + row.identifier)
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
                f"NXP datasheet Table 2 {CODE_FLASH_GUIDE} SHA256 {CODE_FLASH_GUIDE_SHA256}. "
                "Device nominal on-chip Flash 3072 KiB, tool lists a 2944 KiB aggregate; neither is the ordinary code-bank size. L1 evidence excludes Data Flash, HSM and protected Flash; not an OpenOCD mapping or a PLASMA Job."
            ),
        ))
    if hashlib.sha256("\n".join(exact_identity).encode()).hexdigest() != COHORT_SHA256:
        raise DeviceCatalogIntegrityError("MPC5746C admission: reviewed identity custody digest drift")
    return AdmittedRouteCandidateRegistry(catalog, tuple(reviewed))
