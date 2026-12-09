"""Exact STM32F0 software qualification for the unified OpenOCD engine.

This is a source-only evidence adapter for the existing Programming Registry.
It does not attest a connected target or authorize physical execution.
"""
from __future__ import annotations

import hashlib
import json
from functools import lru_cache
from pathlib import Path
from typing import Any

from plasma_web.device_catalog import DeviceCatalog, DeviceCatalogIntegrityError, get_default_device_catalog
from plasma_web.runtime_evidence_root import default_runtime_evidence_root, source_files_available


VENDOR = "STMicroelectronics"
CFG = "tcl/target/stm32f0x.cfg"
DRIVER = "stm32f1x"
PACKET = "release/openocd-qualification/plasma-openocd-5088-stm32f0-cohort-v1.json"
LOCK = "release/openocd-qualification/plasma-openocd-stm32f0-5088-source-lock-v1.json"
REMAINING_PACKET = "release/openocd-qualification/plasma-openocd-5088-stm32f0-remaining-v1.json"
REMAINING_LOCK = "release/openocd-qualification/plasma-openocd-stm32f0-5088-remaining-source-lock-v1.json"
ENGINE = "release/plasma-openocd-engine.json"
ARTIFACTS = "release/plasma-openocd-engine-artifacts.json"
OPERATIONS = ("probe", "erase", "program", "read", "verify")
IDS = {"F030x4x6": ("0x444", 1024, 32), "F030x8": ("0x440", 1024, 64),
       "F030xC": ("0x442", 2048, 256), "F070x6": ("0x445", 1024, 32),
       "F070xB": ("0x448", 2048, 128), "F051x4x6x8": ("0x440", 1024, 64),
       "F031x4x6": ("0x444", 1024, 32)}
PINS = {"LQFP/64": (46, 49), "LQFP/48": (34, 37),
        "LQFP/32": (23, 24), "TSSOP/20": (19, 20),
        "UFQFPN/32": (23, 24), "UFQFPN/48": (34, 37),
        "UFBGA/64": ("A8", "A7"), "WLCSP/36": ("B1", "B2"),
        "UFQFPN/28": (21, 22), "WLCSP/25": ("A1", "A2")}
REMAINING_IDS = {"STM32F042": ("0x445", 1024, 32),
                 "STM32F048": ("0x445", 1024, 32),
                 "STM32F071": ("0x448", 2048, 128),
                 "STM32F072": ("0x448", 2048, 128),
                 "STM32F078": ("0x448", 2048, 128),
                 "STM32F091": ("0x442", 2048, 256),
                 "STM32F098": ("0x442", 2048, 256),
                 "STM32F038": ("0x444", 1024, 32),
                 "STM32F058": ("0x440", 1024, 64)}
LOW_VOLTAGE = {"STM32F038", "STM32F048", "STM32F058", "STM32F078", "STM32F098"}
REMAINING_PINS = {**PINS, "LQFP/100": (72, 76),
                  "UFBGA/100": ("A11", "A10"),
                  "WLCSP/49": ("B3", "A1"),
                  "WLCSP/64": ("C3", "B3")}


def _require(ok: bool, reason: str) -> None:
    if not ok:
        raise DeviceCatalogIntegrityError("STM32F0 qualification: " + reason)


def _load(root: Path, rel: str) -> dict[str, Any]:
    return json.loads((root / rel).read_text(encoding="utf-8"))


class Stm32F0QualificationProvider:
    def __init__(self, catalog: DeviceCatalog, root: Path) -> None:
        lock = _load(root, LOCK)
        packet = _load(root, PACKET)
        engine = _load(root, ENGINE)["upstream"]
        artifacts = _load(root, ARTIFACTS)["artifacts"]["x86_64"]
        provider = lock["provider"]
        _require(lock["source_lock_id"] == packet["provider_source_lock_id"]
                 == "plasma-openocd-stm32f0-5088-v1", "source lock identity")
        _require(provider["provider_id"] == "plasma-openocd"
                 and provider["version"] == engine["version"] == "0.12.0+dev"
                 and provider["source_commit"] == engine["commit"]
                 == "5088db4c9154ca833c6d558381074b33672e127a"
                 and provider["engine_id_x86_64"] == artifacts["engine_id"]
                 and provider["artifact_sha256_x86_64"] == artifacts["artifact_sha256"],
                 "Unified Engine/source/artifact drift")
        _require(lock["files"]["target_config"]["path"] == CFG
                 and lock["files"]["target_config"]["sha256"]
                 == "79b16d099451787cfb96aecf9af3418a3fa9c0e99558cead30cae26d5e2b2c59"
                 and lock["files"]["flash_driver"]["path"] == "src/flash/nor/stm32f1x.c"
                 and lock["files"]["flash_driver"]["sha256"]
                 == "358ace3e33f3859c89e89192be56af7f89c7bba01f34d0944eb5af6b016b6626",
                 "reviewed target CFG or Flash driver drift")
        _require(lock["qualification_packet"]["path"] == PACKET
                 and hashlib.sha256((root / PACKET).read_bytes()).hexdigest()
                 == lock["qualification_packet"]["sha256"], "packet bytes mismatch")
        _require(packet["status"] == "reviewed_source_only"
                 and packet["reviewed_operation_scope"] == list(OPERATIONS)
                 and packet["non_claims"] == {
                     "physical_programming_qualified": False,
                     "installed_runtime_attested": False,
                     "hardware_runtime_ready": False,
                     "l3_promoted": False,
                 }, "qualification boundary drift")
        _require(set(packet["device_classes"]) == set(IDS), "device class set drift")
        _require(set(packet["package_routes"]) == set(PINS), "package route set drift")
        for name, (devid, page, maximum) in IDS.items():
            group = packet["device_classes"][name]
            _require((group["device_id"], group["page_size_bytes"], group["maximum_flash_kib"])
                     == (devid, page, maximum), "device ID/page/max mismatch: " + name)
            documents = (["ds051", "rm0091", "es0202"] if name.startswith("F051")
                         else ["ds031", "rm0091", "es0236"] if name.startswith("F031")
                         else ["ds9773", "rm0360", "es0219"] if name.startswith("F030")
                         else ["ds10697", "rm0360", "es0291"])
            _require(group["official_document_ids"] == documents
                     and all(packet["official_documents"][doc]["url"].startswith("https://www.st.com/")
                             and len(packet["official_documents"][doc]["pdf_sha256"]) == 64
                             for doc in documents), "official document mapping drift: " + name)
        for route, (swdio, swclk) in PINS.items():
            pins = packet["package_routes"][route]
            _require((pins["swdio"], pins["swclk"]) == (swdio, swclk),
                     "package SWD pin mismatch: " + route)
        paths = [group["programming_profile_path"] for group in packet["device_classes"].values()]
        paths += packet["memory_geometry_profiles"]
        _require(set(paths) == set(lock["profiles"]), "profile set mismatch")
        profiles: dict[str, dict[str, Any]] = {}
        for path in paths:
            _require(hashlib.sha256((root / path).read_bytes()).hexdigest() == lock["profiles"][path],
                     "profile bytes mismatch: " + path)
            profile = _load(root, path)
            _require(profile["provider_source_lock_id"] == lock["source_lock_id"]
                     and profile["status"] == "reviewed_source_only",
                     "profile provenance mismatch: " + path)
            profiles[profile["profile_id"]] = profile
        _require(len(profiles) == len(paths), "duplicate profile ID")
        records: dict[tuple[str, str], dict[str, Any]] = {}
        for entry in packet["records"]:
            icpn = entry["icpn"]
            key = (VENDOR, icpn)
            row = catalog.resolve(*key)
            _require(key not in records and row is not None and row.production_admitted
                     and row.identity_state == "IDENTIFIED" and row.mapping_status == "mapped"
                     and row.target_config == CFG and row.subfamily in ("STM32F030", "STM32F070", "STM32F051", "STM32F031")
                     and row.base_device == entry["base_device"]
                     and row.package == entry["package"]
                     and int(row.pin_count or 0) == entry["pin_count"]
                     and row.flash_size == f"{entry['flash_size_bytes'] // 1024} KiB"
                     and (row.option_suffix or "") == entry["option_suffix"]
                     and row.source_reference == entry["source_reference"],
                     "canonical exact identity/route drift: " + icpn)
            group = packet["device_classes"][entry["device_class"]]
            page = group["page_size_bytes"]
            size = entry["flash_size_bytes"]
            profile = profiles[entry["profile_id"]]
            geometry = profiles[entry["geometry_id"]]
            _require(entry["base_device"] in group["base_devices"]
                     and group["device_id"] == entry["device_id"]
                     and profile["scope"]["exact_device_id"] == entry["device_id"]
                     and profile["data"]["expected_device_id"] == entry["device_id"]
                     and profile["data"]["device_id_register"] == "0x40015800"
                     and profile["data"]["flash_size_register"] == "0x1FFFF7CC"
                     and profile["data"]["flash_size_read_fail_closed"] is True
                     and profile["data"]["user_flash_size_override_as_authority"] is False
                     and entry["base_device"] in profile["scope"]["base_devices"]
                     and size in profile["data"]["supported_flash_sizes_bytes"]
                     and profile["data"]["page_size_bytes"] == page
                     and profile["data"]["program_granularity_bytes"] == 2
                     and geometry["data"]["main_flash_size_bytes"] == size
                     and geometry["data"]["page_size_bytes"] == page
                     and geometry["data"]["page_count"] == entry["page_count"] == size // page
                     and size <= group["maximum_flash_kib"] * 1024,
                     "device ID/profile/geometry mismatch: " + icpn)
            pins = packet["package_routes"][f"{entry['package']}/{entry['pin_count']}"]
            _require((entry["swdio_pin"], entry["swclk_pin"])
                     == (pins["swdio"], pins["swclk"]), "package route mismatch: " + icpn)
            records[key] = entry
        _require(len(records) == 106, "exact cohort cardinality drift")
        remaining = self._load_remaining(catalog, root, lock, records)
        records.update(remaining)
        self._records = records
        self._packet = packet
        self._remaining_packet = _load(root, REMAINING_PACKET)
        self._provider = {"provider_id": "plasma-openocd", "version": provider["version"],
                          "source_commit": provider["source_commit"],
                          "runtime_id": provider["engine_id_x86_64"],
                          "target_config": CFG, "flash_driver": DRIVER}

    @staticmethod
    def _load_remaining(
        catalog: DeviceCatalog, root: Path, prior_lock: dict[str, Any],
        prior_records: dict[tuple[str, str], dict[str, Any]],
    ) -> dict[tuple[str, str], dict[str, Any]]:
        lock = _load(root, REMAINING_LOCK)
        packet = _load(root, REMAINING_PACKET)
        _require(lock["prior_source_lock"] == LOCK
                 and lock["source_lock_id"] == prior_lock["source_lock_id"]
                 and lock["provider"] == prior_lock["provider"]
                 and lock["files"] == prior_lock["files"]
                 and lock["qualification_packet"]["path"] == REMAINING_PACKET
                 and hashlib.sha256((root / REMAINING_PACKET).read_bytes()).hexdigest()
                 == lock["qualification_packet"]["sha256"], "remaining packet/source lock drift")
        _require(packet["qualification_id"] == "plasma-openocd-5088-stm32f0-remaining-v1"
                 and packet["provider_source_lock_id"] == prior_lock["source_lock_id"]
                 and packet["prior_qualification_packet"] == PACKET
                 and packet["prior_l2_exact_count"] == 106
                 and packet["status"] == "reviewed_source_only"
                 and packet["reviewed_operation_scope"] == list(OPERATIONS)
                 and packet["non_claims"] == {
                     "physical_programming_qualified": False,
                     "installed_runtime_attested": False,
                     "hardware_runtime_ready": False,
                     "l3_promoted": False,
                 }, "remaining qualification boundary drift")
        _require(set(packet["memory_geometry_profiles"])
                 == set(_load(root, PACKET)["memory_geometry_profiles"])
                 | {"data/ic-support/profiles/memory-geometry/stm32f0-64k-2kpage-v1.json"},
                 "remaining geometry reuse drift")
        _require(set(packet["device_classes"]) == {
            "042x4x6", "048x6", "071x8xB", "072x8xB", "078xB",
            "091xBxC", "098xC", "038x6", "058x8",
        }, "remaining device classes drift")
        _require(set(packet["package_routes"]) == set(REMAINING_PINS)
                 and all((pins["swdio"], pins["swclk"]) == REMAINING_PINS[route]
                         for route, pins in packet["package_routes"].items()),
                 "remaining package SWD route drift")
        profiles: dict[str, dict[str, Any]] = {}
        paths = {group["programming_profile_path"]
                 for group in packet["device_classes"].values()}
        paths.update(packet["memory_geometry_profiles"])
        _require(paths == set(lock["profiles"]), "remaining profile set drift")
        for path in paths:
            _require(hashlib.sha256((root / path).read_bytes()).hexdigest()
                     == lock["profiles"][path], "remaining profile bytes mismatch: " + path)
            profile = _load(root, path)
            _require(profile["provider_source_lock_id"] == lock["source_lock_id"]
                     and profile["status"] == "reviewed_source_only"
                     and profile["profile_id"] not in profiles,
                     "remaining profile provenance/identity drift: " + path)
            profiles[profile["profile_id"]] = profile
        for group in packet["device_classes"].values():
            series = group["series"]
            _require((group["device_id"], group["page_size_bytes"],
                      group["maximum_flash_kib"]) == REMAINING_IDS[series]
                     and group["voltage_class"] == ("1v8" if series in LOW_VOLTAGE else "standard")
                     and len(group["official_document_ids"]) == 3
                     and group["official_document_ids"][1] == "rm0091"
                     and all(packet["official_documents"][doc]["url"].startswith("https://www.st.com/")
                             and len(packet["official_documents"][doc]["pdf_sha256"]) == 64
                             for doc in group["official_document_ids"]),
                     "remaining class/document/voltage drift: " + series)
            profile = profiles[_load(root, group["programming_profile_path"])["profile_id"]]
            electrical = profile["data"]["electrical"]
            _require(profile["scope"]["base_devices"] == group["base_devices"]
                     and profile["scope"]["exact_device_id"] == group["device_id"]
                     and profile["data"]["expected_device_id"] == group["device_id"]
                     and profile["data"]["device_id_register"] == "0x40015800"
                     and profile["data"]["flash_size_register"] == "0x1FFFF7CC"
                     and profile["data"]["flash_size_read_fail_closed"] is True
                     and profile["data"]["user_flash_size_override_as_authority"] is False
                     and profile["data"]["page_size_bytes"] == group["page_size_bytes"]
                     and profile["data"]["program_granularity_bytes"] == 2
                     and electrical["vdd_programming_v"] == (
                         {"min": 1.656, "max": 1.944} if series in LOW_VOLTAGE
                         else {"min": 2.4, "max": 3.6})
                     and electrical["datasheet_vdd_v"] == (
                         "1.8 V ± 8%" if series in LOW_VOLTAGE else "2.0 to 3.6 V")
                     and electrical["swd_io_supply"] == (
                         "VDDIO2" if series in {"STM32F042", "STM32F048", "STM32F071",
                                                  "STM32F072", "STM32F078", "STM32F091",
                                                  "STM32F098"} else "VDD")
                     and electrical["swd_io_supply_v"] == (
                         {"min": 1.65, "max": 3.6} if electrical["swd_io_supply"] == "VDDIO2"
                         else electrical["vdd_programming_v"])
                     and electrical["swd_probe_level_must_match_supply"] is True
                     and electrical["npor_hold_low_until_vdd_stable"] is (series in LOW_VOLTAGE)
                     and electrical["external_vpp_required"] is False,
                     "remaining profile/electrical mismatch: " + series)
        inventory = _load(root, "release/openocd-qualification/stm32f0-l1-inventory-20261201.json")
        expected = {icpn for group in inventory["groups"]
                    for icpn in group["retained_l1"]}
        blocked = packet["blocked_candidates"]
        _require(blocked == [{
            "icpn": "STM32F058T8Y6TR", "batch": "F0-B5",
            "reason": "ES0263 Rev 4 explicitly applies to STM32F058C8/R8; no T8-applicable ST errata evidence identified. Retain L1 until applicability or separate errata is confirmed.",
        }] and len(expected) == 157 and len(packet["records"]) == 156
                 and {entry["icpn"] for entry in packet["records"]}
                 | {item["icpn"] for item in blocked} == expected,
                 "remaining exact inventory drift")
        records: dict[tuple[str, str], dict[str, Any]] = {}
        for entry in packet["records"]:
            icpn = entry["icpn"]
            key = (VENDOR, icpn)
            row = catalog.resolve(*key)
            group = packet["device_classes"][entry["device_class"]]
            series = group["series"]
            page, size = group["page_size_bytes"], entry["flash_size_bytes"]
            route = f"{entry['package']}/{entry['pin_count']}"
            profile = profiles[entry["profile_id"]]
            geometry = profiles[entry["geometry_id"]]
            _require(key not in prior_records and key not in records
                     and row is not None and row.production_admitted
                     and row.identity_state == "IDENTIFIED"
                     and row.mapping_status == "mapped"
                     and row.target_config == CFG and row.subfamily == series
                     and row.base_device == entry["base_device"]
                     and row.package == entry["package"]
                     and int(row.pin_count or 0) == entry["pin_count"]
                     and row.flash_size == f"{size // 1024} KiB"
                     and (row.option_suffix or "") == entry["option_suffix"]
                     and row.source_reference == entry["source_reference"]
                     and entry["base_device"] in group["base_devices"]
                     and entry["device_id"] == group["device_id"]
                     and route in group["allowed_package_routes"]
                     and (entry["swdio_pin"], entry["swclk_pin"]) == REMAINING_PINS[route]
                     and size in profile["data"]["supported_flash_sizes_bytes"]
                     and profile["data"]["page_size_bytes"] == page
                     and geometry["data"]["main_flash_size_bytes"] == size
                     and geometry["data"]["page_size_bytes"] == page
                     and geometry["data"]["page_count"] == entry["page_count"] == size // page
                     and size <= group["maximum_flash_kib"] * 1024,
                     "remaining exact identity/profile/route drift: " + icpn)
            records[key] = entry
        _require(len(records) == 156, "remaining reviewed count drift")
        return records

    @property
    def reviewed_exact_keys(self) -> tuple[tuple[str, str], ...]:
        return tuple(self._records)

    def lookup(self, manufacturer: str, exact_icpn: str) -> dict[str, Any] | None:
        return self.describe(manufacturer, exact_icpn) if (manufacturer, exact_icpn) in self._records else None

    def describe(self, manufacturer: str, exact_icpn: str) -> dict[str, Any]:
        entry = self._records.get((manufacturer, exact_icpn))
        if entry is None:
            return {"software_state": "UNKNOWN", "reviewed": False}
        remaining = entry["device_class"] not in self._packet["device_classes"]
        packet = self._remaining_packet if remaining else self._packet
        group = packet["device_classes"][entry["device_class"]]
        page, size = group["page_size_bytes"], entry["flash_size_bytes"]
        electrical = ({"vdd_programming_v": ({"min": 1.656, "max": 1.944}
                                              if group["series"] in LOW_VOLTAGE
                                              else {"min": 2.4, "max": 3.6}),
                       "external_vpp_required": False,
                       "npor_hold_low_until_vdd_stable": group["series"] in LOW_VOLTAGE,
                       "swd_io_supply": ("VDDIO2" if group["series"] in {
                           "STM32F042", "STM32F048", "STM32F071", "STM32F072",
                           "STM32F078", "STM32F091", "STM32F098"} else "VDD"),
                       "swd_io_supply_v": ({"min": 1.65, "max": 3.6}
                                           if group["series"] in {"STM32F042", "STM32F048",
                                                                  "STM32F071", "STM32F072",
                                                                  "STM32F078", "STM32F091",
                                                                  "STM32F098"}
                                           else ({"min": 1.656, "max": 1.944}
                                                 if group["series"] in LOW_VOLTAGE
                                                 else {"min": 2.4, "max": 3.6})),
                       "swd_probe_level_must_match_supply": True}
                      if remaining else {"vdd_programming_v": {"min": 2.4, "max": 3.6},
                                         "external_vpp_required": False})
        return {"schema_version": "1.0.0", "registry_id": packet["qualification_id"],
                "software_state": "SUPPORTED", "reviewed": True,
                "provider": dict(self._provider),
                "operations": {op: {"state": "SUPPORTED", "scope": "host_only_source_review"}
                               for op in OPERATIONS},
                "programming": {
                    "programming_profile_id": entry["profile_id"],
                    "memory_geometry_profile_id": entry["geometry_id"],
                    "debug_transport": ["SWD"],
                    "electrical": electrical,
                    "flash_geometry": {"main_flash_start": "0x08000000",
                                       "main_flash_size_bytes": size,
                                       "page_count": entry["page_count"],
                                       "erase_unit": "page", "erase_unit_bytes": page,
                                       "program_unit": "halfword", "program_unit_bytes": 2},
                    "blocked_operations": list(packet["blocked_operations"]),
                    "backend_constraints": list(packet["runtime_limits"]),
                },
                "installed_runtime_attested": False,
                "hardware_runtime_ready": False,
                "physical_programming_qualified": False}


@lru_cache(maxsize=1)
def get_default_stm32f0_qualification_provider() -> Stm32F0QualificationProvider | None:
    root = default_runtime_evidence_root()
    if not source_files_available(root, (PACKET, LOCK, REMAINING_PACKET,
                                         REMAINING_LOCK, ENGINE, ARTIFACTS)):
        return None
    assert root is not None
    return Stm32F0QualificationProvider(get_default_device_catalog(), root)
