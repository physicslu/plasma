"""Device Selector (``GET /api/devices/search``) Catalog projection.

Catalog-only, read-only. Owned and hosted by Plasma Manager (OPF S0-S5,
PR-C2): the Console reaches it through its Manager BFF. The PPU Gateway never
imports this module at startup and never needs it to accept, run or report
Programming Jobs / Batches / Health; its transitional copy of the endpoint
answers ``503 DEVICE_SELECTOR_UNAVAILABLE`` on a Catalog-free PPU (PR-C1).
When this module, its configured SQLite Catalog/Qualification snapshot or data
are absent, every host answers 503 instead of an empty (fake) result.

This module must not import the PPU Gateway (Manager imports it standalone).
"""

from __future__ import annotations

import os
import re
from dataclasses import replace
from typing import Any
from urllib.parse import parse_qs

from plasma_core.ic_support import ICSupportIntegrityError, get_default_ic_support_resolver
from plasma_core.manufacturer_device_basic import get_default_manufacturer_device_basic_resolver

from .backend_candidate_registry import get_default_backend_candidate_registry
from .backend_source_reference import backend_source_reference, default_pinned_upstream
from .catalog_sqlite_selector import read_selector_view
from .catalog_sqlite_repository import CatalogSqliteShadowRepository
from pathlib import Path
from .device_catalog import (
    DEFAULT_SEARCH_LIMIT,
    MAX_SEARCH_LIMIT,
    DeviceCatalogIntegrityError,
)
from .microchip_upstream_openocd_evidence import microchip_upstream_openocd_evidence
from .nxp_manufacturer_device_evidence import get_default_nxp_manufacturer_device_evidence
from .openocd_provider_registry import get_default_openocd_provider_registry

SQLITE_SELECTOR_DB_ENV = "PLASMA_CATALOG_SQLITE_DB"

# Web REST contract version of the Selector payload; equality with the PPU
# Gateway contract is enforced by tests (this module must not import it).
WEB_REST_CONTRACT_VERSION = "3"

# Data-availability failures that make the Selector unavailable (never empty).
SELECTOR_DATA_ERRORS: tuple[type[BaseException], ...] = (
    DeviceCatalogIntegrityError,
    ICSupportIntegrityError,
    OSError,
)

__all__ = [
    "DEFAULT_SEARCH_LIMIT",
    "MAX_SEARCH_LIMIT",
    "SELECTOR_DATA_ERRORS",
    "parse_public_catalog_levels",
    "search",
    "search_response",
    "warm",
]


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


def _parse_public_catalog_levels(raw: str | None) -> tuple[int, ...]:
    """Parse the customer-facing IC Selector level filter.

    Level 0 is intentionally not exposed by this public Product API.
    """
    if raw is None or not raw.strip():
        return (1, 2, 3)
    values: list[int] = []
    for token in raw.split(","):
        token = token.strip()
        if not token:
            continue
        try:
            level = int(token)
        except ValueError as exc:
            raise ValueError("levels must be a comma-separated subset of 1,2,3") from exc
        if level not in {1, 2, 3}:
            raise ValueError("public IC Selector levels must be a subset of 1,2,3; Level 0 is internal-only")
        if level not in values:
            values.append(level)
    if not values:
        raise ValueError("levels must include at least one of 1,2,3")
    return tuple(sorted(values))


def _device_search_payload(
    query: str,
    limit: int,
    offset: int = 0,
    *,
    levels: tuple[int, ...] = (1, 2, 3),
) -> dict[str, Any]:
    # Runtime authority is the active, qualified SQLite revision alone.
    # Missing configuration must never silently select the legacy Manifest.
    database_path = os.environ.get(SQLITE_SELECTOR_DB_ENV, "").strip()
    catalog, qualification_cache, level_counts, active_revision = read_selector_view(database_path, True)

    def qualification_for(record: Any) -> dict[str, Any]:
        exact_icpn = record.icpn or record.identifier
        key = (record.vendor.casefold(), exact_icpn.casefold())
        qualification = qualification_cache.get(key)
        if qualification is None:
            raise DeviceCatalogIntegrityError("SQLite Selector qualification record unavailable")
        return qualification

    def visible(record: Any) -> bool:
        level = qualification_for(record).get("catalog_level")
        return isinstance(level, int) and level in levels and level >= 1

    matches, total_count = catalog.search_with_total(
        query,
        limit=limit,
        offset=offset,
        predicate=visible,
    )

    # Candidate evidence is an independent, read-only display projection.
    # It never modifies authoritative backend routing or Job admission.
    needs_legacy_enrichment = any(
        not qualification_for(record).get("data_only_publication")
        and "product_display" not in qualification_for(record) for record in matches
    )
    candidates = get_default_backend_candidate_registry() if needs_legacy_enrichment else None
    upstream = default_pinned_upstream() if needs_legacy_enrichment else None
    versioned_providers = get_default_openocd_provider_registry() if needs_legacy_enrichment else None
    ic_support = get_default_ic_support_resolver() if needs_legacy_enrichment else None
    device_basic = get_default_manufacturer_device_basic_resolver() if needs_legacy_enrichment else None
    linked_profiles = CatalogSqliteShadowRepository(Path(database_path)).linked_customer_profiles(
        {(record.vendor.casefold(), record.identifier.casefold()) for record in catalog.records}
    )
    linked_by_key = {
        (entry["record"]["vendor"].casefold(), entry["record"]["identifier"].casefold()): entry
        for entry in linked_profiles
    }
    results = []
    for record in matches:
        item = record.to_payload()
        # Source identity and the verified active SQLite snapshot are distinct.
        # Bind both to this same read; never re-query the active pointer.
        item["catalog"]["active_revision_sha256"] = active_revision
        # Explicitly separate immutable Official IC identity from a customer-
        # owned Profile link. Profile metadata never changes Job admission.
        item["ic_origin"] = "OFFICIAL"
        attached = linked_by_key.get((record.vendor.casefold(), record.identifier.casefold()))
        item["linked_customer_profile"] = (
            {
                "origin": "CUSTOMER",
                "profile_id": attached["profile"]["profile_id"],
                "local_revision": attached["revision"],
                "verification": "UNVERIFIED",
            } if attached is not None else None
        )
        qualification = qualification_for(record)
        product_display = qualification.get("product_display")
        published_only = product_display is not None or bool(qualification.get("data_only_publication"))
        item["catalog_level"] = qualification["catalog_level"]
        item["catalog_level_state"] = qualification["catalog_level_state"]
        item["job_selectable"] = bool(qualification.get("job_selectable", False))
        # Source Catalog identity is not physical qualification authority.
        # Project the two independent, versioned L3 tracks from the canonical
        # Programming Qualification Registry; neither grants execution.
        item["physical_validation"]["ppu_status"] = (
            "family_ready" if qualification.get("ppu_readiness_source") == "FAMILY_DERIVED"
            else "passed" if qualification.get("ppu_ready") else "no_evidence"
        )
        item["physical_validation"]["socket_status"] = (
            "passed" if qualification.get("socket_ready") else "no_evidence"
        )

        candidate = None if published_only else candidates.lookup(record)
        item["backend_candidate"] = candidate
        item["backend_source_reference"] = (
            None if published_only else backend_source_reference(record, candidate, upstream)
        )
        item["backend_providers"] = (
            versioned_providers.describe(record.vendor, record.identifier)
            if versioned_providers is not None and not published_only else []
        )
        exact_icpn = record.icpn or record.identifier
        basic = None if published_only else device_basic.resolve_exact(
            exact_icpn,
            manufacturer=record.vendor,
            family=record.family,
            series=record.subfamily,
            base_device=record.base_device,
            package=record.package,
            pin_count=record.pin_count,
            flash_size=record.flash_size,
            temperature_grade=record.temperature_grade,
        )
        item["manufacturer_device_basic_profile"] = (
            None if published_only else basic.to_payload() if basic is not None else None
        )
        item["nxp_manufacturer_device_profile"] = (
            get_default_nxp_manufacturer_device_evidence().resolve_exact(record)
            if not published_only and record.vendor == "NXP" and record.family in {"MCX", "K32L2"}
            else None
        )
        item["microchip_ic_information"] = None if published_only else _microchip_ic_information(record, qualification)
        item["upstream_openocd_evidence"] = None if published_only else microchip_upstream_openocd_evidence(record)
        support = None if published_only else ic_support.resolve_exact(exact_icpn)
        item["selected_profile"] = (
            support.to_selected_profile_payload()
            if support is not None
            else None
        )
        if product_display is not None:
            item.update(product_display)
        item["programming_qualification"] = qualification
        results.append(item)

    catalog_size = sum(int(level_counts[str(level)]) for level in levels)
    local_results = []
    for entry in CatalogSqliteShadowRepository(Path(database_path)).local_records():
        local_record = entry["record"]
        if query.casefold() in (local_record["vendor"] + " " + local_record["identifier"] + " " + local_record.get("family", "")).casefold():
            local_results.append(entry)
    # A Profile waiting for an Official revision remains visible as CUSTOMER,
    # not falsely promoted to Official nor hidden from its owner.
    for linked in linked_profiles:
        if linked["link_status"] != "PENDING_OFFICIAL":
            continue
        local_record = linked["record"]
        if query.casefold() in (local_record["vendor"] + " " + local_record["identifier"] + " " + local_record.get("family", "")).casefold():
            local_results.append(linked)
    return {
        "ok": True,
        "rest_contract_version": WEB_REST_CONTRACT_VERSION,
        "scope": "customer_ic_selector",
        "query": query,
        "levels": list(levels),
        "catalog_size": catalog_size,
        "count": len(results),
        "total_count": total_count,
        "limit": limit,
        "offset": offset,
        "results": results,
        **({"local_results": local_results[:MAX_SEARCH_LIMIT]} if local_results else {}),
    }


parse_public_catalog_levels = _parse_public_catalog_levels


def search(query: str, limit: int, offset: int = 0, *, levels: tuple[int, ...] = (1, 2, 3)) -> dict[str, Any]:
    return _device_search_payload(query, limit, offset, levels=levels)


def warm() -> dict[str, int]:
    """Validate the active SQLite Catalog/Qualification revision; never load source fallback."""
    _catalog, _qualifications, counts = read_selector_view(
        os.environ.get(SQLITE_SELECTOR_DB_ENV, "").strip()
    )
    return {str(level): int(counts[str(level)]) for level in range(4)}


def unavailable_payload(message: str) -> dict[str, Any]:
    return {
        "ok": False,
        "error": {
            "error_type": "DEVICE_SELECTOR_UNAVAILABLE",
            "message": message,
            "recoverable": True,
        },
    }


def search_response(raw_query: str) -> tuple[int, dict[str, Any]]:
    """Map one ``/api/devices/search`` query string to (HTTP status, JSON body).

    400 INVALID_DEVICE_SEARCH for bad parameters, 503
    DEVICE_SELECTOR_UNAVAILABLE when Catalog data cannot be loaded, else 200.
    Never returns an empty result in place of an unavailable Catalog.
    """
    params = parse_qs(raw_query, keep_blank_values=True)
    try:
        query = params.get("q", [""])[0]
        limit = int(params.get("limit", [str(DEFAULT_SEARCH_LIMIT)])[0])
        offset = int(params.get("offset", ["0"])[0])
        levels = _parse_public_catalog_levels(params.get("levels", [None])[0])
        if limit < 1 or limit > MAX_SEARCH_LIMIT:
            raise ValueError(f"limit must be between 1 and {MAX_SEARCH_LIMIT}")
        if offset < 0:
            raise ValueError("offset must be a non-negative integer")
        return 200, _device_search_payload(query, limit, offset, levels=levels)
    except SELECTOR_DATA_ERRORS as exc:
        return 503, unavailable_payload(f"Device Selector Catalog data is unavailable: {exc}")
    except (TypeError, ValueError) as exc:
        return 400, {
            "ok": False,
            "error": {"error_type": "INVALID_DEVICE_SEARCH", "message": str(exc)},
        }
