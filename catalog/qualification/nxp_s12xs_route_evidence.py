"""Source-locked, metadata-only S12XS L1 admissions (no PLASMA backend)."""

import hashlib
import re

from plasma_web.device_catalog import DeviceCatalog, DeviceCatalogIntegrityError
from catalog.qualification.route_evidence_admission import AdmittedRouteCandidateRegistry, RouteEvidence


IDENTITY_URL = "https://www.nxp.com/products/S12XS?tab=Package_Quality_Tab"
PFLASH_MANUAL = "https://www.nxp.com/docs/en/data-sheet/MC9S12XS256RMV1.pdf"
ROUTE_URL = "https://www.pemicro.com/downloads/flash_algorithm/FlashAlgorithms_Internal_FREESCALE_12P.cfm"
PROVIDER_ID = "pemicro-prog12z-bdm-research"
IDENTITY_SHA256 = "d1ff36a2815857d261278eb92f257dcd53e41f45f1c425243cbb43ed4897dd4d"
ROUTE_SHA256 = "41aa6416fffaacefdfda2dd190b4dbc85922fe890e1af86d83017d3b9301e45e"
PFLASH_MANUAL_SHA256 = "c300b2784e37e62420bba966ba2105a7c3192d224cd8a8860a5e6011eab5f740"
COHORT_SHA256 = "d8a57919be13455fb2ad17776ecba587e62ce8a102074226f8ffd16a92849ca7"
SOURCE_TYPE = "official_nxp_exact_material_and_reviewed_pemicro_pflash"
# Tool publisher's version is retained exactly, including its marker if present.
_ALGORITHMS = {
    '9S12XS128': ('Freescale_9S12XS128_1x16x64k_128k_Linear_Pflash.12p', '1.08*', 128),
    '9S12XS256': ('Freescale_9S12XS256_1x16x128k_256k_Linear_Pflash.12p', '1.07*', 256),
    '9S12XS64': ('Freescale_9S12XS64_1x16x32k_64k_Linear_Pflash.12p', '1.03*', 64),
}


def admitted_nxp_s12xs_programming_routes(catalog: DeviceCatalog) -> AdmittedRouteCandidateRegistry:
    rows = sorted(
        (r for r in catalog.records if (r.vendor, r.family) == ("NXP", "S12XS")),
        key=lambda row: row.identifier,
    )
    if not rows:
        return AdmittedRouteCandidateRegistry(catalog, ())
    if len(rows) != 50 or len({row.identifier for row in rows}) != 50:
        raise DeviceCatalogIntegrityError("S12XS admission: exact 50-row cohort drifted")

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
            or point not in source or PFLASH_MANUAL not in source
            or row.package not in {"LQFP64", "HQFP80", "LQFP112"}
            or row.pin_count != re.search(r"\d+$", row.package)[0]
            or row.flash_size != f"{algorithm[2]} KiB"
            or not re.match(r"^(?:MC|S)" + re.escape(base) + r"(?=[A-Z])", row.identifier)
        ):
            raise DeviceCatalogIntegrityError("S12XS admission: identity or route drift: " + row.identifier)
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
                f"PEmicro official PROG12Z / BDM: {algorithm[0]} {algorithm[1]}; "
                f"{algorithm[2]} KiB normal on-chip P-Flash of {base}; "
                f"NXP Chapters 18–20 {PFLASH_MANUAL} SHA256 {PFLASH_MANUAL_SHA256}. "
                "Not an OpenOCD mapping; excludes Data Flash, EEPROM, external Flash and protected regions."
            ),
        ))
    if hashlib.sha256("\n".join(exact_identity).encode()).hexdigest() != COHORT_SHA256:
        raise DeviceCatalogIntegrityError("S12XS admission: reviewed identity custody digest drift")
    return AdmittedRouteCandidateRegistry(catalog, tuple(reviewed))
