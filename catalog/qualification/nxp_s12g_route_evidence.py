"""Source-locked, metadata-only S12G L1 admissions (no PLASMA backend)."""

import hashlib
import re

from plasma_web.device_catalog import DeviceCatalog, DeviceCatalogIntegrityError
from catalog.qualification.route_evidence_admission import AdmittedRouteCandidateRegistry, RouteEvidence


IDENTITY_URL = "https://www.nxp.com/products/S12G?tab=Package_Quality_Tab"
PFLASH_MANUAL = "https://www.nxp.com/docs/en/data-sheet/MC9S12GRMV1.pdf"
ROUTE_URL = "https://www.pemicro.com/downloads/flash_algorithm/FlashAlgorithms_Internal_FREESCALE_12P.cfm"
PROVIDER_ID = "pemicro-prog12z-bdm-research"
IDENTITY_SHA256 = "7b251fec1ed6cf2f11de17836bd692632a734013c545b281af5f74e7af51db9c"
ROUTE_SHA256 = "41aa6416fffaacefdfda2dd190b4dbc85922fe890e1af86d83017d3b9301e45e"
PFLASH_MANUAL_SHA256 = "30cae329074b424a0acf5583be7dbb1a92d439c9f6341d8d660ad32568b0fa33"
COHORT_SHA256 = "b16c41b40a86af048cd04e7baf618b4a155946cb8989dbda99659fdacf1826c9"
SOURCE_TYPE = "official_nxp_exact_material_and_reviewed_pemicro_pflash"
# Tool publisher's version is retained exactly, including its marker if present.
_ALGORITHMS = {
    '9S12G128': ('Freescale_9S12G128_1x16x64k_128k_Linear_Pflash.12p', '1.00*', 128),
    '9S12G192': ('Freescale_9S12G192_1x16x96k_192k_Linear_Pflash.12p', '1.01*', 192),
    '9S12G240': ('Freescale_9S12G240_1x16x120k_240k_Linear_Pflash.12p', '1.01*', 240),
    '9S12G48': ('Freescale_9S12G48_1x16x24k_48k_Linear_Pflash.12p', '1.00*', 48),
    '9S12G64': ('Freescale_9S12G64_1x16x32k_64k_Linear_Pflash.12p', '1.00*', 64),
    '9S12G96': ('Freescale_9S12G96_1x16x48k_96k_Linear_Pflash.12p', '1.00*', 96),
    '9S12GA128': ('Freescale_9S12GA128_1x16x64k_128k_Linear_Pflash.12p', '1.00*', 128),
    '9S12GA192': ('Freescale_9S12GA192_1x16x96k_192k_Linear_Pflash.12p', '1.01*', 192),
    '9S12GA240': ('Freescale_9S12GA240_1x16x120k_240k_Linear_Pflash.12p', '1.01*', 240),
    '9S12GA48': ('Freescale_9S12GA48_1x16x24k_48k_Linear_Pflash.12p', '1.00*', 48),
    '9S12GA64': ('Freescale_9S12GA64_1x16x32k_64k_Linear_Pflash.12p', '1.00*', 64),
    '9S12GN16': ('Freescale_9S12GN16_1x16x8k_16k_Linear_Pflash.12p', '1.01*', 16),
    '9S12GN32': ('Freescale_9S12GN32_1x16x16k_32k_Linear_Pflash.12p', '1.00*', 32),
    '9S12GN48': ('Freescale_9S12GN48_1x16x24k_48k_Linear_Pflash.12p', '1.00*', 48),
    '9S12GNA16': ('Freescale_9S12GNA16_1x16x8k_16k_Linear_Pflash.12p', '1.01*', 16),
    '9S12GNA32': ('Freescale_9S12GNA32_1x16x16k_32k_Linear_Pflash.12p', '1.00*', 32),
}


def admitted_nxp_s12g_programming_routes(catalog: DeviceCatalog) -> AdmittedRouteCandidateRegistry:
    rows = sorted(
        (r for r in catalog.records if (r.vendor, r.family) == ("NXP", "S12G")),
        key=lambda row: row.identifier,
    )
    if not rows:
        return AdmittedRouteCandidateRegistry(catalog, ())
    if len(rows) != 159 or len({row.identifier for row in rows}) != 159:
        raise DeviceCatalogIntegrityError("S12G admission: exact 159-row cohort drifted")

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
            or row.flash_size != f"{algorithm[2]} KiB"
            or not re.match(r"^(?:MC|S)" + re.escape(base) + r"(?=[A-Z])", row.identifier)
        ):
            raise DeviceCatalogIntegrityError("S12G admission: identity or route drift: " + row.identifier)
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
                f"NXP Table 1-1 {PFLASH_MANUAL} SHA256 {PFLASH_MANUAL_SHA256}. "
                "Not an OpenOCD mapping; excludes EEPROM, external Flash and protected regions."
            ),
        ))
    if hashlib.sha256("\n".join(exact_identity).encode()).hexdigest() != COHORT_SHA256:
        raise DeviceCatalogIntegrityError("S12G admission: reviewed identity custody digest drift")
    return AdmittedRouteCandidateRegistry(catalog, tuple(reviewed))
