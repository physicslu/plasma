"""Source-locked, metadata-only S12XE L1 admissions (no PLASMA backend)."""

import hashlib
import re

from plasma_web.device_catalog import DeviceCatalog, DeviceCatalogIntegrityError
from catalog.qualification.route_evidence_admission import AdmittedRouteCandidateRegistry, RouteEvidence


IDENTITY_URL = "https://www.nxp.com/products/S12XE?tab=Package_Quality_Tab"
PFLASH_MANUAL = "https://www.nxp.com/docs/en/data-sheet/MC9S12XEP100RMV1.pdf"
ROUTE_URL = "https://www.pemicro.com/downloads/flash_algorithm/FlashAlgorithms_Internal_FREESCALE_12P.cfm"
PROVIDER_ID = "pemicro-prog12z-bdm-research"
IDENTITY_SHA256 = "dc6ace6183c037805c1e974c5f6b788fc9ce77d267307bd54b5fba4c6e3a4a5c"
ROUTE_SHA256 = "41aa6416fffaacefdfda2dd190b4dbc85922fe890e1af86d83017d3b9301e45e"
PFLASH_MANUAL_SHA256 = "db6a225079be78de35a4d68b078eac5fe75eb21159e756f4ce61d9bc7ebcfde4"
COHORT_SHA256 = "df28ecfd8538c4590a3cfe037f64987e976d6d5899b7b6b68eb011f415f9c68e"
SOURCE_TYPE = "official_nxp_exact_material_and_reviewed_pemicro_pflash"
# Tool publisher's version is retained exactly, including its marker if present.
_ALGORITHMS = {
    '9S12XEA128': ('Freescale_9S12XEA128_1x16x64k_128k_Linear_Pflash.12p', '1.07*', 128),
    '9S12XEG128': ('Freescale_9S12XEG128_1x16x64k_128k_Linear_Pflash.12p', '1.07*', 128),
    '9S12XEG256': ('Freescale_9S12XEG256_1x16x128k_256k_Linear_Pflash.12p', '1.08*', 256),
    '9S12XEG384': ('Freescale_9S12XEG384_1x16x192k_384k_Linear_Pflash.12p', '1.11*', 384),
    '9S12XEP100': ('Freescale_9S12XEP100_1x16x512k_1024k_Linear_Pflash.12p', '1.05*', 1024),
    '9S12XEP768': ('Freescale_9S12XEP768_1x16x384k_768k_Linear_Pflash.12p', '1.05*', 768),
    '9S12XEQ384': ('Freescale_9S12XEQ384_1x16x192k_384k_Linear_Pflash.12p', '1.11*', 384),
    '9S12XEQ512': ('Freescale_9S12XEQ512_1x16x256k_512k_Linear_Pflash.12p', '1.07*', 512),
    '9S12XES384': ('Freescale_9S12XES384_1x16x192k_384k_Linear_Pflash.12p', '1.11*', 384),
    '9S12XET256': ('Freescale_9S12XET256_1x16x128k_256k_Linear_Pflash.12p', '1.08*', 256),
    '9S12XET512': ('Freescale_9S12XET512_1x16x256k_512k_Linear_Pflash.12p', '1.07*', 512),
}


def admitted_nxp_s12xe_programming_routes(catalog: DeviceCatalog) -> AdmittedRouteCandidateRegistry:
    rows = sorted(
        (r for r in catalog.records if (r.vendor, r.family) == ("NXP", "S12XE")),
        key=lambda row: row.identifier,
    )
    if not rows:
        return AdmittedRouteCandidateRegistry(catalog, ())
    if len(rows) != 286 or len({row.identifier for row in rows}) != 286:
        raise DeviceCatalogIntegrityError("S12XE admission: exact 286-row cohort drifted")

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
            or not re.match(r"^(?:MC9S|S9)" + re.escape(base.removeprefix("9S")), row.identifier)
        ):
            raise DeviceCatalogIntegrityError("S12XE admission: identity or route drift: " + row.identifier)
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
                f"NXP Tables 1-4/1-5 {PFLASH_MANUAL} SHA256 {PFLASH_MANUAL_SHA256}. "
                "Not an OpenOCD mapping; excludes EEPROM, external Flash and protected regions."
            ),
        ))
    if hashlib.sha256("\n".join(exact_identity).encode()).hexdigest() != COHORT_SHA256:
        raise DeviceCatalogIntegrityError("S12XE admission: reviewed identity custody digest drift")
    return AdmittedRouteCandidateRegistry(catalog, tuple(reviewed))
