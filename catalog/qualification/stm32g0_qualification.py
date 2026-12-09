"""Source-only STM32G0 exact-ICPN qualification for pinned plasma-openocd."""
from __future__ import annotations

import csv
import hashlib
import json
from functools import lru_cache
from pathlib import Path
from typing import Any

from plasma_web.device_catalog import DeviceCatalog, DeviceCatalogIntegrityError, get_default_device_catalog
from plasma_web.device_catalog import verify_family_catalog_source
from plasma_web.runtime_evidence_root import default_runtime_evidence_root, source_files_available

VENDOR = "STMicroelectronics"
CFG = "tcl/target/stm32g0x.cfg"
DRIVER = "src/flash/nor/stm32l4x.c"
PACKET = "release/openocd-qualification/plasma-openocd-5088-stm32g0-20261202-v1.json"
LOCK = "release/openocd-qualification/plasma-openocd-stm32g0-5088-source-lock-v1.json"
CATALOG = "data/device-catalog/research/stm32g0-commercial-icpn.csv"
MANIFEST = "data/device-catalog/production/icpn-v1-manifest.json"
DEVICE_BASIC = "data/ic-support/device-basic/stm32g0-device-basic-v1.json"
ENGINE = "release/plasma-openocd-engine.json"
ARTIFACTS = "release/plasma-openocd-engine-artifacts.json"
OPERATIONS = ("probe", "erase", "program", "read", "verify")
DEVICE_IDS = {"g030": "0x466", "g031-g041": "0x466", "g050": "0x456",
              "g051-g061": "0x456", "g070": "0x460", "g071-g081": "0x460",
              "g0b0": "0x467", "g0b1-g0c1": "0x467"}
PINS = {"SO8N/8": (7, 8), "WLCSP/18": ("A1", "A3"),
        "WLCSP/20": ("B2", "B3"), "WLCSP/25": ("B2", "A2"),
        "WLCSP/52": ("B3", "B5"), "TSSOP/20": (18, 19),
        "UFQFPN/28": (20, 21), "LQFP/32": (24, 25),
        "UFQFPN/32": (24, 25), "LQFP/48": (35, 36),
        "UFQFPN/48": (35, 36), "LQFP/64": (45, 46),
        "UFBGA/64": ("D7", "C7"), "LQFP/80": (59, 60),
        "LQFP/100": (73, 74), "UFBGA/100": ("C11", "B12")}
SOURCE_HASHES = {"target_config": "a9c2c492779408f11249a218b79e7eec7d0d817c57a950f93d2f0b0769fd38e3",
                 "flash_driver": "c92fecb21a7ad0b31ed53194c7835a515ac15130e92dbef213add06011cbd0ef",
                 "driver_header": "a56446d00b5b8177da99344b7160ab4467f732c8649f67d8e38dca244d9d4ea5"}


def _require(ok: bool, reason: str) -> None:
    if not ok:
        raise DeviceCatalogIntegrityError("STM32G0 qualification: " + reason)


def _load(root: Path, rel: str) -> dict[str, Any]:
    return json.loads((root / rel).read_text(encoding="utf-8"))


def _sha(root: Path, rel: str) -> str:
    return hashlib.sha256((root / rel).read_bytes()).hexdigest()


class Stm32G0QualificationProvider:
    def __init__(self, catalog: DeviceCatalog, root: Path) -> None:
        lock, packet = _load(root, LOCK), _load(root, PACKET)
        engine = _load(root, ENGINE)["upstream"]
        artifact = _load(root, ARTIFACTS)["artifacts"]["x86_64"]
        provider = lock["provider"]
        _require(lock["source_lock_id"] == packet["provider_source_lock_id"]
                 == "plasma-openocd-stm32g0-5088-v1", "source lock identity")
        _require(provider == packet["provider"] and provider["provider_id"] == "plasma-openocd"
                 and provider["version"] == engine["version"] == "0.12.0+dev"
                 and provider["source_commit"] == engine["commit"]
                 == "5088db4c9154ca833c6d558381074b33672e127a"
                 and provider["engine_id_x86_64"] == artifact["engine_id"]
                 and provider["artifact_sha256_x86_64"] == artifact["artifact_sha256"]
                 and provider["target_config"] == CFG and provider["flash_driver"] == DRIVER,
                 "Unified Engine identity drift")
        for key, path in (("target_config", CFG), ("flash_driver", DRIVER),
                          ("driver_header", "src/flash/nor/stm32l4x.h")):
            item = lock["files"][key]
            _require(item["path"] == path and len(item["git_blob_sha1"]) == 40
                     and len(item["sha256"]) == 64
                     and item["sha256"] == SOURCE_HASHES[key],
                     "reviewed Provider source drift: " + key)
        _require(lock["qualification_packet"] == {"path": PACKET, "sha256": _sha(root, PACKET)},
                 "packet bytes mismatch")
        _require(packet["status"] == "reviewed_source_only"
                 and packet["reviewed_operation_scope"] == list(OPERATIONS)
                 and packet["non_claims"] == {"physical_programming_qualified": False,
                                              "installed_runtime_attested": False,
                                              "hardware_runtime_ready": False,
                                              "l3_promoted": False}, "source-only boundary drift")
        verify_family_catalog_source(root, MANIFEST, CATALOG, VENDOR, "STM32G0",
                                     packet["canonical_catalog_sha256"])
        _require(packet["canonical_catalog_sha256"] == _sha(root, CATALOG)
                 and packet["device_basic_profile_sha256"] == _sha(root, DEVICE_BASIC),
                 "inventory or Device Basic drift")
        docs = packet["official_documents"]
        _require(docs.keys() == lock["official_document_sha256"].keys(), "document set drift")
        for name, item in docs.items():
            _require(item["url"].startswith("https://www.st.com/resource/en/")
                     and item["pdf_sha256"] == lock["official_document_sha256"][name]
                     and len(item["pdf_sha256"]) == 64 and "Rev " in item["document"]
                     and item["reviewed_sections"], "official evidence drift: " + name)
        _require(set(packet["device_classes"]) == set(DEVICE_IDS), "device class drift")
        profiles: dict[str, dict[str, Any]] = {}
        paths = {g["programming_profile_path"] for g in packet["device_classes"].values()}
        paths.update(packet["memory_geometry_profiles"])
        _require(paths == set(lock["profiles"]), "profile set drift")
        for path in paths:
            _require(_sha(root, path) == lock["profiles"][path], "profile bytes mismatch: " + path)
            p = _load(root, path)
            _require(p["provider_source_lock_id"] == lock["source_lock_id"]
                     and p["status"] == "reviewed_source_only"
                     and p["profile_id"] not in profiles,
                     "profile provenance/ID drift: " + path)
            profiles[p["profile_id"]] = p
        for name, group in packet["device_classes"].items():
            profile = _load(root, group["programming_profile_path"])
            data = profile["data"]
            _require(group["device_id"] == DEVICE_IDS[name]
                     and profile["scope"]["exact_device_id"] == DEVICE_IDS[name]
                     and sorted(profile["scope"]["series"]) == sorted(group["series"])
                     and profile["scope"]["base_devices"] == group["base_devices"]
                     and data["expected_device_id"] == DEVICE_IDS[name]
                     and data["device_id_register"] == "0x40015800"
                     and data["flash_size_register"] == "0x1FFF75E0"
                     and data["page_size_bytes"] == 2048
                     and data["program_granularity_bytes"] == 8
                     and data["flash_size_read_fail_closed"] is True
                     and data["user_flash_size_override_as_authority"] is False
                     and data["supported_flash_sizes_bytes"] == group["supported_flash_sizes_bytes"]
                     and (name != "g0b1-g0c1" or
                          (data["dual_bank_option_bit"] == "FLASH_OPTR.DUAL_BANK"
                           and data["required_nswap_bank_bit_for_dual_bank"] == 1)),
                     "device class/profile geometry drift: " + name)
        with (root / CATALOG).open(newline="", encoding="utf-8") as fh:
            inventory = {r["icpn"]: r for r in csv.DictReader(fh)}
        _require(len(inventory) == 406, "exact L1 inventory drift")
        entries = packet["records"]
        blocked = packet["blocked_candidates"]
        qualified_keys = {r["icpn"] for r in entries}
        blocked_keys = {r["icpn"] for r in blocked}
        _require(len(qualified_keys) == len(entries) == 308
                 and len(blocked_keys) == len(blocked) == 98
                 and qualified_keys.isdisjoint(blocked_keys)
                 and qualified_keys | blocked_keys == inventory.keys(),
                 "exact inventory reconciliation drift")
        for item in blocked:
            row = inventory[item["icpn"]]
            _require(item["series"] == row["series"]
                     and row["series"] in ("STM32G0B1", "STM32G0C1")
                     and row["flash_size"] in ("128 KiB", "512 KiB")
                     and "DUAL_BANK" in item["reason"], "blocked candidate drift")
        records = {}
        for entry in entries:
            icpn = entry["icpn"]
            row = catalog.resolve(VENDOR, icpn)
            source = inventory[icpn]
            group = packet["device_classes"][entry["profile_id"].removeprefix("stm32g0-").removesuffix("-flash-v1")]
            size, page = entry["flash_size_bytes"], 2048
            route = f"{entry['package']}/{entry['pin_count']}"
            profile = profiles[entry["profile_id"]]
            geom = profiles[entry["geometry_id"]]
            docs_expected = ["RM0454" if entry["series"] in ("STM32G030", "STM32G050", "STM32G070", "STM32G0B0") else "RM0444",
                             entry["series"] + "-DS", entry["series"] + "-ES"]
            _require(row is not None and row.production_admitted
                     and row.identity_state == "IDENTIFIED" and row.mapping_status == "mapped"
                     and row.target_config == CFG and row.subfamily == entry["series"]
                     and row.base_device == entry["base_device"] == source["base_device"]
                     and row.package == entry["package"] == source["package"]
                     and int(row.pin_count or 0) == entry["pin_count"] == int(source["pin_count"])
                     and row.flash_size == source["flash_size"] == f"{size // 1024} KiB"
                     and (row.option_suffix or "") == entry["option_suffix"] == source["option_suffix"]
                     and row.source_reference == entry["source_reference"] == source["source_reference"]
                     and entry["device_id"] == group["device_id"]
                     and entry["base_device"] in group["base_devices"]
                     and entry["series"] in group["series"]
                     and entry["official_document_ids"] == docs_expected
                     and tuple(PINS[route]) == (entry["swdio_pin"], entry["swclk_pin"])
                     and packet["package_routes_by_series"][entry["series"]][route] == {
                         "swdio": entry["swdio_pin"], "swclk": entry["swclk_pin"]}
                     and size in profile["data"]["supported_flash_sizes_bytes"]
                     and geom["data"]["main_flash_size_bytes"] == size
                     and geom["data"]["page_count"] == entry["page_count"] == size // page
                     and geom["data"]["page_size_bytes"] == page
                     and (entry["series"] not in ("STM32G0B1", "STM32G0C1")
                          or size == 256 * 1024), "exact identity/route/geometry drift: " + icpn)
            records[(VENDOR, icpn)] = entry
        self._records = records
        self._packet = packet
        self._profiles = profiles
        self._provider = {"provider_id": "plasma-openocd", "version": provider["version"],
                          "source_commit": provider["source_commit"],
                          "runtime_id": provider["engine_id_x86_64"],
                          "target_config": CFG, "flash_driver": "stm32l4x"}

    @property
    def reviewed_exact_keys(self) -> tuple[tuple[str, str], ...]:
        return tuple(self._records)

    def lookup(self, manufacturer: str, exact_icpn: str) -> dict[str, Any] | None:
        return self.describe(manufacturer, exact_icpn) if (manufacturer, exact_icpn) in self._records else None

    def describe(self, manufacturer: str, exact_icpn: str) -> dict[str, Any]:
        entry = self._records.get((manufacturer, exact_icpn))
        if entry is None:
            return {"software_state": "UNKNOWN", "reviewed": False}
        profile = self._profiles[entry["profile_id"]]
        size = entry["flash_size_bytes"]
        return {"schema_version": "1.0.0", "registry_id": self._packet["qualification_id"],
                "software_state": "SUPPORTED", "reviewed": True,
                "provider": dict(self._provider),
                "operations": {op: {"state": "SUPPORTED", "scope": "host_only_source_review"}
                               for op in OPERATIONS},
                "programming": {"programming_profile_id": entry["profile_id"],
                                "memory_geometry_profile_id": entry["geometry_id"],
                                "debug_transport": ["SWD"],
                                "electrical": {key: profile["data"]["electrical"][key]
                                               for key in ("vdd_programming_v", "swd_io_supply",
                                                           "swd_probe_level_must_match_supply",
                                                           "external_vpp_required")},
                                "flash_geometry": {"main_flash_start": "0x08000000",
                                                   "main_flash_size_bytes": size,
                                                   "page_count": entry["page_count"],
                                                   "erase_unit": "page", "erase_unit_bytes": 2048,
                                                   "program_unit": "doubleword", "program_unit_bytes": 8},
                                "blocked_operations": self._packet["blocked_operations"],
                                "backend_constraints": self._packet["runtime_limits"]},
                "installed_runtime_attested": False,
                "hardware_runtime_ready": False,
                "physical_programming_qualified": False}


@lru_cache(maxsize=1)
def get_default_stm32g0_qualification_provider() -> Stm32G0QualificationProvider | None:
    root = default_runtime_evidence_root()
    if not source_files_available(root, (PACKET, LOCK, CATALOG, MANIFEST, DEVICE_BASIC,
                                         ENGINE, ARTIFACTS)):
        return None
    assert root is not None
    return Stm32G0QualificationProvider(get_default_device_catalog(), root)
