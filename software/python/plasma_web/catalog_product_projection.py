"""Product-only projection of already validated Catalog qualifications.

This is a serialization boundary, NOT a qualification or publisher authority.
Callers must validate exact applicability and authorize publication first.
No source files, evidence roots or CAS are read here.
"""
from __future__ import annotations

from copy import deepcopy
from typing import Any

from .device_catalog import DeviceCatalogIntegrityError, DeviceCatalogRecord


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


def _programming(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    result = _fields(value, ("programming_profile_id", "memory_geometry_profile_id"))
    for key in ("debug_transport", "blocked_operations", "backend_constraints"):
        result[key] = _strings(value.get(key))
    electrical = value.get("electrical")
    result["electrical"] = _fields(electrical, ("external_vpp_required",))
    result["electrical"]["vdd_programming_v"] = _fields(
        electrical.get("vdd_programming_v"), ("min", "max")
    )
    result["flash_geometry"] = _fields(value.get("flash_geometry"), _GEOMETRY_FIELDS)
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
        "fpga_image_id", "abi", "adapter", "openocd_binary_sha256",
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
