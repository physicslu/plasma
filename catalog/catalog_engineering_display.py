"""Existing source-evidence display resolution; engineering Publisher/source tests only."""
from __future__ import annotations

import re
from dataclasses import replace
from typing import Any

from catalog.research.ic_support import ICSupportIntegrityError, get_default_ic_support_resolver
from catalog.research.manufacturer_device_basic import get_default_manufacturer_device_basic_resolver
from catalog.qualification.backend_candidate_registry import get_default_backend_candidate_registry
from catalog.qualification.backend_source_reference import backend_source_reference, default_pinned_upstream
from catalog.qualification.microchip_upstream_openocd_evidence import microchip_upstream_openocd_evidence
from catalog.qualification.nxp_manufacturer_device_evidence import get_default_nxp_manufacturer_device_evidence
from catalog.qualification.openocd_provider_registry import get_default_openocd_provider_registry


_MICROCHIP_IDENTITY_ORDER = re.compile(
    r"\A(ATSAML(10|11)(D|E)(14|15|16)A)-([AMUY])([UFZ])(T?)(KPH)?\Z"
)
_MICROCHIP_IDENTITY_PACKAGES = {"A":"TQFP","M":"VQFN","U":"WLCSP","Y":"SSOP"}
_MICROCHIP_IDENTITY_FLASH_KB = {"14":16,"15":32,"16":64}
_MICROCHIP_IDENTITY_PDF_SHA = (
    "ee9c04451141173b787374388ddf9b607a5a569415ae85d9b5715237fd1cbb9e"
)


def _microchip_ic_information(
    record: Any, qualification: dict[str, Any],
) -> dict[str, Any] | None:
    """Read-only manufacturer information; canonical Qualification owns Level."""
    if record.vendor != "Microchip":
        return None
    if record.family == "PIC32MX":
        ref = record.source_reference or ""
        if (not record.production_admitted
            or record.mapping_status != "no_mapping" or record.target_config
            or not record.base_device or not record.identifier.startswith("PIC32MX")
            or record.source_authority != "Microchip Technology official"
            or record.verification_status !=
                "verified_microchip_mcp_exact_ordering_and_pinned_openocd_devid"
            or f"partNumber={record.icpn}" not in ref
            or f"basePartNumber={record.base_device}" not in ref
            or "original_response_sha256=" not in ref
            or "expected_devid=" not in ref
            or qualification["catalog_level"] != 1
            or qualification["state"] != "CANDIDATE"
            or qualification["job_selectable"]
            or qualification["execution_authorized"]):
            raise ValueError("Microchip PIC32MX exact identity/route evidence boundary changed")
        return {
            "status": "manufacturer_exact_material_identity_route_candidate",
            "manufacturer": "Microchip", "icpn": record.icpn,
            "identity_state": "IDENTIFIED", "information_complete": False,
            "catalog_level": qualification["catalog_level"],
            "catalog_level_state": qualification["catalog_level_state"],
            "programming_state": qualification["state"],
            "compatibility_state": "NOT_TESTED",
            "ram_size": None, "core_model": None,
            "working_vdd_v": None, "io_supply_v": None, "vdda_v": None,
            "field_states": {
                "manufacturer": "VERIFIED", "icpn": "VERIFIED",
                "base_device": "VERIFIED", "package": "UNKNOWN",
                "pin_count": "UNKNOWN", "flash": "UNKNOWN",
                "ram": "UNKNOWN", "temperature": "UNKNOWN",
                "core_model": "UNKNOWN", "working_vdd": "UNKNOWN",
                "io_supply": "UNKNOWN", "vdda": "UNKNOWN",
                "core_architecture": "UNKNOWN",
            },
            "source": {
                "authority": "Microchip Technology official",
                "exact_mcp_material_source": ref,
                "provider_route_evidence": "OpenOCD v0.12.0 pinned driver DEVID",
                "official_pdf_grammar_not_exact_material_list": False,
            },
            "software_supported": False,
            "programming_provider": None,
            "supported_operations": [],
            "verified_configurations": [],
            "programming_profile_authority": False,
            "hardware_runtime_ready": False,
        }
    if record.family in ("SAMC", "SAMD", "SAMR"):
        ref = record.source_reference or ""
        if (not record.production_admitted
            or record.mapping_status != "no_mapping" or record.target_config
            or not record.base_device or not record.identifier.startswith("ATSAM")
            or record.source_authority != "Microchip Technology official"
            or record.verification_status !=
                "verified_microchip_mcp_exact_ordering_and_pinned_driver_part_devsel"
            or f"partNumber={record.icpn}" not in ref
            or f"basePartNumber={record.base_device}" not in ref
            or "original_response_sha256=" not in ref
            or "expected_devsel=" not in ref
            or "evidence_grade=EXACT_TABLE" not in ref
            or qualification["catalog_level"] != 1
            or qualification["state"] != "CANDIDATE"
            or qualification["job_selectable"]
            or qualification["execution_authorized"]):
            raise ValueError("Microchip SAM C/D/R exact identity/route evidence boundary changed")
        return {
            "status": "manufacturer_exact_material_identity_route_candidate",
            "manufacturer": "Microchip", "icpn": record.icpn,
            "identity_state": "IDENTIFIED", "information_complete": False,
            "catalog_level": qualification["catalog_level"],
            "catalog_level_state": qualification["catalog_level_state"],
            "programming_state": qualification["state"],
            "compatibility_state": "NOT_TESTED",
            "ram_size": None, "core_model": None,
            "working_vdd_v": None, "io_supply_v": None, "vdda_v": None,
            "field_states": {
                "manufacturer": "VERIFIED", "icpn": "VERIFIED",
                "base_device": "VERIFIED", "package": "UNKNOWN",
                "pin_count": "UNKNOWN", "flash": "UNKNOWN",
                "ram": "UNKNOWN", "temperature": "UNKNOWN",
                "core_model": "UNKNOWN", "working_vdd": "UNKNOWN",
                "io_supply": "UNKNOWN", "vdda": "UNKNOWN",
                "core_architecture": "UNKNOWN",
            },
            "source": {
                "authority": "Microchip Technology official",
                "exact_mcp_material_source": ref,
                "provider_route_evidence": "OpenOCD v0.12.0 pinned at91samd driver DID DEVSEL (EXACT_TABLE)",
                "official_pdf_grammar_not_exact_material_list": False,
            },
            "software_supported": False,
            "programming_provider": None,
            "supported_operations": [],
            "verified_configurations": [],
            "programming_profile_authority": False,
            "hardware_runtime_ready": False,
        }
    match = _MICROCHIP_IDENTITY_ORDER.fullmatch(record.icpn or "")
    if match is None or record.family != "SAML1X" or not record.production_admitted:
        raise ValueError("unknown Microchip exact SKU in admitted Product Catalog")
    base, series, group, density, package_code, grade, _carrier, kph = match.groups()
    package = _MICROCHIP_IDENTITY_PACKAGES[package_code]
    pin_count = 24 if group == "D" else 32
    high = 85 if grade == "U" else 125
    ram = 16 if density == "16" else (8 if series == "11" or density == "15" else 4)
    restrictions = (
        (group == "D" and package not in ("VQFN", "SSOP"))
        or (group == "E" and package not in ("VQFN", "TQFP", "WLCSP"))
        or (grade == "Z" and package not in ("VQFN", "TQFP"))
        or (bool(kph) and (series != "11" or package not in ("VQFN", "TQFP")))
    )
    if (restrictions or record.base_device != base
        or record.subfamily != "SAML" + series
        or record.package != package or record.pin_count != str(pin_count)
        or record.flash_size != f"{_MICROCHIP_IDENTITY_FLASH_KB[density]} KB"
        or record.temperature_grade != f"-40..{high} C"
        or record.mapping_status != "no_mapping" or record.target_config
        or record.verification_status != "verified_microchip_mcp_exact_ordering_and_pdf_applicability"
        or "original_response_sha256=" not in (record.source_reference or "")
        or _MICROCHIP_IDENTITY_PDF_SHA not in (record.source_reference or "")
        or f"partNumber={record.icpn}" not in (record.source_reference or "")
        or f"basePartNumber={base}" not in (record.source_reference or "")):
        raise ValueError("Microchip original evidence applicability drift")
    return {
        "status":"manufacturer_exact_material_partial_information",
        "manufacturer":"Microchip","icpn":record.icpn,
        "identity_state":"IDENTIFIED",
        "information_complete":False,
        "catalog_level": qualification["catalog_level"],
        "catalog_level_state": qualification["catalog_level_state"],
        "programming_state": qualification["state"],
        "compatibility_state":"NOT_TESTED",
        "ram_size":f"{ram} KB",
        "core_model":"Arm Cortex-M23",
        "working_vdd_v":None,"io_supply_v":None,"vdda_v":None,
        "field_states":{
            "manufacturer":"VERIFIED","icpn":"VERIFIED","base_device":"VERIFIED",
            "package":"VERIFIED","pin_count":"VERIFIED","flash":"VERIFIED",
            "ram":"VERIFIED","temperature":"VERIFIED","core_model":"VERIFIED",
            "working_vdd":"PARTIAL","io_supply":"UNKNOWN","vdda":"UNKNOWN",
            "core_architecture":"UNKNOWN",
        },
        "source":{
            "authority":"Microchip Technology official",
            "exact_mcp_material_source":record.source_reference,
            "pdf_revision":"DS60001513G",
            "pdf_original_sha256":_MICROCHIP_IDENTITY_PDF_SHA,
            "pdf_printed_pages":[14,16],
            "official_pdf_grammar_not_exact_material_list":True,
        },
        "software_supported":False,
        "programming_provider":None,
        "supported_operations":[],
        "verified_configurations":[],
        "programming_profile_authority":False,
        "hardware_runtime_ready":False,
    }


def prepare_product_display(
    record: Any, qualification: dict[str, Any], *,
    canonical_record: Any = None, canonical_qualification: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Engineering-only resolution at artifact publication, never product search.

    A reviewed data-only update must not erase independently reviewed manufacturer
    facts for an unchanged exact identity. Do not reuse source-only route claims
    for a changed qualification, or attach any metadata to a different identity.
    """
    basic = None
    nxp = None
    microchip = None
    candidate = reference = upstream = selected = None
    providers = []
    if (qualification.get("catalog_level", 0) >= 1
            and qualification.get("data_only_publication") is True
            and canonical_record is not None
            and canonical_qualification is not None
            and not canonical_qualification.get("data_only_publication")
            and replace(record, catalog_revision_sha256=canonical_record.catalog_revision_sha256) == canonical_record):
        previous = canonical_qualification.get("product_display")
        if previous is None:
            previous = prepare_product_display(canonical_record, canonical_qualification)
        # These are manufacturer identity and electrical baseline facts, not
        # the Provider/operation approval for the newly published revision.
        independent = ("manufacturer_device_basic_profile",
                       "nxp_manufacturer_device_profile", "selected_profile")
        same_qualification = all(
            qualification.get(key) == canonical_qualification.get(key)
            for key in ("catalog_level", "state", "provider", "programming", "operations",
                        "ppu_ready", "socket_ready", "ppu_readiness_source")
        )
        if same_qualification:
            return previous
        return {key: (value if key in independent else [] if key == "backend_providers" else None)
                for key, value in previous.items()}
    if qualification.get("catalog_level", 0) >= 1 and not qualification.get("data_only_publication"):
        basic = get_default_manufacturer_device_basic_resolver().resolve_exact(
            record.identifier, manufacturer=record.vendor, family=record.family,
            series=record.subfamily, base_device=record.base_device, package=record.package,
            pin_count=record.pin_count, flash_size=record.flash_size, temperature_grade=record.temperature_grade)
        if record.vendor == "NXP" and record.family in {"MCX", "K32L2"}:
            nxp = get_default_nxp_manufacturer_device_evidence().resolve_exact(record)
        microchip = _microchip_ic_information(record, qualification)
        candidate = get_default_backend_candidate_registry().lookup(record)
        reference = backend_source_reference(record, candidate, default_pinned_upstream())
        provider_registry = get_default_openocd_provider_registry()
        providers = provider_registry.describe(record.vendor, record.identifier) if provider_registry is not None else []
        upstream = microchip_upstream_openocd_evidence(record)
        support = get_default_ic_support_resolver().resolve_exact(record.identifier)
        selected = support.to_selected_profile_payload() if support is not None else None
    return {"manufacturer_device_basic_profile": basic.to_payload() if basic is not None else None,
            "nxp_manufacturer_device_profile": nxp, "microchip_ic_information": microchip,
            "backend_candidate": candidate, "backend_source_reference": reference,
            "backend_providers": providers, "upstream_openocd_evidence": upstream,
            "selected_profile": selected}
