"""OpenOCD v0.12.0 SAM C/D/R exact Base-Device DID DEVSEL candidate evidence.

69 source-locked base devices are copied from the pinned v0.12.0 at91samd.c
driver part tables, then independently cross-checked against Microchip
original MCP exact identity ordering records (666 commercial ICPNs:
SAMC 429, SAMD 208, SAMR 29). The canonical Product sources and their own
Git blob SHA256 are checked separately by DeviceCatalog.from_manifest.

Evidence grade is EXACT_TABLE: the pinned driver probe matches DSU DID
processor/family/series + DEVSEL against an explicit named part entry and
fails closed on unknown DID. Ten SAMD20/SAMD21 bases carry the datasheet
trailing-A variant letter in the driver table name that Microchip
basePartNumber omits (e.g. ATSAMD21G18 -> SAMD21G18A); the explicit
driver_part below records that alias, never a suffix guess.

No executable target binding, operations, L2 qualification, or Job admission.
"""
from __future__ import annotations

from functools import partial

from plasma_web.device_catalog import DeviceCatalog, DeviceCatalogIntegrityError
from catalog.qualification.microchip_phase1_admission_guard import (
    PIC32_SOURCE_INDEX_BLOB, PIC32_PINNED_COMMIT,
    SAM_AT91SAMD_DRIVER_BLOB, SAM_AT91SAMD_EXPECTED,
    admitted_microchip_phase1_count,
)
from catalog.qualification.route_evidence_admission import AdmittedRouteCandidateRegistry, RouteEvidence


DRIVER_PATH = "src/flash/nor/at91samd.c"
PINNED_VERSION = "0.12.0"
ORIGINAL_MCP_URI = "https://api.microchip.com/mcp/resources"
FAMILIES = ("SAMC", "SAMD", "SAMR")

# Explicit OpenOCD at91samd.c part-table entries:
# base_device -> (driver_table, driver_part, DID DEVSEL).
# No device-family prefix, suffix or package guesses. Static inclusion
# allows packaged runtimes without research files.
SAM_AT91SAMD_BASE_DEVSEL = {
    "ATSAMC20E15A": ("samc20_parts", "SAMC20E15A", "0x0D"),
    "ATSAMC20E16A": ("samc20_parts", "SAMC20E16A", "0x0C"),
    "ATSAMC20E17A": ("samc20_parts", "SAMC20E17A", "0x0B"),
    "ATSAMC20E18A": ("samc20_parts", "SAMC20E18A", "0x0A"),
    "ATSAMC20G15A": ("samc20_parts", "SAMC20G15A", "0x08"),
    "ATSAMC20G16A": ("samc20_parts", "SAMC20G16A", "0x07"),
    "ATSAMC20G17A": ("samc20_parts", "SAMC20G17A", "0x06"),
    "ATSAMC20G18A": ("samc20_parts", "SAMC20G18A", "0x05"),
    "ATSAMC20J15A": ("samc20_parts", "SAMC20J15A", "0x03"),
    "ATSAMC20J16A": ("samc20_parts", "SAMC20J16A", "0x02"),
    "ATSAMC20J17A": ("samc20_parts", "SAMC20J17A", "0x01"),
    "ATSAMC20J18A": ("samc20_parts", "SAMC20J18A", "0x00"),
    "ATSAMC20N17A": ("samc20_parts", "SAMC20N17A", "0x21"),
    "ATSAMC20N18A": ("samc20_parts", "SAMC20N18A", "0x20"),
    "ATSAMC21E15A": ("samc21_parts", "SAMC21E15A", "0x0D"),
    "ATSAMC21E16A": ("samc21_parts", "SAMC21E16A", "0x0C"),
    "ATSAMC21E17A": ("samc21_parts", "SAMC21E17A", "0x0B"),
    "ATSAMC21E18A": ("samc21_parts", "SAMC21E18A", "0x0A"),
    "ATSAMC21G15A": ("samc21_parts", "SAMC21G15A", "0x08"),
    "ATSAMC21G16A": ("samc21_parts", "SAMC21G16A", "0x07"),
    "ATSAMC21G17A": ("samc21_parts", "SAMC21G17A", "0x06"),
    "ATSAMC21G18A": ("samc21_parts", "SAMC21G18A", "0x05"),
    "ATSAMC21J15A": ("samc21_parts", "SAMC21J15A", "0x03"),
    "ATSAMC21J16A": ("samc21_parts", "SAMC21J16A", "0x02"),
    "ATSAMC21J17A": ("samc21_parts", "SAMC21J17A", "0x01"),
    "ATSAMC21J18A": ("samc21_parts", "SAMC21J18A", "0x00"),
    "ATSAMC21N17A": ("samc21_parts", "SAMC21N17A", "0x21"),
    "ATSAMC21N18A": ("samc21_parts", "SAMC21N18A", "0x20"),
    "ATSAMD20E14": ("samd20_parts", "SAMD20E14A", "0x0E"),
    "ATSAMD20E15": ("samd20_parts", "SAMD20E15A", "0x0D"),
    "ATSAMD20E16": ("samd20_parts", "SAMD20E16A", "0x0C"),
    "ATSAMD20G14": ("samd20_parts", "SAMD20G14A", "0x09"),
    "ATSAMD20G15": ("samd20_parts", "SAMD20G15A", "0x08"),
    "ATSAMD20G16": ("samd20_parts", "SAMD20G16A", "0x07"),
    "ATSAMD20J14": ("samd20_parts", "SAMD20J14A", "0x04"),
    "ATSAMD20J15": ("samd20_parts", "SAMD20J15A", "0x03"),
    "ATSAMD20J16": ("samd20_parts", "SAMD20J16A", "0x02"),
    "ATSAMD21E15B": ("samd21_parts", "SAMD21E15B", "0x27"),
    "ATSAMD21E15L": ("samd21_parts", "SAMD21E15L", "0x3F"),
    "ATSAMD21E16L": ("samd21_parts", "SAMD21E16L", "0x3E"),
    "ATSAMD21E17L": ("samd21_parts", "SAMD21E17L", "0x97"),
    "ATSAMD21G16L": ("samd21_parts", "SAMD21G16L", "0x57"),
    "ATSAMD21G17D": ("samd21_parts", "SAMD21G17D", "0x93"),
    "ATSAMD21G17L": ("samd21_parts", "SAMD21G17L", "0x96"),
    "ATSAMD21G18": ("samd21_parts", "SAMD21G18A", "0x05"),
    "ATSAMD21J17D": ("samd21_parts", "SAMD21J17D", "0x92"),
    "ATSAMDA1E14B": ("samd21_parts", "SAMDA1E14B", "0x6C"),
    "ATSAMDA1E15B": ("samd21_parts", "SAMDA1E15B", "0x6B"),
    "ATSAMDA1E16A": ("samd21_parts", "SAMDA1E16A", "0x2F"),
    "ATSAMDA1E16B": ("samd21_parts", "SAMDA1E16B", "0x6A"),
    "ATSAMDA1G14A": ("samd21_parts", "SAMDA1G14A", "0x2E"),
    "ATSAMDA1G14B": ("samd21_parts", "SAMDA1G14B", "0x69"),
    "ATSAMDA1G15A": ("samd21_parts", "SAMDA1G15A", "0x2D"),
    "ATSAMDA1G15B": ("samd21_parts", "SAMDA1G15B", "0x68"),
    "ATSAMDA1G16A": ("samd21_parts", "SAMDA1G16A", "0x2C"),
    "ATSAMDA1G16B": ("samd21_parts", "SAMDA1G16B", "0x67"),
    "ATSAMDA1J14B": ("samd21_parts", "SAMDA1J14B", "0x66"),
    "ATSAMDA1J15A": ("samd21_parts", "SAMDA1J15A", "0x2A"),
    "ATSAMDA1J15B": ("samd21_parts", "SAMDA1J15B", "0x65"),
    "ATSAMDA1J16A": ("samd21_parts", "SAMDA1J16A", "0x29"),
    "ATSAMDA1J16B": ("samd21_parts", "SAMDA1J16B", "0x64"),
    "ATSAMR21E16A": ("samd21_parts", "SAMR21E16A", "0x1E"),
    "ATSAMR21E17A": ("samd21_parts", "SAMR21E17A", "0x1D"),
    "ATSAMR21E18A": ("samd21_parts", "SAMR21E18A", "0x1C"),
    "ATSAMR21G16A": ("samd21_parts", "SAMR21G16A", "0x1B"),
    "ATSAMR21G17A": ("samd21_parts", "SAMR21G17A", "0x1A"),
    "ATSAMR21G18A": ("samd21_parts", "SAMR21G18A", "0x19"),
    "ATSAMR30E18A": ("saml21_parts", "SAMR30E18A", "0x1F"),
    "ATSAMR30G18A": ("saml21_parts", "SAMR30G18A", "0x1E"),
}


def admitted_sam_at91samd_openocd_devsel_routes(
    catalog: DeviceCatalog,
) -> AdmittedRouteCandidateRegistry:
    """Normalize only already-admitted official SAM C/D/R identities to L1."""
    _ = admitted_microchip_phase1_count(catalog)
    rows = [r for r in catalog.records
            if r.vendor == "Microchip" and r.family in FAMILIES]
    if not rows:
        return AdmittedRouteCandidateRegistry(catalog, ())
    if (len(rows) != SAM_AT91SAMD_EXPECTED or
            len(SAM_AT91SAMD_BASE_DEVSEL) != 69 or
            set(r.base_device for r in rows) != set(SAM_AT91SAMD_BASE_DEVSEL)):
        raise DeviceCatalogIntegrityError(
            "SAM C/D/R 666 exact ICPNs / 69 version-pinned DEVSELs inconsistent"
        )
    evidence = []
    for row in rows:
        ref = row.source_reference or ""
        base = row.base_device or ""
        entry = SAM_AT91SAMD_BASE_DEVSEL.get(base)
        marker = "original_response_sha256="
        if entry is None:
            raise DeviceCatalogIntegrityError(
                f"SAM at91samd route evidence/source mismatch: {row.identifier}"
            )
        table, part, devsel = entry
        if (marker not in ref
                or f"driver_table={table}" not in ref
                or f"driver_part={part}" not in ref
                or f"expected_devsel={devsel}" not in ref
                or "evidence_grade=EXACT_TABLE" not in ref
                or f"git_blob={PIC32_SOURCE_INDEX_BLOB}" not in ref
                or f"driver_blob={SAM_AT91SAMD_DRIVER_BLOB}" not in ref
                or f"source_commit={PIC32_PINNED_COMMIT}" not in ref):
            raise DeviceCatalogIntegrityError(
                f"SAM at91samd route evidence/source mismatch: {row.identifier}"
            )
        digest = ref.split(marker, 1)[1][:64]
        evidence.append(RouteEvidence(
            manufacturer="Microchip",
            exact_icpn=row.identifier,
            base_device=base,
            identity_source=ORIGINAL_MCP_URI,
            identity_sha256=digest,
            base_device_source=ref,
            provider_id="openocd-upstream-at91samd-driver-candidate",
            provider_version=PINNED_VERSION,
            provider_source_commit=PIC32_PINNED_COMMIT,
            route_kind="DRIVER",
            route_source_path=DRIVER_PATH,
            route_source_blob=SAM_AT91SAMD_DRIVER_BLOB,
            applicability_source=(
                f"OpenOCD {PINNED_VERSION} {DRIVER_PATH} "
                f"{table}[] explicit named DID DEVSEL {part}={devsel}; "
                f"locked driver blob {SAM_AT91SAMD_DRIVER_BLOB}; "
                f"evidence_grade=EXACT_TABLE"
            ),
            applicability="VERIFIED_BASE_DEVICE",
        ))
    return AdmittedRouteCandidateRegistry(catalog, tuple(evidence))


def qualification_source_bindings(catalog: DeviceCatalog):
    """Standalone source ownership for delta verification of this cohort."""
    yield (("catalog/qualification/microchip_sam_at91samd_route_evidence.py",
            "catalog/qualification/microchip_phase1_admission_guard.py",
            "catalog/qualification/microchip_upstream_openocd_evidence.py",
            "catalog/catalog_engineering_display.py",
            "catalog/qualification/programming_qualification.py"),
           lambda: frozenset((r.vendor, r.identifier) for r in catalog.records
                             if r.vendor == "Microchip" and r.family in FAMILIES),
           partial(admitted_sam_at91samd_openocd_devsel_routes, catalog), True)
