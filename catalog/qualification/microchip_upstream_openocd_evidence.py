"""Read-only upstream OpenOCD source evidence, separate from Production CFG binding.

No Target CFG in this projection authorizes a runtime, Flash operation, Job,
Catalog level, or Production mapping. The source-pinned data is limited to
already admitted manufacturer exact identities. Absence means NOT ATTESTED,
not proof that an upstream file does not exist.
"""
from __future__ import annotations

from plasma_web.device_catalog import DeviceCatalogIntegrityError, DeviceCatalogRecord
from catalog.qualification.microchip_phase1_admission_guard import (
    PIC32_DRIVER_BLOB, PIC32_PINNED_COMMIT, PIC32_SOURCE_INDEX_BLOB,
)
from catalog.qualification.microchip_pic32mx_route_evidence import PIC32MX_BASE_DEVID
from catalog.qualification.microchip_phase1_admission_guard import SAM_AT91SAMD_DRIVER_BLOB
from catalog.qualification.microchip_sam_at91samd_route_evidence import SAM_AT91SAMD_BASE_DEVSEL

OPENOCD_VERSION = "0.12.0"
# Exact upstream OpenOCD v0.12.0 Git blobs, not installed runtime evidence.
PIC32_TARGET = ("tcl/target/pic32mx.cfg", "df68e807aeb504ab8b23b547803405df586b3928")
PIC32_DRIVER = ("src/flash/nor/pic32mx.c", PIC32_DRIVER_BLOB)
SAML1X_TARGET = ("tcl/target/atsaml1x.cfg", "5a1b8f8a2bc8f99a718e826aa699ab88cc449522")
SAM_AT91SAMD_TARGET = ("tcl/target/at91samdXX.cfg", "5132109ba8d7b570f951d957855aa935250e2835")
SAM_AT91SAMD_DRIVER = ("src/flash/nor/at91samd.c", SAM_AT91SAMD_DRIVER_BLOB)


def microchip_upstream_openocd_evidence(row: DeviceCatalogRecord) -> dict | None:
    """Explicit source-pinned facts only; no heuristic suffix/family Flash support."""
    if row.vendor != "Microchip":
        return None
    if not (row.production_admitted and row.identifier_kind == "manufacturer_part_number"
            and row.mapping_status == "no_mapping" and not row.target_config
            and row.base_device and row.icpn):
        raise DeviceCatalogIntegrityError("Microchip upstream evidence requires unbound exact Product identity")

    ref = row.source_reference or ""
    if row.family == "PIC32MX":
        devid = PIC32MX_BASE_DEVID.get(row.base_device)
        if not (devid and row.icpn.startswith("PIC32MX")
                and f"partNumber={row.icpn}" in ref
                and f"basePartNumber={row.base_device}" in ref
                and f"expected_devid={devid}" in ref
                and f"git_blob={PIC32_SOURCE_INDEX_BLOB}" in ref
                and f"driver_blob={PIC32_DRIVER_BLOB}" in ref
                and f"source_commit={PIC32_PINNED_COMMIT}" in ref
                and row.verification_status ==
                "verified_microchip_mcp_exact_ordering_and_pinned_openocd_devid"):
            raise DeviceCatalogIntegrityError("PIC32MX official identity / upstream DEVID source pin mismatch")
        target, flash, device_id = PIC32_TARGET, PIC32_DRIVER, devid
    elif row.family == "SAML1X":
        # The upstream SWD target script exists, but declares NO flash bank;
        # the programming-route L1 evidence is a separate Microchip datasheet.
        if not (row.base_device.startswith(("ATSAML10", "ATSAML11"))
                and f"partNumber={row.icpn}" in ref
                and f"basePartNumber={row.base_device}" in ref
                and "DS60001513G" in ref
                and row.verification_status ==
                "verified_microchip_mcp_exact_ordering_and_pdf_applicability"):
            raise DeviceCatalogIntegrityError("SAM L1x upstream CFG / official source pin mismatch")
        target, flash, device_id = SAML1X_TARGET, None, None
    elif row.family in ("SAMC", "SAMD", "SAMR"):
        entry = SAM_AT91SAMD_BASE_DEVSEL.get(row.base_device)
        if not (entry and row.icpn.startswith("ATSAM")
                and f"partNumber={row.icpn}" in ref
                and f"basePartNumber={row.base_device}" in ref
                and f"driver_table={entry[0]}" in ref
                and f"driver_part={entry[1]}" in ref
                and f"expected_devsel={entry[2]}" in ref
                and "evidence_grade=EXACT_TABLE" in ref
                and f"git_blob={PIC32_SOURCE_INDEX_BLOB}" in ref
                and f"driver_blob={SAM_AT91SAMD_DRIVER_BLOB}" in ref
                and f"source_commit={PIC32_PINNED_COMMIT}" in ref
                and row.verification_status ==
                "verified_microchip_mcp_exact_ordering_and_pinned_driver_part_devsel"):
            raise DeviceCatalogIntegrityError("SAM C/D/R official identity / upstream DEVSEL source pin mismatch")
        target, flash, device_id = SAM_AT91SAMD_TARGET, SAM_AT91SAMD_DRIVER, entry[2]
    else:
        return None

    return {
        "status": "PINNED_UPSTREAM_SOURCE",
        "scope": "source_only_non_executable",
        "distribution": "upstream-openocd",
        "source_version": OPENOCD_VERSION,
        "source_commit": PIC32_PINNED_COMMIT,
        "target_cfg": {"path": target[0], "git_blob": target[1]},
        "flash_driver": {"path": flash[0], "git_blob": flash[1]} if flash else None,
        "device_id": {"kind": "DEVID" if row.family == "PIC32MX" else "DID_DEVSEL",
                          "value": device_id, "source": "pinned_flash_driver_table"} if device_id else None,
        "base_device": row.base_device,
        "production_binding_authorized": False,
        "executable": False,
        "physical_programming_qualified": False,
    }
