"""Product-only projection of already validated Catalog qualifications.

This is a serialization boundary, NOT a qualification or publisher authority.
Callers must validate exact applicability and authorize publication first.
No source files, evidence roots or CAS are read here.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import re
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from ..device_catalog import DeviceCatalogIntegrityError, DeviceCatalogRecord


_LEVEL_STATES = ("DISCOVERED", "PROGRAMMING_CANDIDATE", "PROGRAMMABLE", "PLASMA_VERIFIED")
_RESULT_FIELDS = (
    "schema_version", "registry_id", "state", "reviewed", "identity_state",
    "catalog_level", "catalog_level_state", "selector_visible", "job_selectable",
    "execution_authorized", "installed_runtime_attested", "hardware_runtime_ready",
    "physical_programming_qualified", "ppu_ready", "socket_ready", "ppu_readiness_source",
)
_PROVIDER_FIELDS = (
    "provider_id", "version", "source_commit", "runtime_id", "target_config", "flash_driver",
)
_GEOMETRY_FIELDS = (
    "main_flash_start", "main_flash_size_bytes", "page_count", "erase_unit",
    "erase_unit_bytes", "program_unit", "program_unit_bytes",
)


def project_product_record(record: DeviceCatalogRecord) -> DeviceCatalogRecord:
    """Preserve exact identity and public manufacturer metadata, not source locks.

    The canonical engineering record may embed raw evidence digests, file
    paths and review receipts inside source_reference. Product identity is
    already independently approved; it never needs those strings.
    """
    domains = {
        "STMicroelectronics": ("st.com",),
        "NXP": ("nxp.com", "nxp.com.cn"),
        "Microchip": ("microchip.com",),
    }.get(record.vendor, ())
    public = None
    for candidate in re.findall(r'https://[^\s;,<>"\']+', record.source_reference or ""):
        try:
            parts = urlsplit(candidate)
            host = parts.hostname or ""
            if (not parts.username and not parts.password
                    and any(host == domain or host.endswith("." + domain) for domain in domains)):
                public = urlunsplit(("https", host, parts.path, "", ""))
                break
        except ValueError:
            continue
    return replace(record, catalog_origin="official-product-catalog", source_reference=public)


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise DeviceCatalogIntegrityError(f"Product qualification: {message}")


def _fields(value: Any, names: tuple[str, ...]) -> dict[str, Any]:
    """Copy only selected scalar fields; no arbitrary nested evidence objects."""
    _require(isinstance(value, dict), "expected object")
    result = {}
    for name in names:
        if name in value:
            item = value[name]
            _require(item is None or type(item) in (str, bool, int, float),
                     f"invalid scalar {name}")
            result[name] = item
    return result


def _strings(value: Any) -> list[str]:
    _require(isinstance(value, list) and all(isinstance(item, str) for item in value),
             "expected string list")
    return list(value)


def project_page_bank_variants(geometry: dict[str, Any]) -> list[dict[str, Any]]:
    """Validate and project Cat.3 DBANK-dependent main Flash, not a contiguous span."""
    size = geometry.get("main_flash_size_bytes")
    _require(type(size) is int and size in (128 * 1024, 256 * 1024, 512 * 1024)
             and geometry.get("main_flash_start") == "0x08000000"
             and geometry.get("erase_unit") == "page"
             and geometry.get("program_unit") == "doubleword"
             and geometry.get("program_unit_bytes") == 8
             and "page_count" not in geometry and "erase_unit_bytes" not in geometry,
             "invalid DBANK geometry")
    variants = geometry.get("variants")
    _require(isinstance(variants, list) and len(variants) == 2, "missing DBANK variants")
    result = []
    for dbank, variant in enumerate(variants):
        projected = _fields(variant, ("bank_mode", "dbank", "erase_unit_bytes", "page_count"))
        page = 2048 if dbank else 4096
        _require(type(projected.get("dbank")) is int and projected["dbank"] == dbank
                 and projected.get("bank_mode") == ("dual" if dbank else "single")
                 and type(projected.get("erase_unit_bytes")) is int
                 and projected["erase_unit_bytes"] == page
                 and type(projected.get("page_count")) is int
                 and projected["page_count"] == size // page, "invalid DBANK variant")
        banks = variant.get("banks")
        count = 2 if dbank else 1
        _require(isinstance(banks, list) and len(banks) == count, "invalid DBANK bank count")
        projected["banks"] = []
        for index, bank in enumerate(banks):
            item = _fields(bank, ("bank", "start", "size_bytes", "page_count", "first_page_index"))
            expected = {"bank": index + 1, "start": f"0x{0x08000000 + index * 0x40000:08X}",
                        "size_bytes": size // count, "page_count": size // count // page,
                        "first_page_index": index * (size // count // page)}
            _require(item == expected and all(type(item.get(k)) is int for k in
                     ("bank", "size_bytes", "page_count", "first_page_index")),
                     "invalid DBANK bank range or page mapping")
            projected["banks"].append(item)
        result.append(projected)
    return result


def _programming(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    result = _fields(value, ("programming_profile_id", "memory_geometry_profile_id"))
    for key in ("debug_transport", "blocked_operations", "backend_constraints"):
        result[key] = _strings(value.get(key))
    electrical = value.get("electrical")
    result["electrical"] = _fields(electrical, (
        "external_vpp_required", "npor_hold_low_until_vdd_stable",
        "swd_io_supply", "swd_probe_level_must_match_supply",
        "psize_program", "psize_erase",
    ))
    result["electrical"]["vdd_programming_v"] = _fields(
        electrical.get("vdd_programming_v"), ("min", "max")
    )
    if "swd_io_supply_v" in electrical:
        result["electrical"]["swd_io_supply_v"] = _fields(
            electrical["swd_io_supply_v"], ("min", "max")
        )
    geometry = value.get("flash_geometry")
    result["flash_geometry"] = _fields(geometry, _GEOMETRY_FIELDS)
    if geometry.get("erase_unit") == "sector":
        variants = geometry.get("variants")
        _require(isinstance(variants, list) and bool(variants), "missing sector variants")
        projected_variants = []
        for variant in variants:
            projected = _fields(variant, ("bank_mode", "db1m", "ndbank"))
            if "ndbank" in projected:
                ndbank = projected["ndbank"]
                _require(ndbank is None and projected.get("bank_mode") == "single"
                         or type(ndbank) is int and
                         ((ndbank == 1 and projected.get("bank_mode") == "single")
                          or (ndbank == 0 and projected.get("bank_mode") == "dual")),
                         "invalid nDBANK variant")
            sectors = variant.get("sectors")
            _require(isinstance(sectors, list) and bool(sectors), "missing sectors")
            projected["sectors"] = [_fields(sector, (
                "address", "size_bytes", "bank", "logical_index",
                "hardware_sector_encoding", "flash_cr_snb_bits", "protection_bit",
            )) for sector in sectors]
            projected_variants.append(projected)
        result["flash_geometry"]["variants"] = projected_variants
    elif geometry.get("erase_unit") == "page" and "variants" in geometry:
        result["flash_geometry"]["variants"] = project_page_bank_variants(geometry)
    return result


def _configuration(value: Any) -> dict[str, Any]:
    result = _fields(value, (
        "configuration_id", "verification_type", "result", "connection_mode",
        "electrical_measurement", "physical_wiring_revision",
    ))
    result["identity"] = _fields(value.get("identity"), ("manufacturer", "icpn", "package", "pin_count"))
    result["ppu_site"] = _fields(value.get("ppu_site"), (
        "model", "hardware_revision", "ppu_id", "device_id", "site_id",
    ))
    result["engine"] = _fields(value.get("engine"), (
        "provider_id", "provider_version", "target_config", "runtime_sha",
        "fpga_image_id", "abi", "engine_id", "runtime_release", "openocd_binary_sha256",
    ))
    socket = value.get("socket")
    result["socket"] = None if socket is None else _fields(socket, ("model", "revision"))
    for name in ("physical_scope", "limitations"):
        result[name] = _strings(value.get(name, []))
    return result


def _family(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    result = _fields(value, (
        "evidence_origin", "group_id", "anchor_configuration_id",
        "programming_profile_id", "erase_unit_bytes",
    ))
    result["provider"] = _fields(value.get("provider"), _PROVIDER_FIELDS)
    result["limitations"] = _strings(value.get("limitations", []))
    # Manufacturer guide, source locks and review packet stay in engineering.
    return result


def _product_range(value: Any) -> dict[str, Any] | None:
    return None if value is None else _fields(value, ("min", "max"))


def _selected_profile(record: DeviceCatalogRecord, value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    result = _fields(value, ("schema_version", "status", "icpn"))
    _require(result.get("icpn") == record.identifier, "selected Profile exact identity mismatch")
    # The baseline digest is the existing Profile v2 electrical reference
    # binding, not a document lock. Do not retain the source document list.
    result["manufacturer_baseline"] = _fields(value.get("manufacturer_baseline"),
                                               ("baseline_id", "status", "sha256", "authority"))
    result["catalog_identity"] = _fields(value.get("catalog_identity"),
                                          ("base_device", "package", "pin_count", "flash_size"))
    device = value["device"]
    identity = _fields(device["identity"], ("cpu_core", "cpu_max_frequency_hz", "package",
                                            "pin_count", "temperature_grade"))
    if "ambient_temperature_c" in device["identity"]:
        identity["ambient_temperature_c"] = _product_range(device["identity"]["ambient_temperature_c"])
    electrical = _fields(device["operating_electrical"],
                         ("vdda_min_when_adc_used_v", "absolute_maximum_values_are_not_setpoints"))
    for name in ("vdd_v", "io_supply_v", "vdda_v"):
        if name in device["operating_electrical"]:
            electrical[name] = _product_range(device["operating_electrical"][name])
    result["device"] = {"identity": identity, "operating_electrical": electrical,
                        "memory_map": {name: _fields(item, ("start", "end", "size_bytes", "page_size_bytes", "page_count"))
                                       for name, item in device["memory_map"].items()
                                       if name in ("main_flash", "sram", "system_memory", "option_bytes")}}
    programming = value["programming"]
    interfaces = {}
    for name, iface in programming["interfaces"].items():
        interface = _fields(iface, ("status", "boot_source", "transport_detail"))
        if "clock_hz" in iface:
            interface["clock_hz"] = _fields(iface["clock_hz"], ("manufacturer_min", "manufacturer_max", "manufacturer_recommended", "status"))
        if "required_signal_pins" in iface:
            interface["required_signal_pins"] = [_fields(pin, ("signal", "mcu_pin", "io_level"))
                                                 for pin in iface["required_signal_pins"]]
        for field in ("recommended_support_signals", "special_requirements"):
            if field in iface:
                interface[field] = _strings(iface[field])
        interfaces[name] = interface
    pe = programming["electrical"]
    conditions = _fields(pe, ("io_reference",))
    for name, keys in (("vdd_programming_v", ("min", "max", "basis")),
                       ("recommended_vdd_v", ("status", "value")),
                       ("external_vpp", ("required", "basis")),
                       ("programmer_current_limit", ("status", "value")),
                       ("programming_specific_power_sequence", ("status",))):
        if name in pe:
            conditions[name] = _fields(pe[name], keys)
    result["programming"] = {
        "interfaces": interfaces, "electrical": conditions,
        "flash_geometry": _fields(programming["flash_geometry"], (
            "erase_unit", "erase_unit_bytes", "program_unit", "program_unit_bytes",
            "program_alignment_bytes", "mass_erase_supported", "verify_by_readback")),
        "program_model": {"normal_write_flow": _strings(programming["program_model"]["normal_write_flow"]),
                          "not_yet_modeled": _strings(programming["program_model"].get("not_yet_modeled", []))},
    }
    compatibility = _fields(value.get("plasma_compatibility"), ("site_electrical_compatibility",
                            "socket_compatibility", "hardware_runtime_ready", "physical_programming_qualified"))
    _require(compatibility.get("hardware_runtime_ready") is False
             and compatibility.get("physical_programming_qualified") is False, "selected Profile cannot grant authority")
    result["plasma_compatibility"] = compatibility
    support = value["ic_support"]
    result["ic_support"] = _fields(support, ("binding_set_id", "binding_status"))
    result["ic_support"]["profiles"] = {key: _fields(item, ("profile_id", "kind", "status"))
                                         for key, item in support["profiles"].items()}
    return result


def _backend_display(record: DeviceCatalogRecord, display: dict[str, Any]) -> dict[str, Any]:
    candidate = display.get("backend_candidate")
    if candidate is not None:
        candidate = _fields(candidate, ("family", "status", "production_mapping_status", "provider_id",
                            "source_repository", "source_commit", "target_config_source_path", "flash_driver",
                            "expected_device_id", "loader_source_path", "dfp_exact_variant_status",
                            "executable", "production_binding_authorized", "hardware_runtime_ready",
                            "physical_programming_qualified"))
        _require(candidate.get("family") == record.family and record.mapping_status == "no_mapping"
                 and candidate.get("status") == "research_only"
                 and candidate.get("production_mapping_status") == "no_mapping"
                 and all(candidate.get(key) is False for key in ("executable", "production_binding_authorized",
                        "hardware_runtime_ready", "physical_programming_qualified")), "unsafe candidate metadata")
    reference = display.get("backend_source_reference")
    if reference is not None:
        reference = _fields(reference, ("provider_id", "provider_name", "mapping_status", "target_config",
                            "flash_driver", "source_repository", "source_version", "source_commit",
                            "pinned_release_runtime_id", "installed_runtime_id", "installed_binary_sha256",
                            "evidence_scope", "hardware_runtime_ready", "physical_programming_qualified"))
        _require(reference.get("hardware_runtime_ready") is False
                 and reference.get("physical_programming_qualified") is False
                 and reference.get("installed_runtime_id") is None
                 and reference.get("installed_binary_sha256") is None, "unsafe source reference")
    providers = []
    for item in display.get("backend_providers", []):
        provider = _fields(item, ("provider_id", "provider_distribution", "source_repository", "source_commit",
                           "source_version", "declared_release_runtime_id", "target_config", "flash_driver",
                           "mapping_status", "installed_runtime_id", "installed_binary_sha256", "site_id",
                           "software_process_capability", "hardware_runtime_ready", "real_ic_erase_program_verify",
                           "production_write_authorized", "executable", "source_evidence_only"))
        _require(all(provider.get(key) is False for key in ("hardware_runtime_ready", "real_ic_erase_program_verify",
                         "production_write_authorized", "executable"))
                 and provider.get("source_evidence_only") is True
                 and all(provider.get(key) is None for key in ("installed_runtime_id", "installed_binary_sha256", "site_id")),
                 "unsafe provider metadata")
        # Build receipts and their documentary hashes remain engineering-only.
        provider["software_build_evidence"] = []
        provider["qualified_hardware_operations"] = []
        providers.append(provider)
    upstream = display.get("upstream_openocd_evidence")
    if upstream is not None:
        value = upstream
        upstream = _fields(value, ("status", "scope", "distribution", "source_version", "source_commit",
                           "base_device", "production_binding_authorized", "executable", "physical_programming_qualified"))
        _require(upstream.get("base_device") == record.base_device
                 and upstream.get("scope") == "source_only_non_executable"
                 and all(upstream.get(key) is False for key in ("production_binding_authorized", "executable",
                         "physical_programming_qualified")), "unsafe upstream metadata")
        for key, fields in (("target_cfg", ("path",)), ("flash_driver", ("path",)),
                            ("device_id", ("kind", "value"))):
            upstream[key] = None if value.get(key) is None else _fields(value[key], fields)
    return {"backend_candidate": candidate, "backend_source_reference": reference,
            "backend_providers": providers, "upstream_openocd_evidence": upstream,
            "selected_profile": _selected_profile(record, display.get("selected_profile"))}


def project_product_display(record: DeviceCatalogRecord, display: dict[str, Any]) -> dict[str, Any]:
    """Only reviewed product facts, never raw manufacturer/source locks."""
    _require(isinstance(display, dict), "invalid product display")
    result = {}
    for key in ("manufacturer_device_basic_profile", "nxp_manufacturer_device_profile"):
        value = display.get(key)
        if value is None:
            result[key] = None
            continue
        basic = _fields(value, ("schema_version", "status", "profile_id", "icpn", "manufacturer",
                                "family", "series", "base_device", "base_device_evidence_state",
                                "package", "pin_count", "flash_size", "ram_size",
                                "manufacturer_device_full_profile_complete",
                                "programming_profile_authority", "hardware_runtime_ready",
                                "physical_programming_qualified"))
        _require(basic.get("icpn") == record.identifier and basic.get("manufacturer") == record.vendor,
                 "display exact identity mismatch")
        for flag in ("programming_profile_authority", "hardware_runtime_ready", "physical_programming_qualified"):
            _require(basic.get(flag) is False, "display cannot grant authority")
        for name in ("operating_vdd_v", "io_supply_v", "vdda_v", "operating_temperature_c"):
            bounds = value.get(name)
            basic[name] = None if bounds is None else _fields(bounds, ("min", "max"))
            if bounds is not None:
                _require(set(basic[name]) == {"min", "max"}
                         and all(type(v) in (int, float) for v in basic[name].values())
                         and basic[name]["min"] <= basic[name]["max"], "invalid display range")
        if "unknown_fields" in value:
            basic["unknown_fields"] = _strings(value["unknown_fields"])
        # Authority is a product-facing attribution; document URL, hash,
        # observation timestamp and evidence files are engineering-only.
        result[key] = basic
    value = display.get("microchip_ic_information")
    if value is None:
        result["microchip_ic_information"] = None
    else:
        info = _fields(value, ("status", "manufacturer", "icpn", "identity_state",
                               "information_complete", "ram_size", "core_model",
                               "catalog_level", "catalog_level_state", "programming_state",
                               "compatibility_state", "software_supported",
                               "programming_profile_authority", "hardware_runtime_ready"))
        _require(info.get("manufacturer") == record.vendor and info.get("icpn") == record.identifier,
                 "display exact identity mismatch")
        for flag in ("software_supported", "programming_profile_authority", "hardware_runtime_ready"):
            _require(info.get(flag) is False, "display cannot grant authority")
        for key in ("working_vdd_v", "io_supply_v", "vdda_v"):
            bounds = value.get(key)
            info[key] = None if bounds is None else _fields(bounds, ("min", "max"))
        info["field_states"] = _fields(value.get("field_states"), (
            "manufacturer", "icpn", "base_device", "package", "pin_count", "flash",
            "ram", "temperature", "core_model", "working_vdd", "io_supply", "vdda", "core_architecture"))
        # Keep a non-documentary empty object for the transitional REST shape.
        info["source"] = {}
        result["microchip_ic_information"] = info
    result.update(_backend_display(record, display))
    return result


def project_product_qualification(
    record: DeviceCatalogRecord, qualification: dict[str, Any]
) -> dict[str, Any]:
    """Project an approved exact-ICPN result without retaining its evidence.

    Structural invariants are checked here, but a caller must never regard a
    successful projection as authorization to promote or publish a device.
    """
    q = qualification
    result = _fields(q, _RESULT_FIELDS)
    level = result.get("catalog_level")
    _require(record.production_admitted and record.icpn == record.identifier
             and result.get("identity_state") == "IDENTIFIED", "exact identity required")
    _require(type(level) is int and 0 <= level <= 3
             and result.get("catalog_level_state") == _LEVEL_STATES[level],
             "invalid level")
    _require(result.get("selector_visible") is (level >= 1)
             and result.get("job_selectable") is (level >= 2), "unsafe visibility")
    for key in ("execution_authorized", "installed_runtime_attested",
                "hardware_runtime_ready", "physical_programming_qualified"):
        _require(result.get(key) is False, f"unexpected {key}")
    _require((result.get("state") == "SUPPORTED") is (level >= 2),
             "support/level mismatch")
    _require(type(result.get("ppu_ready")) is bool and type(result.get("socket_ready")) is bool,
             "invalid readiness flags")
    _require((result["ppu_ready"] or result["socket_ready"]) is (level == 3),
             "physical readiness/level mismatch")
    _require(result.get("ppu_readiness_source") in (None, "DIRECT_HIL", "FAMILY_DERIVED"),
             "invalid readiness source")
    _require((result.get("ppu_readiness_source") is not None) is result["ppu_ready"],
             "PPU readiness/source mismatch")

    provider = q.get("provider")
    result["provider"] = None if provider is None else _fields(provider, _PROVIDER_FIELDS)
    operations = q.get("operations")
    _require(isinstance(operations, dict) and all(isinstance(key, str) for key in operations),
             "invalid operation map")
    result["operations"] = {key: _fields(value, ("state", "scope"))
                            for key, value in operations.items()}
    result["programming"] = _programming(q.get("programming"))
    if level >= 2:
        _require(bool(result["provider"]) and bool(result["programming"]),
                 "missing qualified Provider/Profile")
        _require(all(result["operations"].get(op, {}).get("state") == "SUPPORTED"
                     for op in ("erase", "program", "read", "verify")),
                 "missing qualified operation")
    configurations = q.get("verified_configurations")
    _require(isinstance(configurations, list), "invalid configurations")
    result["verified_configurations"] = [_configuration(item) for item in configurations]
    result["family_ready"] = _family(q.get("family_ready"))
    _require(level == 3 or (not configurations and result["family_ready"] is None),
             "unexpected physical claim")
    _require((result["family_ready"] is not None) is
             (result.get("ppu_readiness_source") == "FAMILY_DERIVED"),
             "Family Ready/source mismatch")
    # Product-side consistency is independent of documentary qualification.
    # In particular, a readiness bit cannot stand in for a configuration.
    direct = False
    socket_ready = False
    configuration_ids: set[str] = set()
    for configuration in result["verified_configurations"]:
        kind = configuration.get("verification_type")
        identity = configuration["identity"]
        engine = configuration["engine"]
        configuration_id = configuration.get("configuration_id")
        _require(isinstance(configuration_id, str) and bool(configuration_id)
                 and configuration_id not in configuration_ids, "invalid configuration identity")
        configuration_ids.add(configuration_id)
        _require(configuration.get("result") == "PASSED"
                 and kind in ("PPU_SITE", "SOCKET_ADAPTER")
                 and identity == {"manufacturer": record.vendor, "icpn": record.identifier,
                                  "package": record.package, "pin_count": record.pin_count},
                 "configuration exact identity/result mismatch")
        provider = result["provider"] or {}
        _require(bool(provider.get("provider_id")) and bool(provider.get("version"))
                 and engine.get("provider_id") == provider.get("provider_id")
                 and engine.get("provider_version") == provider.get("version"),
                 "configuration Provider mismatch")
        site = configuration["ppu_site"].get("site_id")
        _require(type(site) is int and site > 0, "invalid configuration Site")
        if kind == "PPU_SITE":
            _require(configuration.get("connection_mode") == "DIRECT_WIRE"
                     and configuration["socket"] is None, "invalid direct PPU configuration")
            direct = True
        else:
            socket = configuration["socket"] or {}
            _require(configuration.get("connection_mode") == "SOCKET_ADAPTER"
                     and all(isinstance(socket.get(key), str) and socket[key]
                             for key in ("model", "revision")), "invalid Socket configuration")
            socket_ready = True
    family = result["family_ready"]
    if family is not None:
        provider = result["provider"] or {}
        programming = result["programming"] or {}
        _require(not configurations and family.get("evidence_origin") == "FAMILY_DERIVED"
                 and bool(family.get("group_id")) and bool(family.get("anchor_configuration_id"))
                 and all(family["provider"].get(key) == provider.get(key)
                         and bool(provider.get(key))
                         for key in ("provider_id", "version", "target_config", "flash_driver"))
                 and family.get("programming_profile_id") == programming.get("programming_profile_id")
                 and family.get("erase_unit_bytes") == programming.get("flash_geometry", {}).get("erase_unit_bytes"),
                 "Family Ready Provider/Profile/configuration mismatch")
    _require(result["ppu_ready"] is (direct or family is not None)
             and result["socket_ready"] is socket_ready
             and result.get("ppu_readiness_source") ==
             ("DIRECT_HIL" if direct else "FAMILY_DERIVED" if family is not None else None),
             "configuration/readiness mismatch")
    if "product_display" in q:
        result["product_display"] = project_product_display(record, q["product_display"])
        info = result["product_display"]["microchip_ic_information"]
        if info is not None:
            _require(info.get("catalog_level") == level
                     and info.get("catalog_level_state") == result.get("catalog_level_state")
                     and info.get("programming_state") == result.get("state"),
                     "display qualification mismatch")
    # A source-only evidence field (publication_evidence, route_evidence,
    # qualification_gaps, raw receipts, provenance, source locks) is not copied.
    return deepcopy(result)

def validate_product_qualification(record: DeviceCatalogRecord, qualification: dict[str, Any]) -> None:
    """Validate a stored product row without accessing engineering evidence.

    Require the exact canonical projection, rather than silently stripping
    unexpected fields on read. This verifies consistency, not publisher identity.
    """
    projected = project_product_qualification(record, qualification)
    _require(projected == qualification, "non-product fields in stored qualification")
