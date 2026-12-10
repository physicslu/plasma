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
from catalog.qualification.nxp_kl25_qualification import (
    get_default_nxp_kl25_qualification_provider, get_default_nxp_kl25_source_only_provider,
)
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
from catalog.qualification.route_evidence_admission import AdmittedRouteCandidateRegistry, RouteEvidence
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


# Bounded engineering-only MPC5747C L1 route; not shipped, no PLASMA backend.
_MPC5747C_IDENTITY_URL = "https://www.nxp.com/products/MPC574xB-C-G?tab=Package_Quality_Tab"
_MPC5747C_CODE_FLASH_GUIDE = "https://www.nxp.com/docs/en/data-sheet/MPC5748G.pdf"
_MPC5747C_ROUTE_URL = "https://www.pemicro.com/downloads/flash_algorithm/FlashAlgorithms_Internal_FREESCALE_QORIVVAP.cfm"
_MPC5747C_PROVIDER_ID = "pemicro-progppcnexus-qorivva-jtag-research"
_MPC5747C_IDENTITY_SHA256 = "fb09abdb190065d181ca0e7f6a9126debc2370fb6eadbf64941af4c2227fc1f4"
_MPC5747C_ROUTE_SHA256 = "599829de9798cf468f9e457e7a5a9e47e0b4c1dd6b5f5e6dcc935d8891bc28b2"
_MPC5747C_CODE_FLASH_GUIDE_SHA256 = "d95f949afca18b9bc7048ac66009128419d0a0d8499389c64972bdefe0b3c6e9"
_MPC5747C_COHORT_SHA256 = "e97804f0e8f80352b69ebd25a92dec54e715a5830a29b6c62983f57a6470e36e"
_MPC5747C_SOURCE_TYPE = "official_nxp_exact_material_and_reviewed_pemicro_cflash"
# Tool publisher's version is retained exactly, including its marker if present.
_MPC5747C_ALGORITHMS = {
    "MPC5747C": ('NXP_MPC5747C_4MB_CFlash.pcp', '1.00', 3584),
}


def admitted_nxp_mpc5747c_programming_routes(catalog: DeviceCatalog) -> AdmittedRouteCandidateRegistry:
    rows = sorted(
        (r for r in catalog.records if (r.vendor, r.family) == ("NXP", "MPC5747C")),
        key=lambda row: row.identifier,
    )
    if not rows:
        return AdmittedRouteCandidateRegistry(catalog, ())
    if len(rows) != 15 or len({row.identifier for row in rows}) != 15:
        raise DeviceCatalogIntegrityError("MPC5747C admission: exact 15-row cohort drifted")

    reviewed = []
    exact_identity = []
    material_numbers = set()
    for row in rows:
        source = row.source_reference or ""
        base = row.base_device or ""
        algorithm = _MPC5747C_ALGORITHMS.get(base)
        material = re.search(r"Material/12NC ([0-9]{12}), Active;", source)
        point = "https://www.nxp.com/webapp/chemical-content/"
        if (
            algorithm is None or material is None or material[1] in material_numbers
            or row.mapping_status != "no_mapping" or row.target_config
            or row.source_type != _MPC5747C_SOURCE_TYPE or row.source_authority != _MPC5747C_IDENTITY_URL
            or f"manufacturer HTML SHA256 {_MPC5747C_IDENTITY_SHA256};" not in source
            or f"basePartNumber={base};" not in source
            or point not in source or _MPC5747C_CODE_FLASH_GUIDE not in source
            or row.package not in {"HLQFP176", "LBGA324", "LBGA256"}
            or row.pin_count != re.search(r"[0-9]+$",row.package)[0]
            or row.flash_size != f"{algorithm[2]} KiB"
            or not re.match(r"^SPC?5747C[A-Z0-9]+$", row.identifier)
        ):
            raise DeviceCatalogIntegrityError("MPC5747C admission: identity or route drift: " + row.identifier)
        material_numbers.add(material[1])
        exact_identity.append("|".join((row.identifier, base, row.package or "", row.flash_size, source)))
        reviewed.append(RouteEvidence(
            manufacturer="NXP", exact_icpn=row.identifier, base_device=base,
            identity_source=_MPC5747C_IDENTITY_URL, identity_sha256=_MPC5747C_IDENTITY_SHA256,
            base_device_source=source,
            provider_id=_MPC5747C_PROVIDER_ID, provider_version=algorithm[1],
            provider_source_commit="", route_kind="OFFICIAL_PATH",
            route_source_path=_MPC5747C_ROUTE_URL, route_source_blob="", route_source_sha256=_MPC5747C_ROUTE_SHA256,
            applicability="VERIFIED_BASE_DEVICE",
            applicability_source=(
                f"PEmicro official PROGPPCNEXUS / Qorivva JTAG: {algorithm[0]} {algorithm[1]}; "
                f"{algorithm[2]} KiB normal on-chip Code Flash of {base}; "
                f"NXP MPC5747C Data Sheet Table 2, ordinary code blocks 0–13 {_MPC5747C_CODE_FLASH_GUIDE} SHA256 {_MPC5747C_CODE_FLASH_GUIDE_SHA256}. "
                "Not an OpenOCD mapping; excludes Data Flash, EEPROM, external Flash, OTP, TestFlash, shadow and protected regions."
            ),
        ))
    if hashlib.sha256("\n".join(exact_identity).encode()).hexdigest() != _MPC5747C_COHORT_SHA256:
        raise DeviceCatalogIntegrityError("MPC5747C admission: reviewed identity custody digest drift")
    return AdmittedRouteCandidateRegistry(catalog, tuple(reviewed))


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
_LPC_SUPPLEMENT = "data/device-catalog/research/nxp-lpc111x-remaining-l2-source-only-v1.json"
_LPC_SUPPLEMENT_BLOB = "1afcea6af67afb3ca4f45c653cb30db31e327d43"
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
        self._supplement_keys: set[str] = set()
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
        # Preserve the original #1705 qualification and NoInit inputs.
        if (root / _LPC_SUPPLEMENT).is_file():
            delta = load(_LPC_SUPPLEMENT, _LPC_SUPPLEMENT_BLOB)
            _require(delta["schema"] == "plasma.nxp.lpc111x.l2-exact-supplement.v1"
                     and delta["status"] == data["status"]
                     and delta["prior_snapshot"] == _LPC_PACKET
                     and delta["source_commit"] == _LPC_SOURCE
                     and delta["provider_source_lock_id"] == _LPC_LOCK
                     and delta["target_cfg"] == _LPC_CFG and delta["driver"] == "lpc2000"
                     and delta["operations"] == packet["operations"]
                     and delta["execution_authorized"] is delta["physical_programming_qualified"] is False
                     and delta["promoted"] == len(delta["rows"]) == 3,
                     "LPC111x exact supplement boundaries")
            excluded = {e["icpn"] for e in delta["xl_rows"]}
            _require(excluded == set(source) - non_xl and len(excluded) == delta["xl_retained"] == 34
                     and all(e["disposition"] == "RETAIN_L1_ROM1"
                             and e["part_ids"] == source[e["icpn"]]["part_ids"] for e in delta["xl_rows"]),
                     "LPC111x XL remains L1")
            for e in delta["rows"]:
                key = e["icpn"]
                exact = catalog.resolve("NXP", key)
                parent = source[key]
                sram = e["working_sram"]
                small = e["base_device"] == "LPC1110FD20"
                capacity = 1024 if small else 2048
                pin = packet["pin_profiles"][e["pin_profile"]]
                _require(key in _LPC_HOLD and key not in self._supplement_keys
                         and exact is not None and exact.production_admitted and exact.identity_state == "IDENTIFIED"
                         and exact.family == "LPC111X" and exact.target_config == _LPC_CFG
                         and exact.base_device == parent["base_device"] == e["base_device"]
                         and exact.package == parent["package"] and int(exact.pin_count or 0) == parent["pin_count"]
                         and exact.flash_size == f'{e["flash_kib"]} KiB' and e["flash_kib"] == parent["flash_kib"]
                         and e["nxp_12nc"] == parent["nxp_12nc"] and e["nxp_12nc"] in exact.source_reference
                         and e["official_material_url"] == parent["exact_material_url"]
                         and e["official_material_url"] in exact.source_reference
                         and e["part_ids"] == e["official_iap_part_ids"] == parent["part_ids"]
                         and e["disposition"] == "SUPPORTED_SOURCE_ONLY" and not e["l2_gaps"]
                         and e["pin_mapping_status"] == "EXACT_OEM_BASE_PACKAGE_CROSSWALK"
                         and all(pin[k] for k in ("SWCLK", "SWDIO", "RESET", "VDD", "VSS"))
                         and e["revision_scope"] == (["A"] if small else ["A", "B", "C"])
                         and e["sram_kib"] * 1024 == capacity == sram["physical_bytes"]
                         and sram["base"] == 0x10000000 and sram["configured_bytes"] == 1024
                         and sram["probe_bytes"] == 260 and sram["program_iap_frame_bytes"] == 180
                         and sram["program_buffer_bytes"] == 512
                         and sram["highest_normal_allocation_end_exclusive"] == 692
                         and 692 <= sram["rom_tail_start"] == capacity - sram["rom_tail_bytes"]
                         and sram["rom_tail_bytes"] == 32,
                         "LPC111x supplement exact applicability: " + key)
                self._entries[("NXP", key)] = e
                self._supplement_keys.add(key)
            _require(self._supplement_keys == _LPC_HOLD, "LPC111x supplemental exact set")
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
        constraints = list(data["constraints"])
        if exact_icpn in getattr(self, "_supplement_keys", ()):
            constraints[0] = "Official exact IAP CMD54 Part ID and auto-probed geometry agree; a direct DEVICE_ID read is not used."
            constraints[2] = ("Start with the 1 KiB work area unused: probe uses 260 B; program allocates 180+512 B "
                              "from SRAM base. Preserve top 32 B. No other working-area allocations or active app.")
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
                    "backend_constraints": [*constraints, "Reviewed Part ID: " + ", ".join(e["part_ids"]),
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


_LPC_U_PACKET = "data/device-catalog/research/nxp-lpc11ux-22-l2-source-only-v1.json"
_LPC_U_PACKET_BLOB = "18ef16c15e7cd02218e838adb22c01fdef8478d8"
_LPC_U_L1 = "data/device-catalog/research/nxp-lpc11uxx-22-l1-source-review-v1.json"
_LPC_U_L1_BLOB = "4c9ff760d945d5d6c1473435e46784aa0c675628"
_LPC_U_LOCK = "plasma-openocd-nxp-lpc11ux-5088-v1"


class _NxpLpc11uxSourceOnlyProvider(_NxpLpc111xQualificationProvider):
    """New exact LPC11Ux cohort, reusing the bounded LPC2000 projection only."""

    def __init__(self, catalog: DeviceCatalog, root: Path) -> None:
        def locked(path, expected=None):
            raw = (root / path).read_bytes()
            if expected is not None:
                _require(hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
                         == expected, "LPC11Ux source lock drift: " + path)
            return json.loads(raw)

        packet = locked(_LPC_U_PACKET, _LPC_U_PACKET_BLOB)
        prior = locked(_LPC_U_L1, _LPC_U_L1_BLOB)
        engine = locked(_L4_ENGINE)["upstream"]
        artifact = locked(_L4_ARTIFACTS)["artifacts"]
        cfg = packet["scope"]
        _require(packet["schema"] == "plasma.nxp.lpc11ux.l2-source-only-v1"
                 and packet["status"] == "REVIEWED_SOURCE_ONLY"
                 and packet["provider_source_lock_id"] == _LPC_U_LOCK
                 and packet["source_l1"] == _LPC_U_L1
                 and packet["source_commit"] == prior["source_commit"] == engine["commit"] == _LPC_SOURCE
                 and packet["target_cfg"] == prior["target_cfg"] == _LPC_CFG
                 and packet["helper"] == prior["helper"] == "tcl/target/lpc1xxx.cfg"
                 and packet["transport"] == "SWD" and packet["flash_driver"] == "lpc2000"
                 and packet["execution_authorized"] is packet["hardware_programming_qualified"] is False
                 and (cfg["erase_bytes"], cfg["program_bytes"], cfg["work_area_bytes"], cfg["program_peak_bytes"],
                      cfg["probe_bytes"], cfg["rom_reserved_tail_bytes"], cfg["clock_khz"]) == (4096, 256, 1024, 692, 260, 32, 12000)
                 and tuple(packet["source_operations"]) == ("probe", "erase", "program", "read", "verify")
                 and all(packet["source_operations"].values()),
                 "LPC11Ux exact source-only boundary")
        source = {e["icpn"]: e for e in prior["rows"]}
        rows = packet["rows"]
        _require(len(source) == len(rows) == len({i["icpn"] for i in rows}) == 22
                 and set(source) == {i["icpn"] for i in rows} and "LPC11U24FHI33/301Y" not in source,
                 "LPC11Ux exact cohort boundary")
        self._entries = {}
        for e in rows:
            key = e["icpn"]
            parent = source[key]
            part = catalog.resolve("NXP", key)
            rev, excluded, ram = {
                "LPC11U1x": (["B"], ["A"], (4,)),
                "LPC11U2x": (["B"], [], (6, 8)),
                "LPC11U3x": (["A"], [], (8,)),
            }[e["subfamily"]]
            _require(part is not None and part.production_admitted and part.identity_state == "IDENTIFIED"
                     and part.family == parent["family"] == e["family"] and part.target_config == _LPC_CFG
                     and part.base_device == parent["base_device"] == e["base_device"]
                     and part.package == parent["package"] == e["package"]
                     and int(part.pin_count or 0) == parent["pin_count"] == e["pin_count"]
                     and part.flash_size == f'{e["flash_kib"]} KiB' and e["flash_kib"] == parent["flash_kib"]
                     and e["flash_kib"] in (16, 24, 32, 40, 48, 64, 96) and e["sector_kib"] == parent["sector_kib"] == 4
                     and e["nxp_12nc"] == parent["nxp_12nc"] and e["nxp_12nc"] in part.source_reference
                     and e["exact_material_url"] == parent["exact_material_url"]
                     and e["exact_material_url"] in part.source_reference
                     and e["part_ids"] == parent["part_ids"]
                     and e["primary_sram_kib"] in ram and e["revision_scope"] == rev
                     and e["not_admitted_revisions"] == excluded and bool(e["revision_limit"])
                     and e["lifecycle"] == parent["lifecycle"] == "Active"
                     and e["disposition"] == "SUPPORTED_SOURCE_ONLY" and e["actual_hardware_evidence"] is False
                     and all(e["official_pinout"][x] for x in ("RESET", "SWCLK", "SWDIO", "VDD", "VSS")),
                     "LPC11Ux exact applicability: " + key)
            self._entries[("NXP", key)] = e
        self._data = {"required_operations": list(packet["source_operations"]),
                      "electrical": deepcopy(packet["electrical"]), "blocked_operations": list(packet["excluded"]),
                      "constraints": list(packet["constraints"])}
        self._provider = {"provider_id": "plasma-openocd", "version": engine["version"],
                          "source_commit": _LPC_SOURCE, "runtime_id": artifact["x86_64"]["engine_id"],
                          "target_config": _LPC_CFG, "flash_driver": "lpc2000"}

    def describe(self, manufacturer, exact_icpn):
        result = super().describe(manufacturer, exact_icpn)
        if (manufacturer, exact_icpn) not in self._entries:
            return result
        item = self._entries[(manufacturer, exact_icpn)]
        result["registry_id"] = _LPC_U_LOCK
        program = result["programming"]
        program["programming_profile_id"] = "nxp-lpc11ux-iap-source-v1"
        program["memory_geometry_profile_id"] = f'nxp-lpc11ux-{item["flash_kib"]}kib-v1'
        program["backend_constraints"].append(item["revision_limit"])
        return result


_S32K144_PACKET = "data/device-catalog/research/nxp-s32k144-26-l2-source-only-v1.json"
_S32K144_PRIOR = "data/device-catalog/research/nxp-s32k144-26-l1-source-review-v1.json"
_S32K144_BLOB = "eacb6355032fe974900bb5cc5cb67f524095efbc"
_S32K144_LOCK = "plasma-openocd-nxp-s32k144-5088-v1"
_S32K144_CFG = "tcl/target/s32k.cfg"


class _NxpS32k144SourceOnlyProvider:
    """Exact 0N57U P-Flash applicability; never an executable backend."""

    def __init__(self, catalog: DeviceCatalog, root: Path):
        def load(path, blob):
            raw = (root / path).read_bytes()
            _require(hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest() == blob,
                     "S32K144 source lock drift: " + path)
            return json.loads(raw)

        q = load(_S32K144_PACKET, _S32K144_BLOB)
        prior, engine, artifact = (load(p, q["repo_locks"][p]) for p in (_S32K144_PRIOR, _L4_ENGINE, _L4_ARTIFACTS))
        self._entries = {}
        self._packet = q
        route, flash, electrical = (q[k] for k in ("route", "flash", "electrical"))
        _require(q["status"] == "REVIEWED_SOURCE_ONLY" and q["registry_id"] == _S32K144_LOCK
                 and q["source_commit"] == prior["source_commit"] == engine["upstream"]["commit"] == _LPC_SOURCE
                 and route["target_config"] == prior["target_cfg"] == _S32K144_CFG
                 and route["helper"] == prior["helper"] and route["driver"] == prior["driver"]
                 and route["transport"] == "SWD" and route["adapter_khz"] == 1000
                 and q["execution_authorized"] is q["physical_programming_qualified"]
                    is q["installed_runtime_attested"] is False
                 and tuple(q["ops"]) == ("probe", "erase", "program", "read", "verify") and all(q["ops"].values())
                 and (flash["qualified_start"], flash["qualified_end_exclusive"], flash["sector_bytes"],
                      flash["program_unit_bytes"], flash["staging_max_bytes"], flash["banks"])
                    == (4096, 524288, 4096, 16, 512, 1)
                 and electrical["requires_documented_normal_run_clock"] is True
                 and (electrical["flash_clock_min_mhz"], electrical["flash_clock_max_mhz"]) == (25, 26.67)
                 and q["silicon"] == {"sdid_match": "0x14400000", "sdid_mask": "0xFFF00000",
                                      "revid": 1, "mask_marking": "0N57U"}
                 and all(q["pinned_sources"][path]["sha256"] == prior["archive_sha256"][path]
                         for path in (_S32K144_CFG, route["helper"], route["driver"])),
                 "S32K144 common bounded normal scope")
        parents = {p["icpn"]: p for p in prior["rows"]}
        _require(len(parents) == len(q["rows"]) == len({p["icpn"] for p in q["rows"]}) == 26
                 and len({p["nxp_12nc"] for p in q["rows"]}) == 26, "S32K144 exact cohort size")
        package_ids = {"LQFP48": 2, "LQFP64": 3, "LQFP100": 4, "LBGA100": 8}
        for p in q["rows"]:
            key = p["icpn"]
            b = parents[key]
            r = catalog.resolve("NXP", key)
            _require(r is not None and r.production_admitted and r.identity_state == "IDENTIFIED"
                     and r.family == r.base_device == b["base_device"] == p["base_device"] == "S32K144"
                     and r.target_config == _S32K144_CFG and r.mapping_status == "mapped"
                     and r.package == p["package"] == b["package"]
                     and int(r.pin_count or 0) == p["pin_count"] == b["pin_count"]
                     and r.flash_size == f'{b["flash_kib"]} KiB' == "512 KiB"
                     and p["nxp_12nc"] == b["nxp_12nc"] and p["nxp_12nc"] in r.source_reference
                     and p["exact_material_url"] == b["exact_material_url"]
                     and p["exact_material_url"] in r.source_reference
                     and p["revision"] == {"revid_expected": 1, "mask_marking": "0N57U",
                                           "package_field": package_ids[p["package"]]}
                     and p["lifecycle"] == b["lifecycle"] == "Active" and p["pcn_0n57u_row"] > 0
                     and p["source_only"] is True and bool(p["exact_pin_map"]),
                     "S32K144 exact applicability: " + key)
            self._entries[("NXP", key)] = p
        self._provider = {"provider_id": "plasma-openocd", "version": engine["upstream"]["version"],
                          "source_commit": _LPC_SOURCE, "runtime_id": artifact["artifacts"]["x86_64"]["engine_id"],
                          "target_config": _S32K144_CFG, "flash_driver": "kinetis"}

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
        return {"schema_version": "1.0.0", "registry_id": _S32K144_LOCK,
                "software_state": "SUPPORTED", "reviewed": True, "provider": dict(self._provider),
                "operations": {op: {"state": "SUPPORTED", "scope": "host_only_source_review"} for op in p["ops"]},
                "programming": {"programming_profile_id": "nxp-s32k144-ftfc-source-v1",
                    "memory_geometry_profile_id": "nxp-s32k144-512kib-above-fcf-v1",
                    "debug_transport": ["SWD"],
                    "electrical": {"vdd_programming_v": {"min": 3.0, "max": 3.6},
                                   "external_vpp_required": False, "swd_io_supply": "VDD",
                                   "swd_probe_level_must_match_supply": True},
                    "flash_geometry": {"main_flash_start": f"0x{start:08X}", "main_flash_size_bytes": end - start,
                        "erase_unit": "sector", "erase_unit_bytes": 4096, "program_unit": "section_phrase_pair",
                        "program_unit_bytes": 16, "variants": [{"bank_mode": "single", "sectors": [
                            {"address": f"0x{offset:08X}", "size_bytes": 4096, "bank": 1,
                             "logical_index": offset // 4096} for offset in range(start, end, 4096)]}]},
                    "blocked_operations": list(p["excluded"]),
                    "backend_constraints": [*p["constraints"],
                        f"Exact material {row['nxp_12nc']}; SIM_SDID package field {row['revision']['package_field']}."]},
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


_LPC81_PACKET = "data/device-catalog/research/nxp-lpc81x-7-l2-source-only-v1.json"
_LPC81_BLOB = "9b9ccf534df94eba18d907ce1be900e91c254346"
_LPC81_PRIOR = "data/device-catalog/research/nxp-lpc81x-8-commercial-l1-v1.csv"
_LPC81_ORIGIN = "data/device-catalog/research/nxp-8-lpc81x-phase1-official-material-v1.csv"
_LPC81_CFG = "tcl/target/lpc8xx.cfg"
_LPC81_LOCK = "plasma-openocd-nxp-lpc81x-5088-v1"


class _NxpLpc81xSourceOnlyProvider(_NxpLpc111xQualificationProvider):
    """Ordinary LPC811/LPC812 ROM IAP; exact part IDs, no implicit alias/admission."""

    def __init__(self, catalog: DeviceCatalog, root: Path):
        def locked(path, expected):
            raw = (root / path).read_bytes()
            actual = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
            _require(actual == expected, "LPC81x source lock drift: " + path)
            return raw

        p = json.loads(locked(_LPC81_PACKET, _LPC81_BLOB))
        locks = p["repo_locks"]
        prior = {r["icpn"]: r for r in csv.DictReader(locked(_LPC81_PRIOR, locks[_LPC81_PRIOR]).decode().splitlines())}
        original = {r["icpn"]: r for r in csv.DictReader(locked(_LPC81_ORIGIN, locks[_LPC81_ORIGIN]).decode().splitlines())}
        engine = json.loads(locked(_L4_ENGINE, locks[_L4_ENGINE]))["upstream"]
        artifacts = json.loads(locked(_L4_ARTIFACTS, locks[_L4_ARTIFACTS]))["artifacts"]
        scope = p["scope"]
        _require(p["status"] == "REVIEWED_SOURCE_ONLY" and p["registry_id"] == _LPC81_LOCK
                 and p["source_commit"] == engine["commit"] == _LPC_SOURCE
                 and (p["target_config"], p["helper"], p["driver"], p["transport"])
                    == (_LPC81_CFG, "tcl/target/lpc1xxx.cfg", "src/flash/nor/lpc2000.c", "SWD")
                 and (scope["start"], scope["erase_unit_bytes"], scope["program_transfer_bytes"],
                      scope["device_min_write_alignment"], scope["work_area_bytes"], scope["peak_ram_bytes"],
                      scope["reserved_ram_tail_bytes"], scope["clock_khz"]) == (1024, 1024, 256, 64, 1024, 516, 32, 12000)
                 and scope["vdd_v"] == [3.0, 3.6] and scope["temperature_c"] == [0, 85]
                 and tuple(p["operations"]) == ("probe", "erase", "program", "read", "verify")
                 and all(p["operations"].values())
                 and p["execution_authorized"] is p["installed_runtime_attested"]
                    is p["physical_programming_qualified"] is False, "LPC81x bounded source-only scope")
        self._entries = {}
        self._scope = scope
        self._data = {"required_operations": list(p["operations"]),
                      "electrical": {"vdd_programming_v": {"min": 3.0, "max": 3.6},
                                     "external_vpp_required": False, "swd_io_supply": "VDD",
                                     "swd_probe_level_must_match_supply": True},
                      "blocked_operations": p["excluded"], "constraints": p["constraints"]}
        part_ids = {"LPC811M001JDH16": "0x00008110", "LPC812M101JDH16": "0x00008120",
                    "LPC812M101JD20": "0x00008121", "LPC812M101JDH20": "0x00008122"}
        _require(len(prior) == len(original) == len(p["rows"]) == len({e["icpn"] for e in p["rows"]}) == 8
                 and len({e["nxp_12nc"] for e in p["rows"]}) == 8, "LPC81x distinct exact cohort")
        for e in p["rows"]:
            key = e["icpn"]
            b, a = prior[key], original[key]
            r = catalog.resolve("NXP", key)
            _require(r is not None and r.production_admitted and r.identity_state == "IDENTIFIED"
                     and r.family == b["family"] == "LPC81X" and r.target_config == _LPC81_CFG
                     and r.base_device == b["base_device"] == a["manufacturer_base"] == e["base_device"]
                     and r.package == b["package"] == a["package"] == e["package"]
                     and int(r.pin_count or 0) == int(b["pin_count"]) == e["pin_count"]
                     and r.flash_size == b["flash_size"] == f'{e["flash_kib"]} KiB'
                     and r.source_authority == e["manufacturer_url"]
                     and e["nxp_12nc"] == a["manufacturer_12nc"] and e["nxp_12nc"] in r.source_reference
                     and a["manufacturer_status"] == "Active"
                     and e["rom_revisions"] == ["1A/13.1", "2A/13.2", "4C/13.4"]
                     and e["sram_kib"] >= 2
                     and all(e["pinout"].get(pin) for pin in ("reset", "swdio", "swclk", "vdd", "vss")),
                     "LPC81x exact source applicability: " + key)
            if key == "LPC812M101JTB16X":
                _require(e["disposition"] == "HOLD_L1_ID_CONFLICT" and bool(p["hold_reason"]),
                         "LPC81x XSON16 ambiguous Part ID must remain L1")
                continue
            _require(e["disposition"] == "SUPPORTED_SOURCE_ONLY"
                     and e["target_id"] == part_ids.get(e["base_device"]),
                     "LPC81x exact Part ID: " + key)
            self._entries[("NXP", key)] = {**e, "part_ids": [e["target_id"]], "revision_scope": e["rom_revisions"]}
        _require(len(self._entries) == 7, "LPC81x seven reviewed exact parts")
        self._provider = {"provider_id": "plasma-openocd", "version": engine["version"],
                          "source_commit": _LPC_SOURCE, "runtime_id": artifacts["x86_64"]["engine_id"],
                          "target_config": _LPC81_CFG, "flash_driver": "lpc2000"}

    def describe(self, manufacturer, exact_icpn):
        result = super().describe(manufacturer, exact_icpn)
        e = self._entries.get((manufacturer, exact_icpn))
        if e is None:
            return result
        result["registry_id"] = _LPC81_LOCK
        program = result["programming"]
        unit = self._scope["erase_unit_bytes"]
        start, end = self._scope["start"], e["flash_kib"] * 1024
        program["programming_profile_id"] = "nxp-lpc81x-iap-source-v1"
        program["memory_geometry_profile_id"] = f'nxp-lpc81x-{e["flash_kib"]}kib-above-sector-zero-v1'
        program["flash_geometry"] = {"main_flash_start": f"0x{start:08X}", "main_flash_size_bytes": end - start,
                                    "erase_unit": "sector", "erase_unit_bytes": unit,
                                    "program_unit": "iap_copy", "program_unit_bytes": self._scope["program_transfer_bytes"],
                                    "variants": [{"bank_mode": "single", "sectors": [
                                        {"address": f"0x{offset:08X}", "size_bytes": unit,
                                         "bank": 1, "logical_index": offset // unit}
                                        for offset in range(start, end, unit)]}]}
        return result


_LPC_U24_PACKET = "data/device-catalog/research/nxp-lpc11u24-1-l2-source-only-v1.json"
_LPC_U24_BLOB = "c0cc975fd73fce86bd0eee70a064f91da4b501cb"
_LPC_U24_PRIOR = "data/device-catalog/research/nxp-lpc11u24-1-commercial-l1-v1.csv"
_LPC_U24_ORIGIN = "data/device-catalog/research/nxp-11-lpc11u-lpc83x-phase1-official-material-v1.csv"
_LPC_U24_KEY = "LPC11U24FHI33/301Y"
_LPC_U24_LOCK = "plasma-openocd-nxp-lpc11u24-legacy-5088-v1"


class _NxpLpc11u24LegacySourceOnlyProvider(_NxpLpc111xQualificationProvider):
    """One original LPC11U24: ordinary unlocked Flash above sector zero."""

    def __init__(self, catalog: DeviceCatalog, root: Path):
        def locked(path, expected):
            raw = (root / path).read_bytes()
            actual = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
            _require(actual == expected, "LPC11U24 source lock drift: " + path)
            return raw

        p = json.loads(locked(_LPC_U24_PACKET, _LPC_U24_BLOB))
        locks = p["repo_locks"]
        prior, = csv.DictReader(locked(_LPC_U24_PRIOR, locks[_LPC_U24_PRIOR]).decode().splitlines())
        origin = {r["icpn"]: r for r in csv.DictReader(locked(
            _LPC_U24_ORIGIN, locks[_LPC_U24_ORIGIN]).decode().splitlines())}[_LPC_U24_KEY]
        engine = json.loads(locked(_L4_ENGINE, locks[_L4_ENGINE]))["upstream"]
        artifacts = json.loads(locked(_L4_ARTIFACTS, locks[_L4_ARTIFACTS]))["artifacts"]
        r = catalog.resolve("NXP", _LPC_U24_KEY)
        _require(p["status"] == "REVIEWED_SOURCE_ONLY" and p["registry_id"] == _LPC_U24_LOCK
                 and p["source_commit"] == engine["commit"] == _LPC_SOURCE
                 and (p["target_config"], p["helper"], p["driver"], p["flash_driver_variant"], p["transport"])
                    == (_LPC_CFG, "tcl/target/lpc1xxx.cfg", "src/flash/nor/lpc2000.c", "LPC1100", "SWD")
                 and p["target_id"] == "0x2988402B" and p["revision_scope"] == ["B"]
                 and tuple(p["operations"]) == ("probe", "erase", "program", "read", "verify")
                 and all(p["operations"].values()) and p["execution_authorized"] is p["installed_runtime_attested"]
                    is p["physical_programming_qualified"] is False, "LPC11U24 bounded source-only scope")
        pins, scope = p["pinout"], p["scope"]
        _require(r is not None and r.production_admitted and r.identity_state == "IDENTIFIED"
                 and p["manufacturer"] == prior["manufacturer"] == "NXP"
                 and r.identifier == p["icpn"] == prior["icpn"] == _LPC_U24_KEY
                 and r.family == prior["family"] == "LPC11U2X"
                 and r.base_device == prior["base_device"] == origin["manufacturer_base"] == p["manufacturer_base"]
                 and r.target_config == prior["openocd_target_config"] == _LPC_CFG
                 and r.package == prior["package"] == pins["canonical_package"] == "HVQFN32"
                 and int(r.pin_count or 0) == int(prior["pin_count"]) == pins["pin_count"] == 33
                 and pins["nxp_package"] == "HVQFN33" and pins["body_mm"] == [5, 5] and pins["perimeter_pads"] == 32
                 and (pins["reset"], pins["swclk"], pins["swdio"], pins["vdd"], pins["exposed_vss"])
                    == (2, 19, 25, [6, 29], 33)
                 and r.flash_size == prior["flash_size"] == "32 KiB"
                 and r.source_authority == prior["source_authority"] == p["packaging"]
                 and p["nxp_12nc"] == origin["manufacturer_12nc"] == "935297186518"
                 and p["nxp_12nc"] in r.source_reference, "LPC11U24 exact identity/pin mapping drift")
        _require((scope["physical_flash_kib"], scope["main_sram_kib"], scope["erase_unit_bytes"],
                  scope["program_unit_bytes"], scope["safe_start"], scope["safe_stop_exclusive"],
                  scope["work_area_bytes"], scope["program_peak_bytes"], scope["rom_reserved_tail_bytes"],
                  scope["clock_khz"]) == (32, 6, 4096, 256, 4096, 32768, 1024, 692, 32, 12000)
                 and scope["vdd_v"] == [3.0, 3.6] and scope["temperature_c"] == [0, 85],
                 "LPC11U24 ordinary Flash window drift")
        self._entries = {("NXP", _LPC_U24_KEY): {"flash_kib": 32, "part_ids": [p["target_id"]],
                                               "revision_scope": p["revision_scope"]}}
        self._scope = scope
        self._data = {"required_operations": list(p["operations"]),
                      "electrical": {"vdd_programming_v": {"min": 3.0, "max": 3.6},
                                     "external_vpp_required": False, "swd_io_supply": "VDD",
                                     "swd_probe_level_must_match_supply": True},
                      "blocked_operations": p["excluded"], "constraints": p["constraints"]}
        self._provider = {"provider_id": "plasma-openocd", "version": engine["version"],
                          "source_commit": _LPC_SOURCE, "runtime_id": artifacts["x86_64"]["engine_id"],
                          "target_config": _LPC_CFG, "flash_driver": "lpc2000"}

    def describe(self, manufacturer, exact_icpn):
        result = super().describe(manufacturer, exact_icpn)
        if (manufacturer, exact_icpn) not in self._entries:
            return result
        result["registry_id"] = _LPC_U24_LOCK
        program, scope = result["programming"], self._scope
        start, stop, sector = scope["safe_start"], scope["safe_stop_exclusive"], scope["erase_unit_bytes"]
        program["programming_profile_id"] = "nxp-lpc11u24-revb-iap-source-v1"
        program["memory_geometry_profile_id"] = "nxp-lpc11u24-32kib-above-sector-zero-v1"
        geo = program["flash_geometry"]
        geo["main_flash_start"], geo["main_flash_size_bytes"] = f"0x{start:08X}", stop - start
        geo["variants"][0]["sectors"] = [s for s in geo["variants"][0]["sectors"]
                                         if start <= int(s["address"], 16) < stop and s["size_bytes"] == sector]
        return result


_K10DX_PACKET = "data/device-catalog/research/nxp-k10-m50-dx-15-l2-source-only-v1.json"
_K10DX_PACKET_BLOB = "be02a3ba72927bcbb57a44b63ebfa4b92c0e144b"
_K10DX_PRIOR = "data/device-catalog/research/nxp-k10-64-commercial-l1-v1.csv"
_K10DX_LOCK = "plasma-openocd-nxp-k10-m50-dx-5088-v1"


class _NxpK10M50DxSourceOnlyProvider:
    """P-Flash only; exact 4N86B DX and already-ordinary FlexRAM."""

    def __init__(self, catalog: DeviceCatalog, root: Path):
        def locked(path, expected):
            raw = (root / path).read_bytes()
            actual = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
            _require(actual == expected, "K10 M50 DX source lock drift: " + path)
            return raw

        p = json.loads(locked(_K10DX_PACKET, _K10DX_PACKET_BLOB))
        locks = p["repo_locks"]
        prior = {r["icpn"]: r for r in csv.DictReader(locked(
            _K10DX_PRIOR, locks[_K10DX_PRIOR]).decode().splitlines())}
        engine = json.loads(locked(_L4_ENGINE, locks[_L4_ENGINE]))["upstream"]
        artifacts = json.loads(locked(_L4_ARTIFACTS, locks[_L4_ARTIFACTS]))["artifacts"]
        scope = p["scope"]
        _require(p["status"] == "REVIEWED_SOURCE_ONLY" and p["registry_id"] == _K10DX_LOCK
                 and p["source_commit"] == engine["commit"] == _L4_SOURCE
                 and (p["target_cfg"], p["helper"], p["driver"], p["transport"], p["revision_marking"])
                    == ("tcl/target/kx.cfg", "tcl/target/swj-dp.tcl", "src/flash/nor/kinetis.c", "SWD", "4N86B")
                 and (scope["start"], scope["flash_banks"], scope["erase_unit_bytes"], scope["program_unit_bytes"],
                      scope["program_section_limit"], scope["flexram_available"], scope["flash_clock_max_hz"])
                    == (2048, 1, 1024, 4, 1024, 2048, 25000000)
                 and scope["flexram_ordinary_ready_required"] is True
                 and scope["vdd_v"] == [3.0, 3.6] and scope["temperature_c"] == [0, 85]
                 and tuple(p["operations"]) == ("probe", "erase", "program", "read", "verify")
                 and all(p["operations"].values()) and p["execution_authorized"] is p["installed_runtime_attested"]
                    is p["physical_programming_qualified"] is False, "K10 M50 DX bounded source review")
        self._entries = {}
        self._scope = scope
        self._data = p
        self._provider = {"provider_id": "plasma-openocd", "version": engine["version"],
                          "source_commit": _L4_SOURCE, "runtime_id": artifacts["x86_64"]["engine_id"],
                          "target_config": p["target_cfg"], "flash_driver": "kinetis"}
        keys = {k for k, r in prior.items() if r["series"] == "Kinetis K10 50 MHz"
                and r["base_device"] in {"K10DX32M5", "K10DX64M5", "K10DX128M5"}}
        _require(len(prior) == 64 and len(keys) == len(p["rows"]) == len({e["12nc"] for e in p["rows"]}) == 15
                 and {e["exact_icpn"] for e in p["rows"]} == keys,
                 "K10 M50 DX exact cohort drift")
        for e in p["rows"]:
            k = e["exact_icpn"]
            b = prior[k]
            r = catalog.resolve("NXP", k)
            pins, kib = e["pinout"], e["pflash_kib"]
            _require(r is not None and r.production_admitted and r.identity_state == "IDENTIFIED"
                     and r.family == b["family"] == "K10" and b["manufacturer"] == "NXP"
                     and r.mapping_status == b["mapping_status"] == "no_mapping" and not r.target_config
                     and r.base_device == b["base_device"] == e["ordering_base"]
                     and r.package == b["package"] == e["canonical_package"]
                     and int(r.pin_count or 0) == int(b["pin_count"]) == e["manufacturer_pin_count"]
                     and r.flash_size == b["flash_size"] == f"{kib} KiB"
                     and e["12nc"] in r.source_reference and e["12nc"] in b["source_reference"]
                     and e["part_source"] == r.source_authority == b["source_authority"]
                     and (e["sim_sdid_famid"], e["nvm_kib"], e["fcfg1_nvmsize"], e["fcfg2_pflsh"],
                          e["expected_pflash_blocks"], e["scope_revision_marking"]) == (0, 32, 3, 0, 1, "4N86B")
                     and e["sim_sdid_pinid"] == {32: 2, 48: 4, 64: 5}[e["manufacturer_pin_count"]]
                     and e["fcfg1_pfsize"] == {32: 3, 64: 5, 128: 7}[kib]
                     and e["ordinary_window"] == [2048, kib * 1024]
                     and e["refmanual"]["body_archived"] is True
                     and all(pins.get(x) for x in ("swdclk", "swdio", "reset_b", "vdd", "vss", "vdda", "vssa", "ezp_cs_b")),
                     "K10 M50 DX exact source applicability drift: " + k)
            self._entries[("NXP", k)] = e

    @property
    def reviewed_exact_keys(self):
        return tuple(self._entries)

    def lookup(self, manufacturer, exact_icpn):
        return self.describe(manufacturer, exact_icpn) if (manufacturer, exact_icpn) in self._entries else None

    def describe(self, manufacturer, exact_icpn):
        e = self._entries.get((manufacturer, exact_icpn))
        if e is None:
            return {"software_state": "UNKNOWN", "reviewed": False}
        start, end = e["ordinary_window"]
        sector = self._scope["erase_unit_bytes"]
        sectors = [{"address": f"0x{offset:08X}", "size_bytes": sector, "bank": 1,
                    "logical_index": offset // sector} for offset in range(start, end, sector)]
        return {"schema_version": "1.0.0", "registry_id": _K10DX_LOCK, "software_state": "SUPPORTED",
                "reviewed": True, "provider": dict(self._provider),
                "operations": {op: {"state": "SUPPORTED", "scope": "host_only_source_review"}
                               for op in self._data["operations"]},
                "programming": {"programming_profile_id": "nxp-k10-m50-dx-ftfl-section-source-v1",
                    "memory_geometry_profile_id": f'nxp-k10-m50-dx-{e["pflash_kib"]}kib-above-fcf-v1',
                    "debug_transport": ["SWD"],
                    "electrical": {"vdd_programming_v": {"min": 3.0, "max": 3.6},
                                   "external_vpp_required": False, "swd_io_supply": "VDD",
                                   "swd_probe_level_must_match_supply": True},
                    "flash_geometry": {"main_flash_start": f"0x{start:08X}", "main_flash_size_bytes": end - start,
                        "erase_unit": "sector", "erase_unit_bytes": sector, "program_unit": "longword",
                        "program_unit_bytes": 4, "variants": [{"bank_mode": "single", "sectors": sectors}]},
                    "blocked_operations": list(self._data["excluded"]),
                    "backend_constraints": [*self._data["constraints"],
                        f"SIM_SDID family 0, PINID {e['sim_sdid_pinid']}; FCFG1 PFSIZE {e['fcfg1_pfsize']}, NVMSIZE 3; PFLSH 0."]},
                "installed_runtime_attested": False, "hardware_runtime_ready": False,
                "physical_programming_qualified": False}


_K10144_PACKET = "data/device-catalog/research/nxp-k10-m100-144pin-6-l2-source-only-v1.json"
_K10144_PACKET_BLOB = "b172a306febd057df30d516296ce3d086e2183f3"
_K10144_PRIOR = "data/device-catalog/research/nxp-k10-64-commercial-l1-v1.csv"
_K10144_LOCK = "plasma-openocd-nxp-k10-m100-144-5088-v1"


class _NxpK10M100Pin144SourceOnlyProvider:
    """P-Flash only; exact 5N22D, 144-pin DX and DN."""

    def __init__(self, catalog: DeviceCatalog, root: Path):
        def locked(path, expected):
            raw = (root / path).read_bytes()
            actual = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
            _require(actual == expected, "K10 M100 144 source lock drift: " + path)
            return raw

        p = json.loads(locked(_K10144_PACKET, _K10144_PACKET_BLOB))
        locks = p["repo_locks"]
        prior = {r["icpn"]: r for r in csv.DictReader(locked(
            _K10144_PRIOR, locks[_K10144_PRIOR]).decode().splitlines())}
        engine = json.loads(locked(_L4_ENGINE, locks[_L4_ENGINE]))["upstream"]
        artifacts = json.loads(locked(_L4_ARTIFACTS, locks[_L4_ARTIFACTS]))["artifacts"]
        _require(p["status"] == "REVIEWED_SOURCE_ONLY" and p["registry_id"] == _K10144_LOCK
                 and p["source_commit"] == engine["commit"] == _L4_SOURCE
                 and (p["target_config"], p["flash_driver"], p["debug_transport"]) == ("tcl/target/kx.cfg", "kinetis", "SWD")
                 and p["revision_scope"] == {"physical_marking": "5N22D", "sim_sdid_revid": 13, "sdid_type": 256, "pin_id": 10}
                 and (p["physical_erase_unit"], p["physical_program_unit"], p["section_buffer_bytes"], p["ram_bytes"])
                     == (2048, 8, 2048, 4096)
                 and p["electrical"] == {"vdd": [3.0, 3.6], "t_ambient_c": [0, 85],
                     "flash_clock_nominal_hz": 25000000, "adapter_clock_max_hz": 1000000, "external_vpp": False}
                 and set(p["operations"]) == {"probe", "erase", "program", "read", "verify"}
                 and all(p["operations"].values()) and p["execution_authorized"] is p["installed_runtime_attested"]
                    is p["physical_programming_qualified"] is False, "K10 M100 144 bounded source review")
        self._entries = {}
        self._data = p
        self._provider = {"provider_id": "plasma-openocd", "version": engine["version"],
                          "source_commit": _L4_SOURCE, "runtime_id": artifacts["x86_64"]["engine_id"],
                          "target_config": p["target_config"], "flash_driver": "kinetis"}
        keys = {k for k, r in prior.items() if r["series"] == "Kinetis K10 100 MHz" and r["pin_count"] == "144"}
        _require(len(prior) == 64 and len(keys) == len(p["rows"]) == len({e["material_12nc"] for e in p["rows"]}) == 6
                 and {e["exact_icpn"] for e in p["rows"]} == keys, "K10 M100 144 exact cohort drift")
        for e in p["rows"]:
            k = e["exact_icpn"]
            b = prior[k]
            r = catalog.resolve("NXP", k)
            pins, size = e["pinout"], e["physical_program_flash_bytes"]
            kib = size // 1024
            dn = b["base_device"] == "K10DN512M10"
            _require(r is not None and r.production_admitted and r.identity_state == "IDENTIFIED"
                     and r.family == b["family"] == "K10" and b["manufacturer"] == "NXP"
                     and r.mapping_status == b["mapping_status"] == "no_mapping" and not r.target_config
                     and r.base_device == b["base_device"] == e["base_device"]
                     and r.package == b["package"] == e["physical_package"] and r.package in {"LQFP144", "LBGA144"}
                     and int(r.pin_count or 0) == e["physical_pins"] == 144
                     and r.flash_size == b["flash_size"] == f"{kib} KiB"
                     and e["material_12nc"] in r.source_reference and e["material_12nc"] in b["source_reference"]
                     and e["identity_source"] == r.source_authority == b["source_authority"]
                     and (e["sdid_type"], e["pin_id"], e["revid"]) == (0x100, 10, 13)
                     and (e["bank_count"], e["fcfg2_pflsh"], e["ram_path"]) ==
                         ((2, 1, "dedicated_accel_ram") if dn else (1, 0, "already_ordinary_flexram"))
                     and e["fcfg1_pfsize"] == {128: 7, 256: 9, 512: 11}.get(kib)
                     and e["fcfg1_nvmsize"] == {128: 7, 256: 9, 512: 0}.get(kib)
                     and e["fcfg2_maxaddr0"] == e["fcfg2_maxaddr1"] == size // (16384 if dn else 8192)
                     and e["window"] == [2048, size]
                     and all(pins.get(x) for x in ("swdclk", "swdio", "reset_b", "vdd", "vss", "vdda", "vssa", "ezp_cs_b")),
                     "K10 M100 144 exact source applicability drift: " + k)
            self._entries[("NXP", k)] = e

    @property
    def reviewed_exact_keys(self):
        return tuple(self._entries)

    def lookup(self, manufacturer, exact_icpn):
        return self.describe(manufacturer, exact_icpn) if (manufacturer, exact_icpn) in self._entries else None

    def describe(self, manufacturer, exact_icpn):
        e = self._entries.get((manufacturer, exact_icpn))
        if e is None:
            return {"software_state": "UNKNOWN", "reviewed": False}
        start, end = e["window"]
        sector = self._data["physical_erase_unit"]
        bank_size = end // e["bank_count"]
        sectors = [{"address": f"0x{offset:08X}", "size_bytes": sector, "bank": 1 + offset // bank_size,
                    "logical_index": (offset % bank_size) // sector} for offset in range(start, end, sector)]
        return {"schema_version": "1.0.0", "registry_id": _K10144_LOCK, "software_state": "SUPPORTED",
                "reviewed": True, "provider": dict(self._provider),
                "operations": {op: {"state": "SUPPORTED", "scope": "host_only_source_review"}
                               for op in self._data["operations"]},
                "programming": {"programming_profile_id": "nxp-k10-m100-144-ftfl-section-source-v1",
                    "memory_geometry_profile_id": f"nxp-k10-m100-144-{end // 1024}kib-above-fcf-v1",
                    "debug_transport": ["SWD"],
                    "electrical": {"vdd_programming_v": {"min": 3.0, "max": 3.6},
                                   "external_vpp_required": False, "swd_io_supply": "VDD",
                                   "swd_probe_level_must_match_supply": True},
                    "flash_geometry": {"main_flash_start": f"0x{start:08X}", "main_flash_size_bytes": end - start,
                        "erase_unit": "sector", "erase_unit_bytes": sector, "program_unit": "phrase",
                        "program_unit_bytes": 8, "variants": [{"bank_mode": ("dual" if e["bank_count"] == 2 else "single"),
                                                               "sectors": sectors}]},
                    "blocked_operations": list(self._data["excluded"]),
                    "backend_constraints": [*self._data["normal_scope"],
                        f"5N22D: SIM_SDID type 0x100, PINID 10, REVID 0xD; RAM path {e['ram_path']}; "
                        f"FCFG1 PFSIZE {e['fcfg1_pfsize']}, NVMSIZE {e['fcfg1_nvmsize']}; PFLSH {e['fcfg2_pflsh']}."]},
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
    nxp_kl25 = get_default_nxp_kl25_source_only_provider() or get_default_nxp_kl25_qualification_provider()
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
    if source_files_available(root, (_LPC_U_PACKET, _LPC_U_L1, _L4_ENGINE, _L4_ARTIFACTS)):
        assert root is not None
        providers.append(_NxpLpc11uxSourceOnlyProvider(catalog, root))
    if source_files_available(root, (_S32K144_PACKET, _S32K144_PRIOR, _L4_ENGINE, _L4_ARTIFACTS)):
        assert root is not None
        providers.append(_NxpS32k144SourceOnlyProvider(catalog, root))
    if source_files_available(root, (_S32K146_PACKET, _S32K146_PRIOR, _L4_ENGINE, _L4_ARTIFACTS)):
        assert root is not None
        providers.append(_NxpS32k146SourceOnlyProvider(catalog, root))
    if source_files_available(root, (_LPC81_PACKET, _LPC81_PRIOR, _LPC81_ORIGIN, _L4_ENGINE, _L4_ARTIFACTS)):
        assert root is not None
        providers.append(_NxpLpc81xSourceOnlyProvider(catalog, root))
    if source_files_available(root, (_LPC_U24_PACKET, _LPC_U24_PRIOR, _LPC_U24_ORIGIN, _L4_ENGINE, _L4_ARTIFACTS)):
        assert root is not None
        providers.append(_NxpLpc11u24LegacySourceOnlyProvider(catalog, root))
    if source_files_available(root, (_K10DX_PACKET, _K10DX_PRIOR, _L4_ENGINE, _L4_ARTIFACTS)):
        assert root is not None
        providers.append(_NxpK10M50DxSourceOnlyProvider(catalog, root))
    if source_files_available(root, (_K10144_PACKET, _K10144_PRIOR, _L4_ENGINE, _L4_ARTIFACTS)):
        assert root is not None
        providers.append(_NxpK10M100Pin144SourceOnlyProvider(catalog, root))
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
            admitted_nxp_mpc5747c_programming_routes(catalog),
        ),
        physical_compatibility=get_default_physical_compatibility_registry(),
        family_ready=get_default_family_ready_registry(),
    )
