"""Vendor-neutral Programming Qualification registry.

Provider-specific evidence loaders validate source, version, driver, geometry and
operation evidence. This registry derives Catalog Level 0/1/2/3 without exposing
legacy phase-prefixed fields. Catalog Level never grants Job/Batch execution authority.
"""
from __future__ import annotations

import csv
import hashlib
import json
import re
from pathlib import Path

from copy import deepcopy
from functools import cached_property, lru_cache
from typing import Any, Protocol

from catalog.qualification.backend_candidate_registry import BackendCandidateRegistry, get_default_backend_candidate_registry
from plasma_web.device_catalog import (
    DeviceCatalog,
    DeviceCatalogIntegrityError,
    DeviceCatalogRecord,
    get_default_device_catalog,
)
from catalog.qualification.openocd_software_qualification import get_default_openocd_software_qualification_registry
from catalog.qualification.nxp_kl25_qualification import get_default_nxp_kl25_qualification_provider
from catalog.qualification.stm32f0_qualification import get_default_stm32f0_qualification_provider
from catalog.qualification.stm32g0_qualification import get_default_stm32g0_qualification_provider
from catalog.qualification.stm32f4_qualification import get_default_stm32f4_qualification_provider
from catalog.qualification.stm32f2_qualification import get_default_stm32f2_qualification_provider
from catalog.qualification.stm32f3_qualification import get_default_stm32f3_qualification_provider
from catalog.qualification.stm32f7_qualification import get_default_stm32f7_qualification_provider
from catalog.qualification.stm32g4_qualification import get_default_stm32g4_qualification_provider
from catalog.qualification.microchip_saml1x_route_evidence import admitted_saml1x_official_programming_routes
from catalog.qualification.microchip_pic32mx_route_evidence import admitted_pic32mx_openocd_devid_routes
from catalog.qualification.nxp_mcxa_route_evidence import admitted_nxp_mcxa_official_programming_routes
from catalog.qualification.nxp_s12xe_route_evidence import admitted_nxp_s12xe_programming_routes
from catalog.qualification.nxp_s12g_route_evidence import admitted_nxp_s12g_programming_routes
from catalog.qualification.nxp_mpc5604b_route_evidence import admitted_nxp_mpc5604b_programming_routes
from catalog.qualification.nxp_s12p_route_evidence import admitted_nxp_s12p_programming_routes
from catalog.qualification.nxp_s12xs_route_evidence import admitted_nxp_s12xs_programming_routes
from catalog.qualification.nxp_k10_route_evidence import admitted_nxp_k10_programming_routes
from catalog.qualification.nxp_mpc5602b_route_evidence import admitted_nxp_mpc5602b_programming_routes
from catalog.qualification.nxp_mpc5603b_route_evidence import admitted_nxp_mpc5603b_programming_routes
from catalog.qualification.nxp_mpc5746c_route_evidence import admitted_nxp_mpc5746c_programming_routes
from catalog.qualification.nxp_mpc5748g_route_evidence import admitted_nxp_mpc5748g_programming_routes
from catalog.qualification.nxp_mpc5607b_route_evidence import admitted_nxp_mpc5607b_programming_routes
from catalog.qualification.nxp_mpc5605bk_route_evidence import admitted_nxp_mpc5605bk_programming_routes
from catalog.qualification.nxp_mpc5606bk_route_evidence import admitted_nxp_mpc5606bk_programming_routes
from catalog.qualification.nxp_mpc5602d_route_evidence import admitted_nxp_mpc5602d_programming_routes
from catalog.qualification.nxp_mpc5604c_route_evidence import admitted_nxp_mpc5604c_programming_routes
from catalog.qualification.physical_compatibility import (
    PhysicalCompatibilityRegistry,
    get_default_physical_compatibility_registry,
)
from catalog.qualification.family_ready import FamilyReadyRegistry, get_default_family_ready_registry


IDENTIFIED = "IDENTIFIED"
CATALOG_LEVEL_DISCOVERED = "DISCOVERED"
CATALOG_LEVEL_CANDIDATE = "PROGRAMMING_CANDIDATE"
CATALOG_LEVEL_PROGRAMMABLE = "PROGRAMMABLE"
CATALOG_LEVEL_VERIFIED = "PLASMA_VERIFIED"
PROGRAMMING_STATES = frozenset({"UNKNOWN", "CANDIDATE", "BLOCKED", "SUPPORTED", "UNSUPPORTED"})


class CandidateRouteEvidenceProvider(Protocol):
    """Read-only source-backed research candidate; never an executable backend."""

    def lookup(self, record: DeviceCatalogRecord) -> dict[str, Any] | None: ...


class ProgrammingQualificationProvider(Protocol):
    @property
    def reviewed_exact_keys(self) -> tuple[tuple[str, str], ...]: ...

    def lookup(self, manufacturer: str, exact_icpn: str) -> dict[str, Any] | None: ...

    def describe(self, manufacturer: str, exact_icpn: str) -> dict[str, Any]: ...


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise DeviceCatalogIntegrityError(f"Programming qualification: {reason}")


# Bounded STM32L4 exact source-only adapter. Keep in this existing Catalog-only
# module while CBO ownership work is separate; no new packaging boundary.
_L4_PACKET = "data/ic-support/research/stm32l4-qualification-candidates-v1.json"
_L4_PACKET_BLOB = "e53331767b7353d2c1e30a6bf890a49a0fe5b758"
_L4_CATALOG = "data/device-catalog/research/stm32l4-commercial-icpn.csv"
_L4_ENGINE = "release/plasma-openocd-engine.json"
_L4_ARTIFACTS = "release/plasma-openocd-engine-artifacts.json"
_L4_VENDOR = "STMicroelectronics"
_L4_LOCK = "plasma-openocd-stm32l4-5088-v1"
_L4_CFG = "tcl/target/stm32l4x.cfg"
_L4_SOURCE = "5088db4c9154ca833c6d558381074b33672e127a"
_L4_CLASSES = {
    "L4-B1": ("0x464", ("0x1000",), (64, 128)),
    "L4-B2": ("0x435", ("0x1000", "0x1001"), (128, 256)),
    "L4-B3": ("0x462", ("0x2001",), (256, 512)),
}


class _Stm32L4QualificationProvider:
    """Explicit exact keys, immutable reviewed source evidence, no execution."""

    def __init__(self, catalog: DeviceCatalog, root: Path) -> None:
        def load(name, expected):
            raw = (root / name).read_bytes()
            _require(hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
                     == expected, "STM32L4 source lock drift: " + name)
            return json.loads(raw)
        packet = load(_L4_PACKET, _L4_PACKET_BLOB)
        _require(packet["status"] == "reviewed_source_only_partial"
                 and packet["provider_source_lock_id"] == _L4_LOCK
                 and packet["pinned_engine"] == {"source_commit": _L4_SOURCE,
                     "target_config": _L4_CFG, "flash_driver": "stm32l4x"}
                 and packet["reviewed_operation_scope"] == ["probe", "erase", "program", "read", "verify"]
                 and packet["l2_disposition"]["total_supported"] == 196
                 and packet["l2_disposition"]["total_retained_l1"] == 253, "STM32L4 review boundary")
        engine = load(_L4_ENGINE, packet["engine_input_locks"]["manifest_blob_sha1"])["upstream"]
        artifact = load(_L4_ARTIFACTS, packet["engine_input_locks"]["artifact_pins_blob_sha1"])["artifacts"]
        _require(engine["commit"] == _L4_SOURCE and engine["version"] == "0.12.0+dev"
                 and artifact["armv7l"]["engine_id"] ==
                     packet["source_review_discovery"]["no_sram_candidate"]["noinit_receipt"]["proof"]["engine_id"],
                 "STM32L4 pinned Engine identity")
        raw = (root / _L4_CATALOG).read_bytes()
        _require(hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
                 == packet["catalog"]["manifest_git_blob_sha1"]
                 and hashlib.sha256(raw).hexdigest() == packet["catalog"]["manifest_sha256"],
                 "STM32L4 exact catalog lock")
        inventory = {e["icpn"]: e for e in csv.DictReader(raw.decode().splitlines())}
        records = packet["records"]
        _require(len(records) == len(inventory) == 449
                 and {e["icpn"] for e in records} == set(inventory)
                 and packet["reviewed_exact_keys"] == [[_L4_VENDOR, e["icpn"]] for e in records
                                                       if e["catalog_promotion_authorized"]],
                 "STM32L4 exact inventory binding")
        profiles = {p: load(p, sha) for p, sha in packet["reviewed_profiles"].items()}
        _require(len(profiles) == 9 and all(p["status"] == "reviewed_source_only"
                 and p["provider_source_lock_id"] == _L4_LOCK and p["evidence"]
                 for p in profiles.values()), "STM32L4 profile locks")
        self._entries = {}
        for e in records:
            icpn = e["icpn"]
            row, inv = catalog.resolve(_L4_VENDOR, icpn), inventory[icpn]
            _require(row is not None and row.production_admitted and row.identity_state == "IDENTIFIED"
                     and row.mapping_status == "mapped" and row.target_config == e["target_config"] == _L4_CFG
                     and row.subfamily == inv["series"] == e["series"]
                     and row.base_device == inv["base_device"] == e["base_device"]
                     and row.package == inv["package"] == e["package"]
                     and int(row.pin_count or 0) == int(inv["pin_count"]) == e["pin_count"]
                     and row.flash_size == inv["flash_size"] == e["flash_size"]
                     and (row.option_suffix or "") == inv["option_suffix"] == e["option_suffix"]
                     and row.source_reference == inv["source_reference"] == e["source_reference"]
                     and e["physical_programming_qualified"] is False and e["runtime_execution_authorized"] is False,
                     "STM32L4 exact identity drift: " + icpn)
            if not e["catalog_promotion_authorized"]:
                _require(e["qualification_state"] == "RETAIN_L1" and bool(e["l2_review_reasons"]),
                         "STM32L4 missing hold reason: " + icpn)
                continue
            _require(e["batch"] in _L4_CLASSES and e["qualification_state"] == "SUPPORTED_SOURCE_ONLY"
                     and e["pin_evidence_state"] == "PIN_CONTENT_MATCHED"
                     and not e["pin_content_issues"] and not e["l2_review_reasons"]
                     and e["option_suffix"] in ("", "TR"), "STM32L4 inadmissible row: " + icpn)
            devid, revs, sizes = _L4_CLASSES[e["batch"]]
            size = int(e["flash_size"].split()[0]) * 1024
            c = packet["reviewed_programming_classes"][e["batch"]]
            p, g = profiles[e["programming_profile_path"]], profiles[e["geometry_path"]]
            data, geom = p["data"], g["data"]
            x = e["pin_xml_candidates"][0]
            pin = packet["manufacturer_pin_source"]["observed_files"][x["path"]]
            pattern = re.sub(r"\(([A-Z0-9-]+)\)", lambda m: "[" + m[1].replace("-", "") + "]", Path(x["path"]).stem)
            _require(len(e["pin_xml_candidates"]) == 1
                     and re.fullmatch(pattern.replace("x", "[0-9]") + "(?:TR)?", icpn)
                     and pin["git_blob_sha1"] == x["git_blob_sha1"] and pin["die"] == "DIE" + devid[2:]
                     and (pin["package"] == e["package"] + str(e["pin_count"])
                          or (icpn == "STM32L443CCF6TR" and e["package"] == "Thin WLCSP"
                              and e["pin_count"] == 49 and pin["package"] == "WLCSP49"
                              and x["path"] == "mcu/STM32L443CCFx.xml"))
                     and size // 1024 in pin["flash_kib"]
                     and pin["PA13"]["debug_signal_observed"] and pin["PA14"]["debug_signal_observed"]
                     and pin["PA13"]["position"] != pin["PA14"]["position"]
                     and e["errata_applicability"]["base_listed"]
                     and e["errata_applicability"]["device_id"] == devid
                     and e["errata_applicability"]["document_rev_ids"] == e["reviewed_rev_ids"] == list(revs)
                     and c["id"] == devid and c["revs"] == list(revs) and size // 1024 in sizes
                     and e["base_device"] in c["base_devices"] and e["series"] in c["series"]
                     and e["official_document_ids"] == c["evidence_ids"]
                     and all(k in packet["official_documents"] for k in e["official_document_ids"]),
                     "STM32L4 exact pin/revision applicability: " + icpn)
            _require(p["kind"] == "programming" and p["profile_id"] == e["programming_profile_id"]
                     and data["expected_device_id"] == devid and data["reviewed_rev_ids"] == list(revs)
                     and data["supported_flash_sizes_bytes"] == [n * 1024 for n in sizes]
                     and data["flash_size_read_fail_closed"] is True
                     and data["user_flash_size_override_as_authority"] is False
                     and data["required_operations"] == packet["reviewed_operation_scope"]
                     and data["blocked_operations"] == packet["blocked_operations"]
                     and data["required_protection"] == {"rdp_level": 0, "wrp_unprotected": True,
                         "pcrop_disabled": True, "firewall_inactive": True}
                     and data["work_area"] == {"start": "0x20000000", "size_bytes": 0,
                         "config_override": "WORKAREASIZE=0", "target_sram_loader_allowed": False}
                     and data["required_postcondition"] == {"byte_readback_match": True,
                         "ecc_flags_clear": True, "flash_error_flags_clear": True}
                     and data["electrical"]["vdd_programming_v"] == {"min": 2.7, "max": 3.6}
                     and data["source_only_constraints"] == c["limits"]
                     and g["kind"] == "memory_geometry" and g["profile_id"] == e["geometry_id"]
                     and geom == {"main_flash_start": "0x08000000", "main_flash_size_bytes": size,
                         "main_flash_end": f"0x{0x08000000 + size - 1:08X}", "page_size_bytes": 2048,
                         "page_count": size // 2048, "erase_granularity_bytes": 2048,
                         "program_granularity_bytes": 8, "bank_organization": "single"},
                     "STM32L4 programming/geometry profile drift: " + icpn)
            self._entries[(_L4_VENDOR, icpn)] = (e, data, geom)
        _require(len(self._entries) == 196, "STM32L4 exact reviewed count drift")
        self._provider = {"provider_id": "plasma-openocd", "version": engine["version"],
                          "source_commit": _L4_SOURCE, "runtime_id": artifact["x86_64"]["engine_id"],
                          "target_config": _L4_CFG, "flash_driver": "stm32l4x"}

    @property
    def reviewed_exact_keys(self):
        return tuple(self._entries)

    def lookup(self, manufacturer, exact_icpn):
        return self.describe(manufacturer, exact_icpn) if (manufacturer, exact_icpn) in self._entries else None

    def describe(self, manufacturer, exact_icpn):
        entry = self._entries.get((manufacturer, exact_icpn))
        if entry is None:
            return {"software_state": "UNKNOWN", "reviewed": False}
        e, data, g = entry
        return {"schema_version": "1.0.0", "registry_id": _L4_LOCK, "software_state": "SUPPORTED",
                "reviewed": True, "provider": dict(self._provider),
                "operations": {op: {"state": "SUPPORTED", "scope": "host_only_source_review"}
                               for op in data["required_operations"]},
                "programming": {"programming_profile_id": e["programming_profile_id"],
                    "memory_geometry_profile_id": e["geometry_id"], "debug_transport": ["SWD"],
                    "electrical": deepcopy(data["electrical"]),
                    "flash_geometry": {"main_flash_start": g["main_flash_start"],
                        "main_flash_size_bytes": g["main_flash_size_bytes"], "erase_unit": "page",
                        "erase_unit_bytes": 2048, "page_count": g["page_count"],
                        "program_unit": "doubleword", "program_unit_bytes": 8},
                    "blocked_operations": list(data["blocked_operations"]),
                    "backend_constraints": [*data["source_only_constraints"],
                        "Reviewed DEV_ID " + data["expected_device_id"] + "; REV_ID: "
                        + ", ".join(data["reviewed_rev_ids"])]},
                "installed_runtime_attested": False, "hardware_runtime_ready": False,
                "physical_programming_qualified": False}


# Bounded LPC111x normal-operation applicability; existing Catalog-only authority.
_LPC_PACKET = "data/device-catalog/research/nxp-lpc111x-47-l2-review-v2.json"
_LPC_PACKET_BLOB = "ac76e6ce3c223f22205614ce29777b380951e10f"
_LPC_L1 = "data/device-catalog/research/nxp-lpc111x-81-l1-source-review-v1.json"
_LPC_L1_BLOB = "acb489496173dfaeadc7c2a6ce70110116666338"
_LPC_RECEIPT = "release/openocd-qualification/engine-evidence-v1.json"
_LPC_SOURCE = "5088db4c9154ca833c6d558381074b33672e127a"
_LPC_CFG = "tcl/target/lpc11xx.cfg"
_LPC_LOCK = "plasma-openocd-nxp-lpc111x-5088-v1"
_LPC_HOLD = {"LPC1110FD20,529", "LPC1110FD20Y", "LPC1112FHI33/102,5"}


class _NxpLpc111xQualificationProvider:
    """Reviewed exact source-only scope, not an executable backend."""

    def __init__(self, catalog: DeviceCatalog, root: Path) -> None:
        def load(name, expected=None):
            raw = (root / name).read_bytes()
            if expected is not None:
                _require(hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
                         == expected, "LPC111x source lock drift: " + name)
            return json.loads(raw)

        packet = load(_LPC_PACKET, _LPC_PACKET_BLOB)
        original = load(_LPC_L1, _LPC_L1_BLOB)
        inputs = packet["engine_input_locks"]
        engine = load(_L4_ENGINE, inputs[_L4_ENGINE])["upstream"]
        artifacts = load(_L4_ARTIFACTS, inputs[_L4_ARTIFACTS])["artifacts"]
        receipt = load(_LPC_RECEIPT)["route_acceptance"]
        route = receipt["routes"]["nxp-lpc111x"]
        proof = route["report"]
        run = receipt["sources"][route["source"]]
        data = packet["profile_candidate"]
        _require(packet["provider_source_lock_id"] == _LPC_LOCK
                 and packet["source_commit"] == original["source_commit"] == engine["commit"] == _LPC_SOURCE
                 and original["target_cfg"] == _LPC_CFG and original["driver"] == "src/flash/nor/lpc2000.c"
                 and route["inputs"][_LPC_L1] == _LPC_L1_BLOB
                 and all(route["inputs"][k] == v for k, v in inputs.items())
                 and proof["engine_id"] == artifacts["armv7l"]["engine_id"]
                 and proof["result"] == "PASS" and proof["configured_work_area_bytes"] == 1024
                 and proof["operations_executed"] == [] and proof["iap_operation_qualified"] is False
                 and proof["physical_programming_qualified"] is False
                 and run["run_id"] == packet["noinit_receipt"]["run"]
                 and run["artifact_id"] == packet["noinit_receipt"]["artifact"]
                 and packet["execution_authorized"] is False and packet["physical_programming_qualified"] is False
                 and data["status"] == "REVIEWED_SOURCE_ONLY"
                 and data["required_operations"] == ["probe", "erase", "program", "read", "verify"]
                 and all(packet["operations"][op]["state"] == "SUPPORTED_SOURCE_ONLY"
                         for op in data["required_operations"])
                 and data["work_area_bytes"] == 1024 and data["reserved_ram_top_bytes"] == 32
                 and data["sector_bytes"] == 4096 and data["program_alignment"] == 256,
                 "LPC111x source-only review boundary")
        source = {e["icpn"]: e for e in original["rows"]}
        rows = packet["rows"]
        non_xl = {key for key, e in source.items()
                  if not any(i.startswith("0x000") for i in e["part_ids"])}
        _require(len(source) == 81 and len(rows) == len(non_xl) == 47
                 and {e["icpn"] for e in rows} == non_xl
                 and packet["promoted"] == 44 and packet["xl_excluded"] == 34,
                 "LPC111x exact cohort boundary")
        self._entries = {}
        self._data = data
        for e in rows:
            key = e["icpn"]
            base = source[key]
            row = catalog.resolve("NXP", key)
            _require(row is not None and row.production_admitted and row.identity_state == "IDENTIFIED"
                     and row.family == "LPC111X" and row.mapping_status == "mapped" and row.target_config == _LPC_CFG
                     and row.base_device == base["base_device"] == e["base_device"]
                     and row.package == base["package"] and int(row.pin_count or 0) == base["pin_count"]
                     and row.flash_size == f'{e["flash_kib"]} KiB' and e["flash_kib"] == base["flash_kib"]
                     and e["nxp_12nc"] == base["nxp_12nc"] and e["part_ids"] == base["part_ids"]
                     and e["official_material_url"] == base["exact_material_url"]
                     and e["nxp_12nc"] in row.source_reference and e["official_material_url"] in row.source_reference,
                     "LPC111x exact identity drift: " + key)
            if key in _LPC_HOLD:
                _require(e["disposition"] == "RETAIN_L1" and bool(e["l2_gaps"]), "LPC111x missing hold reason")
                continue
            pin = packet["pin_profiles"][e["pin_profile"]]
            _require(e["disposition"] == "SUPPORTED_SOURCE_ONLY" and not e["l2_gaps"]
                     and e["official_id_match"] is True and e["official_register_part_ids"] == e["part_ids"]
                     and e["pin_mapping_status"] == "DIAGRAM_REVIEWED"
                     and all(k in pin for k in ("SWCLK", "SWDIO", "RESET", "VDD", "VSS"))
                     and e["revision_scope"] == ["A", "B", "C"]
                     and e["flash_kib"] in (8, 16, 24, 32) and e["sram_kib"] in (2, 4, 8),
                     "LPC111x bounded exact applicability: " + key)
            self._entries[("NXP", key)] = e
        _require(len(self._entries) == 44
                 and list(self._entries) == [("NXP", k) for k in packet["reviewed_exact_keys"]],
                 "LPC111x reviewed exact count drift")
        self._provider = {"provider_id": "plasma-openocd", "version": engine["version"],
                          "source_commit": _LPC_SOURCE, "runtime_id": artifacts["x86_64"]["engine_id"],
                          "target_config": _LPC_CFG, "flash_driver": "lpc2000"}

    @property
    def reviewed_exact_keys(self):
        return tuple(self._entries)

    def lookup(self, manufacturer, exact_icpn):
        return self.describe(manufacturer, exact_icpn) if (manufacturer, exact_icpn) in self._entries else None

    def describe(self, manufacturer, exact_icpn):
        e = self._entries.get((manufacturer, exact_icpn))
        if e is None:
            return {"software_state": "UNKNOWN", "reviewed": False}
        data = self._data
        size = e["flash_kib"] * 1024
        sectors = [{"address": f"0x{i * 4096:08X}", "size_bytes": 4096,
                    "bank": 1, "logical_index": i} for i in range(size // 4096)]
        return {"schema_version": "1.0.0", "registry_id": _LPC_LOCK, "software_state": "SUPPORTED",
                "reviewed": True, "provider": dict(self._provider),
                "operations": {op: {"state": "SUPPORTED", "scope": "host_only_source_review"}
                               for op in data["required_operations"]},
                "programming": {"programming_profile_id": "nxp-lpc111x-iap-source-v1",
                    "memory_geometry_profile_id": f'nxp-lpc111x-{e["flash_kib"]}kib-v1',
                    "debug_transport": ["SWD"], "electrical": deepcopy(data["electrical"]),
                    "flash_geometry": {"main_flash_start": "0x00000000", "main_flash_size_bytes": size,
                        "erase_unit": "sector", "erase_unit_bytes": 4096, "program_unit": "iap_copy",
                        "program_unit_bytes": 256, "variants": [{"bank_mode": "single", "sectors": sectors}]},
                    "blocked_operations": list(data["blocked_operations"]),
                    "backend_constraints": [*data["constraints"], "Reviewed Part ID: " + ", ".join(e["part_ids"]),
                        "Revision marking: " + ", ".join(e["revision_scope"])]},
                "installed_runtime_attested": False, "hardware_runtime_ready": False,
                "physical_programming_qualified": False}


# H7 normal-operation evidence is separate from historical research/NoInit.
_H7_AUDIT = "data/ic-support/research/stm32h7-single-bank-source-audit-v1.json"
_H7_AUDIT_BLOB = "c65544de2361e1be8d294947ab510d9477dafc1e"
_H7_CATALOG = "data/device-catalog/research/stm32h7-classic-commercial-icpn.csv"
_H7_B2 = "data/ic-support/research/stm32h7-b2-smps-ldo-review-v1.json"
_H7_B2_BLOB = "849a163a2db9d6293985bbd8eb3899ae37e02b5e"


class _Stm32H7QualificationProvider:
    """Bounded exact single-bank source applicability, not runtime authority."""

    def __init__(self, catalog: DeviceCatalog, root: Path) -> None:
        def locked(path, digest):
            raw = (root / path).read_bytes()
            _require(hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
                     == digest, "STM32H7 source lock drift: " + path)
            return raw

        audit = json.loads(locked(_H7_AUDIT, _H7_AUDIT_BLOB))
        inventory = {e["icpn"]: e for e in csv.DictReader(
            locked(_H7_CATALOG, audit["catalog"]["git_blob_sha"]).decode().splitlines())}
        q = audit["normal_operation_qualification_20261209"]
        engine = json.loads(locked(_L4_ENGINE, "5803cdf387895ff520cd916a98339cf579745cde"))["upstream"]
        artifact = json.loads(locked(_L4_ARTIFACTS, "502f10b292d04d996e104da66d08a2514e68fdb7"))["artifacts"]
        _require(q["status"] == "REVIEWED_SOURCE_ONLY_PARTIAL" and len(inventory) == 205
                 and q["promoted_l2"] == 17 and q["retained_l1"] == 188 and q["promoted_l3"] == 0
                 and q["physical_programming"] == "NOT_RUN" and not q["runtime_execution_authorized"]
                 and q["provider"] == {"provider_id": "plasma-openocd", "version": engine["version"],
                     "source_commit": engine["commit"], "runtime_id": artifact["x86_64"]["engine_id"],
                     "target_config": "tcl/target/stm32h7x.cfg", "flash_driver": "stm32h7x"}
                 and engine["commit"] == _L4_SOURCE
                 and q["operations"] == ["probe", "erase", "program", "read", "verify"]
                 and q["electrical"]["vdd_programming_v"] == {"min": 3.0, "max": 3.6},
                 "STM32H7 bounded qualification")
        ldo = audit["early_ldo_cohort"]
        bindings = {x["icpn"]: x for x in ldo["profile_candidate"]["bindings"]}
        geometries = {x["id"]: x for x in ldo["profile_candidate"]["profiles"]}
        pins = {x["icpn"]: x for x in ldo["rows"]}
        lock = ldo["verified_document_lock"]
        documents = {x["document"] for x in lock["receipts"] if x["matches_prior_bytes"]
                     and x["status"] == "BYTE_AND_COVER_REVISION_OBSERVED"}
        _require(lock["verified"] == len(documents) == 6 and len(bindings) == len(pins) == 17
                 and q["reviewed_exact_keys"] == [[_L4_VENDOR, x["icpn"]] for x in q["records"]]
                 and {x["icpn"] for x in q["records"]} == set(bindings),
                 "STM32H7 exact evidence binding")
        self._entries = {}
        self._q = q
        for e in q["records"]:
            icpn = e["icpn"]
            row, inv = catalog.resolve(_L4_VENDOR, icpn), inventory[icpn]
            b, pin = bindings[icpn], pins[icpn]
            g = geometries[e["geometry_id"]]
            _require(row is not None and row.production_admitted and row.identity_state == IDENTIFIED
                     and row.mapping_status == "mapped" and row.target_config == inv["openocd_target_config"] == q["provider"]["target_config"]
                     and row.subfamily == inv["series"] == e["series"]
                     and row.base_device == inv["base_device"]
                     and row.package == inv["package"] and int(row.pin_count or 0) == int(inv["pin_count"])
                     and row.package + str(row.pin_count) == e["package"] == pin["package"] == b["package"]
                     and row.flash_size == inv["flash_size"] == f'{e["flash_kib"]} KiB'
                     and (row.option_suffix or "") == inv["option_suffix"] in ("", "TR")
                     and e["state"] == "SUPPORTED_SOURCE_ONLY"
                     and e["rev_ids"] == ["0x1000", "0x1001"]
                     and e["pin_xml_blob"] == pin["source_xml_git_blob"] and pin["matched"]
                     and pin["errata_table_listed"] and not pin["mismatches"]
                     and e["documents"] == b["required_document_ids"] and set(e["documents"]) <= documents
                     and e["geometry_id"] == b["geometry_id"]
                     and g["flash_kib"] == e["flash_kib"] in (128, 512, 1024)
                     and g["base"] == 0x08000000 and g["end_exclusive"] == g["base"] + g["flash_kib"] * 1024
                     and g["sector_bytes"] == 131072 and g["program_word_bytes"] == 32
                     and g["sector_count"] == g["flash_kib"] // 128
                     and not e["physical_programming_qualified"] and not e["runtime_execution_authorized"],
                     "STM32H7 exact source applicability: " + icpn)
            self._entries[(_L4_VENDOR, icpn)] = g
        _require(len(self._entries) == 17, "STM32H7 reviewed count")
        # B2 shares the exact bounded Flash path, but adds an SMPS-capable
        # LDO-only electrical profile. The original 17 payloads stay unchanged.
        packet = json.loads(locked(_H7_B2, _H7_B2_BLOB))
        b2 = packet["normal_operation_qualification"]
        topology = audit["native_single_bank_package_electrical_review"]["rows"]
        listed = set(audit["native_single_bank_electrical_review"]["errata"]["listed_exact_icpns"])
        expected = {x["icpn"]: x for x in topology if x["positions"]["VDDSMPS"]
                    and x["positions"]["VDDLDO"] and x["icpn"] in listed}
        pin_review = packet["full_pin_crosscheck"]
        candidates = {x["icpn"]: x for x in packet["candidates"]}
        documents = {d["id"] for d in packet["documents"]
                     if d["status"] == "BYTE_AND_COVER_REVISION_OBSERVED"
                     and re.fullmatch(r"[0-9a-f]{64}", d["observed_sha256"])}
        _require(packet["baseline"]["audit_git_blob"] == b2["prior_audit_blob"] == _H7_AUDIT_BLOB
                 and packet["status"] == b2["status"] == "REVIEWED_SOURCE_ONLY_PARTIAL"
                 and b2["provider"] == q["provider"] and b2["operations"] == q["operations"]
                 and b2["electrical"] == q["electrical"] and b2["normal_path"] == q["normal_path"]
                 and b2["blocked_operations"] == q["blocked_operations"]
                 and len(expected) == len(candidates) == len(b2["records"]) == 34
                 and set(expected) == set(candidates) == {x["icpn"] for x in b2["records"]}
                 and b2["reviewed_exact_keys"] == [[_L4_VENDOR, x["icpn"]] for x in b2["records"]]
                 and len(pin_review["fields"]) == 20 and len(pin_review["groups"]) == 17
                 and pin_review["matched_exact"] == 34
                 and packet["topology"]["mode"] == "internal_ldo_smps_unpowered"
                 and b2["existing_l2"] == 17 and b2["promoted_l2"] == 34 and b2["retained_l1"] == 154
                 and b2["promoted_l3"] == 0 and b2["physical_programming"] == "NOT_RUN"
                 and not b2["runtime_execution_authorized"]
                 and documents == {"DS13311", "DS13312", "DS13315", "AN5419", "RM0468", "ES0491"},
                 "STM32H7 B2 exact source boundary")
        self._b2_keys = set()
        self._b2 = b2
        for e in b2["records"]:
            icpn = e["icpn"]
            key = (_L4_VENDOR, icpn)
            row, inv = catalog.resolve(*key), inventory[icpn]
            pin, candidate = expected[icpn], candidates[icpn]
            group = pin_review["groups"][e["group"]]
            g = geometries[e["geometry_id"]]
            suffixes = ("Q", "QTR") if e["series"] == "STM32H730" else ("", "TR")
            _require(key not in self._entries and row is not None and row.production_admitted
                     and row.identity_state == IDENTIFIED and row.mapping_status == "mapped"
                     and row.target_config == inv["openocd_target_config"] == q["provider"]["target_config"]
                     and row.subfamily == inv["series"] == e["series"] == pin["series"]
                     and row.base_device == inv["base_device"] == e["base_device"]
                     and row.package == inv["package"] and int(row.pin_count or 0) == int(inv["pin_count"])
                     and row.package + str(row.pin_count) == e["package"] == pin["package"] == candidate["package"]
                     and e["group"] == pin["series"] + " " + pin["package"] and icpn in group["exact_icpns"]
                     and group["positions"] == {k: sorted(p["position"] for p in pin["critical_pins"]
                         if p["name"] == k or p["name"].startswith(k + "(")) for k in pin_review["fields"]}
                     and row.flash_size == inv["flash_size"] == f'{e["flash_kib"]} KiB'
                     and (row.option_suffix or "") == inv["option_suffix"] == e["option_suffix"] in suffixes
                     and e["pin_xml_blob"] == pin["xml_git_blob"] == candidate["xml_git_blob"]
                     and e["documents"] == candidate["document_ids"] and set(e["documents"]) <= documents
                     and e["rev_ids"] == ["0x1000", "0x1001"] and e["state"] == "SUPPORTED_SOURCE_ONLY"
                     and g["flash_kib"] == e["flash_kib"] == (128 if e["series"] == "STM32H730" else 1024)
                     and g["base"] == 0x08000000 and g["end_exclusive"] == g["base"] + g["flash_kib"] * 1024
                     and g["sector_bytes"] == 131072 and g["program_word_bytes"] == 32
                     and g["sector_count"] == g["flash_kib"] // 128
                     and not e["physical_programming_qualified"] and not e["runtime_execution_authorized"],
                     "STM32H7 B2 exact source applicability: " + icpn)
            self._entries[key] = g
            self._b2_keys.add(key)
        _require(len(self._entries) == 51 and len(self._b2_keys) == 34, "STM32H7 B2 reviewed count")

    @property
    def reviewed_exact_keys(self):
        return tuple(self._entries)

    def lookup(self, manufacturer, exact_icpn):
        return self.describe(manufacturer, exact_icpn) if (manufacturer, exact_icpn) in self._entries else None

    def describe(self, manufacturer, exact_icpn):
        g = self._entries.get((manufacturer, exact_icpn))
        if g is None:
            return {"software_state": "UNKNOWN", "reviewed": False}
        q = self._q
        b2 = (manufacturer, exact_icpn) in self._b2_keys
        return {"schema_version": "1.0.0", "registry_id": "plasma-openocd-stm32h7-483-5088-v1",
                "software_state": "SUPPORTED", "reviewed": True, "provider": dict(q["provider"]),
                "operations": {op: {"state": "SUPPORTED", "scope": "host_only_source_review"}
                               for op in q["operations"]},
                "programming": {"programming_profile_id": self._b2["profile_id"] if b2 else "stm32h7-483-direct-x64-v1",
                    "memory_geometry_profile_id": g["id"], "debug_transport": ["SWD"],
                    "electrical": deepcopy(q["electrical"]),
                    "flash_geometry": {"main_flash_start": "0x08000000",
                        "main_flash_size_bytes": g["flash_kib"] * 1024, "erase_unit": "sector",
                        "erase_unit_bytes": 131072,
                        "program_unit": "flash_word", "program_unit_bytes": 32,
                        "variants": [{"bank_mode": "single", "sectors": [
                            {"address": f'0x{s["base"]:08X}', "size_bytes": s["size"],
                             "bank": 1, "logical_index": s["index"],
                             "hardware_sector_encoding": s["snb"],
                             "flash_cr_snb_bits": s["snb"] << 8,
                             "protection_bit": s["index"]}
                            for s in g["sector_ranges"]]}]},
                    "blocked_operations": list(q["blocked_operations"]),
                    "backend_constraints": list(q["constraints"]) + (list(self._b2["additional_constraints"]) if b2 else [])},
                "installed_runtime_attested": False, "hardware_runtime_ready": False,
                "physical_programming_qualified": False}


_S32K146_PACKET = "data/device-catalog/research/nxp-s32k146-22-l2-source-only-v1.json"
_S32K146_PRIOR = "data/device-catalog/research/nxp-s32k146-22-l1-source-review-v1.json"
_S32K146_BLOB = "21387843485f281bd1fdc426b249793c54f5c95e"
_S32K146_LOCK = "plasma-openocd-nxp-s32k146-5088-v1"
_S32K146_CFG = "tcl/target/s32k.cfg"


class _NxpS32k146SourceOnlyProvider:
    """Exact 0N73V P-Flash applicability; never an executable backend."""

    def __init__(self, catalog: DeviceCatalog, root: Path):
        def load(path, blob):
            raw = (root / path).read_bytes()
            _require(hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest() == blob,
                     "S32K146 source lock drift: " + path)
            return json.loads(raw)

        q = load(_S32K146_PACKET, _S32K146_BLOB)
        prior, engine, artifact = (load(p, q["repo_locks"][p]) for p in (_S32K146_PRIOR, _L4_ENGINE, _L4_ARTIFACTS))
        self._entries = {}
        self._packet = q
        route, flash, electrical = (q[k] for k in ("route", "flash", "electrical"))
        _require(q["status"] == "REVIEWED_SOURCE_ONLY" and q["registry_id"] == _S32K146_LOCK
                 and q["source_commit"] == prior["source_commit"] == engine["upstream"]["commit"] == _LPC_SOURCE
                 and route["target_config"] == prior["target_cfg"] == _S32K146_CFG
                 and route["helper"] == prior["helper"] and route["driver"] == prior["driver"]
                 and route["transport"] == "SWD" and route["adapter_khz"] == 1000
                 and q["execution_authorized"] is q["physical_programming_qualified"]
                    is q["installed_runtime_attested"] is False
                 and tuple(q["ops"]) == ("probe", "erase", "program", "read", "verify") and all(q["ops"].values())
                 and (flash["qualified_start"], flash["qualified_end_exclusive"], flash["sector_bytes"],
                      flash["program_unit_bytes"], flash["staging_max_bytes"], flash["banks"])
                    == (4096, 1048576, 4096, 16, 512, 2)
                 and flash["regions"] == [
                     {"bank": 1, "physical_start": 0, "qualified_start": 4096, "end_exclusive": 524288},
                     {"bank": 2, "physical_start": 524288, "qualified_start": 524288, "end_exclusive": 1048576},
                 ]
                 and electrical["requires_documented_normal_run_clock"] is True
                 and (electrical["flash_clock_min_mhz"], electrical["flash_clock_max_mhz"]) == (25, 26.67)
                 and q["silicon"] == {"sdid_match": "0x14600000", "sdid_mask": "0xFFF00000",
                                      "revid": 0, "mask_marking": "0N73V"}
                 and all(q["pinned_sources"][path]["sha256"] == prior["archive_sha256"][path]
                         for path in (_S32K146_CFG, route["helper"], route["driver"])),
                 "S32K146 common bounded normal scope")
        parents = {p["icpn"]: p for p in prior["rows"]}
        _require(len(parents) == len(q["rows"]) == len({p["icpn"] for p in q["rows"]}) == 22
                 and len({p["nxp_12nc"] for p in q["rows"]}) == 22, "S32K146 exact cohort size")
        package_ids = {"LQFP64": 3, "LQFP100": 4, "LQFP144": 6, "LBGA100": 8}
        for p in q["rows"]:
            key = p["icpn"]
            b = parents[key]
            r = catalog.resolve("NXP", key)
            _require(r is not None and r.production_admitted and r.identity_state == "IDENTIFIED"
                     and r.family == r.base_device == b["base_device"] == p["base_device"] == "S32K146"
                     and r.target_config == _S32K146_CFG and r.mapping_status == "mapped"
                     and r.package == p["package"] == b["package"]
                     and int(r.pin_count or 0) == p["pin_count"] == b["pin_count"]
                     and r.flash_size == f'{b["flash_kib"]} KiB' == "1024 KiB"
                     and p["nxp_12nc"] == b["nxp_12nc"] and p["nxp_12nc"] in r.source_reference
                     and p["exact_material_url"] == b["exact_material_url"]
                     and p["exact_material_url"] in r.source_reference
                     and p["revision"] == {"revid_expected": 0, "mask_marking": "0N73V",
                                           "package_field": package_ids[p["package"]]}
                     and p["lifecycle"] == b["lifecycle"] == "Active" and p["pcn_0n73v_row"] > 0
                     and p["source_only"] is True and all(p["exact_pin_map"].get(k)
                         for k in ("SWD_CLK", "SWD_DIO", "RESET_b", "VDD", "VDDA", "VSS", "VREFH", "VREFL")),
                     "S32K146 exact applicability: " + key)
            self._entries[("NXP", key)] = p
        self._provider = {"provider_id": "plasma-openocd", "version": engine["upstream"]["version"],
                          "source_commit": _LPC_SOURCE, "runtime_id": artifact["artifacts"]["x86_64"]["engine_id"],
                          "target_config": _S32K146_CFG, "flash_driver": "kinetis"}

    @property
    def reviewed_exact_keys(self):
        return tuple(self._entries)

    def lookup(self, manufacturer, exact_icpn):
        return self.describe(manufacturer, exact_icpn) if (manufacturer, exact_icpn) in self._entries else None

    def describe(self, manufacturer, exact_icpn):
        row = self._entries.get((manufacturer, exact_icpn))
        if row is None:
            return {"software_state": "UNKNOWN", "reviewed": False}
        p = self._packet
        start, end = p["flash"]["qualified_start"], p["flash"]["qualified_end_exclusive"]
        return {"schema_version": "1.0.0", "registry_id": _S32K146_LOCK,
                "software_state": "SUPPORTED", "reviewed": True, "provider": dict(self._provider),
                "operations": {op: {"state": "SUPPORTED", "scope": "host_only_source_review"} for op in p["ops"]},
                "programming": {"programming_profile_id": "nxp-s32k146-ftfc-source-v1",
                    "memory_geometry_profile_id": "nxp-s32k146-1024kib-dual-above-fcf-v1",
                    "debug_transport": ["SWD"],
                    "electrical": {"vdd_programming_v": {"min": 3.0, "max": 3.6},
                                   "external_vpp_required": False, "swd_io_supply": "VDD",
                                   "swd_probe_level_must_match_supply": True},
                    "flash_geometry": {"main_flash_start": f"0x{start:08X}", "main_flash_size_bytes": end - start,
                        "erase_unit": "sector", "erase_unit_bytes": 4096, "program_unit": "section_phrase_pair",
                        "program_unit_bytes": 16, "variants": [{"bank_mode": "dual", "sectors": [
                            {"address": f"0x{offset:08X}", "size_bytes": 4096, "bank": region["bank"],
                             "logical_index": (offset - region["physical_start"]) // 4096}
                            for region in p["flash"]["regions"]
                            for offset in range(region["qualified_start"], region["end_exclusive"], 4096)]}]},
                    "blocked_operations": list(p["excluded"]),
                    "backend_constraints": [*p["constraints"],
                        f"Exact material {row['nxp_12nc']}; SIM_SDID package field {row['revision']['package_field']}."]},
                "installed_runtime_attested": False, "hardware_runtime_ready": False,
                "physical_programming_qualified": False}


class ProgrammingQualificationRegistry:
    """Canonical Programming Qualification projection over evidence providers."""

    def __init__(
        self,
        catalog: DeviceCatalog,
        providers: tuple[ProgrammingQualificationProvider, ...],
        *,
        candidate_registry: CandidateRouteEvidenceProvider | None = None,
        candidate_registries: tuple[CandidateRouteEvidenceProvider, ...] = (),
        physical_compatibility: PhysicalCompatibilityRegistry | None = None,
        family_ready: FamilyReadyRegistry | None = None,
    ) -> None:
        self._catalog = catalog
        self._providers = providers
        self._physical_compatibility = physical_compatibility or PhysicalCompatibilityRegistry([])
        self._family_ready = family_ready or FamilyReadyRegistry([])
        # Preserve the existing ST input while allowing independently reviewed
        # manufacturer-neutral adapters. Never silently select among conflicts.
        self._candidate_registries = (
            ((candidate_registry,) if candidate_registry is not None else ())
            + tuple(candidate_registries)
        )
        self._record_by_key = {
            (row.vendor.casefold(), row.identifier.casefold()): row
            for row in catalog.records
        }
        self._identity_by_key = {
            key: row
            for key, row in self._record_by_key.items()
            if row.identity_state == IDENTIFIED
        }

        seen: set[tuple[str, str]] = set()
        for provider in providers:
            for key in provider.reviewed_exact_keys:
                _require(key not in seen, f"multiple providers claim the same reviewed exact ICPN: {key}")
                seen.add(key)
                normalized_key = (key[0].strip().casefold(), key[1].strip().casefold())
                row = self._record_by_key.get(normalized_key)
                _require(row is not None, f"reviewed exact ICPN missing from canonical identity store: {key}")
                _require(
                    row.identity_state == IDENTIFIED,
                    f"Programming Qualification lacks IDENTIFIED exact ICPN prerequisite: {key}",
                )
        for physical_key in self._physical_compatibility.exact_keys:
            row = self._identity_by_key.get(physical_key)
            _require(row is not None, f"L3 configuration lacks admitted exact ICPN: {physical_key}")
            matching = [
                provider for provider in providers
                if provider.lookup(row.vendor, row.identifier) is not None
            ]
            _require(len(matching) == 1
                     and matching[0].describe(row.vendor, row.identifier).get("software_state") == "SUPPORTED",
                     f"L3 configuration requires SUPPORTED L2 provider: {physical_key}")
        for anchor_id, anchor in self._family_ready.anchors.items():
            matching = [
                (key, configuration)
                for key in self._physical_compatibility.exact_keys
                for configuration in self._physical_compatibility.verified_for(*key)
                if configuration["configuration_id"] == anchor_id
                and configuration["verification_type"] == "PPU_SITE"
            ]
            _require(len(matching) == 1, f"Family Ready anchor lacks a unique direct PPU HIL PASS: {anchor_id}")
            key, configuration = matching[0]
            provider = anchor["provider"]
            _require(configuration["identity"]["manufacturer"] == anchor["manufacturer"]
                     and configuration["identity"]["icpn"].startswith(anchor["series"])
                     and configuration["engine"]["provider_id"] == provider["provider_id"]
                     and configuration["engine"]["provider_version"] == provider["version"]
                     and configuration["engine"]["target_config"] == provider["target_config"].removeprefix("tcl/"),
                     f"Family Ready anchor/provider/series mismatch: {anchor_id}")
        for family_key in self._family_ready.exact_keys:
            row = self._identity_by_key.get(family_key)
            _require(row is not None, f"Family Ready lacks admitted exact ICPN: {family_key}")
            matching = [
                provider for provider in providers
                if provider.lookup(row.vendor, row.identifier) is not None
            ]
            _require(len(matching) == 1, f"Family Ready requires one reviewed L2 Provider: {family_key}")
            raw = matching[0].describe(row.vendor, row.identifier)
            derived = self._family_ready.for_exact(row.vendor, row.identifier)
            assert derived is not None
            program = raw.get("programming") or {}
            flash = program.get("flash_geometry") or {}
            authority = derived["provider"]
            _require(raw.get("software_state") == "SUPPORTED"
                     and all((raw.get("provider") or {}).get(field) == authority[field]
                             for field in ("provider_id", "target_config", "flash_driver"))
                     and (raw.get("provider") or {}).get("version") == authority["version"]
                     and program.get("programming_profile_id") == derived["programming_profile_id"]
                     and flash.get("erase_unit_bytes") == derived["erase_unit_bytes"]
                     and not self._physical_compatibility.verified_for(row.vendor, row.identifier),
                     f"Family Ready requires matching SUPPORTED L2 profile and no fake/duplicate direct HIL: {family_key}")

    def _candidate_for(self, row: DeviceCatalogRecord) -> dict[str, Any] | None:
        candidates = [provider.lookup(row) for provider in self._candidate_registries]
        matching = [candidate for candidate in candidates if candidate is not None]
        _require(
            len(matching) <= 1,
            f"multiple candidate routes for {row.vendor}/{row.identifier}; review required",
        )
        return matching[0] if matching else None

    def _identity_record(self, manufacturer: str, exact_icpn: str):
        if not isinstance(manufacturer, str) or not isinstance(exact_icpn, str):
            return None
        return self._identity_by_key.get((manufacturer.strip().casefold(), exact_icpn.strip().casefold()))

    @staticmethod
    def _unknown(identity_state: str, *, has_programming_route: bool = False) -> dict[str, Any]:
        identified = identity_state == IDENTIFIED
        level = 1 if identified and has_programming_route else (0 if identified else None)
        level_state = (
            CATALOG_LEVEL_CANDIDATE if level == 1
            else CATALOG_LEVEL_DISCOVERED if level == 0
            else None
        )
        return {
            "schema_version": "2.0.0",
            "registry_id": None,
            "state": "UNKNOWN",
            "reviewed": False,
            "identity_state": identity_state,
            "catalog_level": level,
            "catalog_level_state": level_state,
            "provider": None,
            "operations": {},
            "programming": None,
            "selector_visible": level is not None and level >= 1,
            "job_selectable": False,
            "execution_authorized": False,
            "installed_runtime_attested": False,
            "hardware_runtime_ready": False,
            "physical_programming_qualified": False,
            "ppu_ready": False,
            "socket_ready": False,
            "ppu_readiness_source": None,
            "family_ready": None,
            "verified_configurations": [],
        }

    def describe(self, manufacturer: str, exact_icpn: str) -> dict[str, Any]:
        row = self._identity_record(manufacturer, exact_icpn)
        if row is None:
            return self._unknown("NOT_IDENTIFIED")

        reviewed = [
            provider
            for provider in self._providers
            if provider.lookup(manufacturer, exact_icpn) is not None
        ]
        _require(
            len(reviewed) <= 1,
            f"ambiguous reviewed Programming Providers for {manufacturer}/{exact_icpn}",
        )
        if not reviewed:
            candidate = self._candidate_for(row)
            has_programming_route = (
                (row.mapping_status == "mapped" and bool(row.target_config))
                or candidate is not None
            )
            result = self._unknown(
                IDENTIFIED,
                has_programming_route=has_programming_route,
            )
            if candidate is not None:
                result["state"] = "CANDIDATE"
                result["route_evidence"] = "backend_candidate_registry"
            return result

        raw = reviewed[0].describe(manufacturer, exact_icpn)
        state = raw.get("software_state")
        _require(state in PROGRAMMING_STATES, f"invalid provider state for {manufacturer}/{exact_icpn}: {state!r}")
        programmable = state == "SUPPORTED"
        configurations = self._physical_compatibility.verified_for(manufacturer, exact_icpn)
        _require(programmable or not configurations,
                 f"L3 evidence cannot promote non-SUPPORTED exact ICPN: {manufacturer}/{exact_icpn}")
        _require(not configurations or all(
            item["identity"]["package"] == row.package
            and item["identity"]["pin_count"] == row.pin_count
            and item["engine"]["provider_id"] == (raw.get("provider") or {}).get("provider_id")
            and item["engine"]["provider_version"] == (raw.get("provider") or {}).get("version")
            for item in configurations
        ), f"L3 configuration/package/provider mismatches L2 authority: {manufacturer}/{exact_icpn}")
        ppu_ready = any(item["verification_type"] == "PPU_SITE" for item in configurations)
        socket_ready = any(item["verification_type"] == "SOCKET_ADAPTER" for item in configurations)
        family = self._family_ready.for_exact(manufacturer, exact_icpn)
        _require(family is None or (programmable and not configurations),
                 f"invalid Family Ready overlap or L2 state: {manufacturer}/{exact_icpn}")
        ppu_source = "DIRECT_HIL" if ppu_ready else ("FAMILY_DERIVED" if family else None)
        ppu_ready = ppu_ready or family is not None
        verified = programmable and (ppu_ready or socket_ready)
        return {
            "schema_version": "2.0.0",
            "registry_id": raw.get("registry_id"),
            "state": state,
            "reviewed": bool(raw.get("reviewed")),
            "identity_state": IDENTIFIED,
            "catalog_level": 3 if verified else (2 if programmable else 1),
            "catalog_level_state": (
                CATALOG_LEVEL_VERIFIED if verified else
                CATALOG_LEVEL_PROGRAMMABLE if programmable else CATALOG_LEVEL_CANDIDATE
            ),
            "provider": deepcopy(raw.get("provider")),
            "operations": deepcopy(raw.get("operations", {})),
            "programming": deepcopy(raw.get("programming")),
            "qualification_gaps": deepcopy(raw.get("qualification_gaps", [])),
            "selector_visible": True,
            "job_selectable": programmable,
            "execution_authorized": False,
            "installed_runtime_attested": bool(raw.get("installed_runtime_attested", False)),
            "hardware_runtime_ready": bool(raw.get("hardware_runtime_ready", False)),
            "physical_programming_qualified": bool(raw.get("physical_programming_qualified", False)),
            "ppu_ready": ppu_ready,
            "socket_ready": socket_ready,
            "ppu_readiness_source": ppu_source,
            "family_ready": family,
            "verified_configurations": configurations,
        }

    def state_for(self, manufacturer: str, exact_icpn: str) -> str:
        return str(self.describe(manufacturer, exact_icpn)["state"])

    @cached_property
    def summary(self) -> dict[str, Any]:
        reviewed_keys: set[tuple[str, str]] = set()
        supported_keys: set[tuple[str, str]] = set()
        for provider in self._providers:
            for manufacturer, exact_icpn in provider.reviewed_exact_keys:
                key = (manufacturer, exact_icpn)
                reviewed_keys.add(key)
                if provider.describe(manufacturer, exact_icpn).get("software_state") == "SUPPORTED":
                    supported_keys.add(key)

        discovered_keys = {
            (row.vendor, row.identifier)
            for row in self._catalog.records
            if row.identity_state == IDENTIFIED
        }
        route_keys = {
            (row.vendor, row.identifier)
            for row in self._catalog.records
            if row.identity_state == IDENTIFIED
            and (
                (row.mapping_status == "mapped" and bool(row.target_config))
                or self._candidate_for(row) is not None
            )
        } | reviewed_keys
        level0_only = len(discovered_keys - route_keys)
        level1_only = len(route_keys - supported_keys)
        level3_keys = {
            key for key in supported_keys
            if self.describe(*key)["catalog_level"] == 3
        }
        family_ready_count = sum(
            self.describe(*key)["ppu_readiness_source"] == "FAMILY_DERIVED"
            for key in level3_keys
        )
        level2_only = len(supported_keys - level3_keys)
        return {
            "provider_count": len(self._providers),
            "reviewed_exact_icpns": len(reviewed_keys),
            "catalog_level_0_or_higher_discovered_exact_icpns": len(discovered_keys),
            "catalog_level_0_only_exact_icpns": level0_only,
            "catalog_level_1_or_higher_exact_icpns": len(route_keys),
            "catalog_level_2_programmable_exact_icpns": len(supported_keys),
            "catalog_level_3_verified_exact_icpns": len(level3_keys),
            "catalog_level_3_direct_hil_exact_icpns": len(level3_keys) - family_ready_count,
            "catalog_level_3_family_ready_exact_icpns": family_ready_count,
            "catalog_level_counts": {
                "0": level0_only,
                "1": level1_only,
                "2": level2_only,
                "3": len(level3_keys),
            },
            "selector_visibility_rule": "CATALOG_LEVEL_1_OR_HIGHER",
            "job_picker_rule": "CATALOG_LEVEL_2_OR_HIGHER",
            "execution_authorized_by_catalog_projection": False,
        }


@lru_cache(maxsize=1)
def get_default_programming_qualification_registry() -> ProgrammingQualificationRegistry:
    catalog = get_default_device_catalog()
    providers: list[ProgrammingQualificationProvider] = []
    openocd = get_default_openocd_software_qualification_registry()
    if openocd is not None:
        providers.append(openocd)
    nxp_kl25 = get_default_nxp_kl25_qualification_provider()
    if nxp_kl25 is not None:
        providers.append(nxp_kl25)
    stm32f0 = get_default_stm32f0_qualification_provider()
    if stm32f0 is not None:
        providers.append(stm32f0)
    stm32g0 = get_default_stm32g0_qualification_provider()
    if stm32g0 is not None:
        providers.append(stm32g0)
    stm32f4 = get_default_stm32f4_qualification_provider()
    if stm32f4 is not None:
        providers.append(stm32f4)
    stm32f2 = get_default_stm32f2_qualification_provider()
    if stm32f2 is not None:
        providers.append(stm32f2)
    stm32f3 = get_default_stm32f3_qualification_provider()
    if stm32f3 is not None:
        providers.append(stm32f3)
    stm32f7 = get_default_stm32f7_qualification_provider()
    if stm32f7 is not None:
        providers.append(stm32f7)
    stm32g4 = get_default_stm32g4_qualification_provider()
    if stm32g4 is not None:
        providers.append(stm32g4)
    from plasma_web.runtime_evidence_root import default_runtime_evidence_root, source_files_available
    root = default_runtime_evidence_root()
    if source_files_available(root, (_L4_PACKET, _L4_CATALOG, _L4_ENGINE, _L4_ARTIFACTS)):
        assert root is not None
        providers.append(_Stm32L4QualificationProvider(catalog, root))
    if source_files_available(root, (_LPC_PACKET, _LPC_L1, _LPC_RECEIPT, _L4_ENGINE, _L4_ARTIFACTS)):
        assert root is not None
        providers.append(_NxpLpc111xQualificationProvider(catalog, root))
    if source_files_available(root, (_H7_AUDIT, _H7_B2, _H7_CATALOG, _L4_ENGINE, _L4_ARTIFACTS)):
        assert root is not None
        providers.append(_Stm32H7QualificationProvider(catalog, root))
    if source_files_available(root, (_S32K146_PACKET, _S32K146_PRIOR, _L4_ENGINE, _L4_ARTIFACTS)):
        assert root is not None
        providers.append(_NxpS32k146SourceOnlyProvider(catalog, root))
    return ProgrammingQualificationRegistry(
        catalog,
        tuple(providers),
        candidate_registry=get_default_backend_candidate_registry(),
        candidate_registries=(
            admitted_saml1x_official_programming_routes(catalog),
            admitted_pic32mx_openocd_devid_routes(catalog),
            admitted_nxp_mcxa_official_programming_routes(catalog),
            admitted_nxp_s12xe_programming_routes(catalog),
            admitted_nxp_s12g_programming_routes(catalog),
            admitted_nxp_mpc5604b_programming_routes(catalog),
            admitted_nxp_s12p_programming_routes(catalog),
            admitted_nxp_s12xs_programming_routes(catalog),
            admitted_nxp_k10_programming_routes(catalog),
            admitted_nxp_mpc5602b_programming_routes(catalog),
            admitted_nxp_mpc5603b_programming_routes(catalog),
            admitted_nxp_mpc5746c_programming_routes(catalog),
            admitted_nxp_mpc5748g_programming_routes(catalog),
            admitted_nxp_mpc5607b_programming_routes(catalog),
            admitted_nxp_mpc5605bk_programming_routes(catalog),
            admitted_nxp_mpc5606bk_programming_routes(catalog),
            admitted_nxp_mpc5602d_programming_routes(catalog),
            admitted_nxp_mpc5604c_programming_routes(catalog),
        ),
        physical_compatibility=get_default_physical_compatibility_registry(),
        family_ready=get_default_family_ready_registry(),
    )
