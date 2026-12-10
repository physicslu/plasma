"""Pinned, source-only STM32F4 main-Flash qualification for exact ICPNs."""
from __future__ import annotations

import csv
import hashlib
import json
import re
from collections import Counter
from functools import lru_cache
from pathlib import Path
from typing import Any

from plasma_web.device_catalog import DeviceCatalog, DeviceCatalogIntegrityError, get_default_device_catalog
from plasma_web.device_catalog import verify_family_catalog_source
from plasma_web.runtime_evidence_root import default_runtime_evidence_root, source_files_available

VENDOR = "STMicroelectronics"
PACKET = "release/openocd-qualification/plasma-openocd-5088-stm32f4-20261202-v1.json"
LOCK = "release/openocd-qualification/plasma-openocd-stm32f4-5088-source-lock-v1.json"
CATALOG = "data/device-catalog/research/stm32f4-commercial-icpn.csv"
MANIFEST = "data/device-catalog/production/icpn-v1-manifest.json"
ENGINE = "release/plasma-openocd-engine.json"
ARTIFACTS = "release/plasma-openocd-engine-artifacts.json"
CFG = "tcl/target/stm32f4x.cfg"
DRIVER = "src/flash/nor/stm32f2x.c"
OPERATIONS = ("probe", "erase", "program", "read", "verify")
SOURCE_SHA256 = {
    "target_config": "734f1ae8904b87bf9381abb3c074124fcd35852900a9af4195b77303d664c2c8",
    "flash_driver": "7b79fe90aa4ef873eb333a21b656665669abf33f70fc4a883bb1605e938a326a",
    "block_write_loader": "e665dbfa1386e1352685ad741b8187376c40f61f94acfbf819acc1be4803f9f3",
}
PIN_COMMON = {"LQFP/100": ("72", "76"), "LQFP/144": ("105", "109"),
              "LQFP/176": ("124", "137"), "LQFP/64": ("46", "49"),
              "LQFP/48": ("34", "37"), "UFQFPN/48": ("34", "37")}
PIN_CLASSES = {
    "f401bc": {"WLCSP/49": ("B3", "A1"), "UFBGA/100": ("A11", "A10")},
    "f401de": {"WLCSP/49": ("B3", "A1"), "UFBGA/100": ("A11", "A10")},
    "f410": {"WLCSP/36": ("C1", "B2"), "UFBGA/64": ("C7", "B7")},
    "f411": {"WLCSP/49": ("B3", "A1"), "UFBGA/100": ("A11", "A10")},
    "f412": {"WLCSP/64": ("C2", "B2"), "UFBGA/100": ("A11", "A10"),
             "UFBGA/144": ("A12", "A11")},
    "f413423": {"WLCSP/81": ("C2", "B2"), "UFBGA/100": ("A11", "A10"),
                 "UFBGA/144": ("A12", "A11")},
    "f40x41x": {"WLCSP/90": ("D4", "A2"), "UFBGA/176": ("A15", "A14")},
    "f42x43x": {"UFBGA/169": ("E12", "A11"), "UFBGA/176": ("A15", "A14"),
                "TFBGA/216": ("A15", "A14"), "WLCSP/143": ("D3", "B1")},
    "f446": {"WLCSP/81": ("D2", "C3"), "UFBGA/144": ("A12", "A11")},
    "f469479": {"LQFP/100": ("75", "79"), "LQFP/144": ("107", "111"),
                "LQFP/176": ("128", "137"), "UFBGA/169": ("A11", "A10"),
                "UFBGA/176": ("A15", "A14"), "TFBGA/216": ("A15", "A14"),
                "WLCSP/168": ("D1", "D4")},
}
IDS = {"f401bc": "0x423", "f401de": "0x433", "f410": "0x458",
       "f411": "0x431", "f446": "0x421", "f40x41x": "0x413",
       "f412": "0x441", "f413423": "0x463", "f42x43x": "0x419",
       "f469479": "0x434"}
BATCH_SERIES = {"F4-B1": {"STM32F401", "STM32F410", "STM32F411", "STM32F446"},
                "F4-B2": {"STM32F405", "STM32F407", "STM32F415", "STM32F417", "STM32F412"},
                "F4-B3": {"STM32F413", "STM32F423"},
                "F4-B4": {"STM32F427", "STM32F429", "STM32F437", "STM32F439",
                          "STM32F469", "STM32F479"}}


def _require(ok: bool, reason: str) -> None:
    if not ok:
        raise DeviceCatalogIntegrityError("STM32F4 qualification: " + reason)


def _load(root: Path, rel: str) -> dict[str, Any]:
    return json.loads((root / rel).read_text(encoding="utf-8"))


def _sha(root: Path, rel: str) -> str:
    return hashlib.sha256((root / rel).read_bytes()).hexdigest()


def _sectors(size_kib: int, dual: bool) -> list[dict[str, Any]]:
    """Independent reference for pinned driver setup_bank and FLASH_CR.SNB."""
    out: list[dict[str, Any]] = []
    address = 0x08000000
    for bank in range(2 if dual else 1):
        remaining = size_kib // 2 if dual else size_kib
        local = 0
        while remaining:
            unit = 16 if local < 4 else 64 if local == 4 else 128
            _require(remaining >= unit, "partial physical sector")
            encoding = local | (0x10 if bank else 0)
            out.append({"address": f"0x{address:08X}", "size_bytes": unit * 1024,
                        "bank": bank + 1, "logical_index": len(out),
                        "hardware_sector_encoding": encoding,
                        "flash_cr_snb_bits": encoding << 3,
                        "protection_bit": (14 if size_kib == 1536 and local == 15
                                           else local + 12 * bank if dual else local)})
            address += unit * 1024
            remaining -= unit
            local += 1
    _require(address == 0x08000000 + size_kib * 1024, "sector extent")
    return out


def _variants(size_kib: int) -> list[dict[str, Any]]:
    modes = [("single", False)] if size_kib != 2048 else [("dual", True)]
    if size_kib == 1024:
        modes.append(("dual", True))
    return [{"bank_mode": mode, "db1m": (int(dual) if size_kib == 1024 else None),
             "sectors": _sectors(size_kib, dual)} for mode, dual in modes]


class Stm32F4QualificationProvider:
    def __init__(self, catalog: DeviceCatalog, root: Path) -> None:
        packet, lock = _load(root, PACKET), _load(root, LOCK)
        provider = packet["provider"]
        engine = _load(root, ENGINE)["upstream"]
        artifact = _load(root, ARTIFACTS)["artifacts"]["x86_64"]
        _require(lock["source_lock_id"] == packet["provider_source_lock_id"]
                 == "plasma-openocd-stm32f4-5088-v1", "source lock ID")
        _require(provider == lock["provider"] and provider["provider_id"] == "plasma-openocd"
                 and provider["version"] == engine["version"] == "0.12.0+dev"
                 and provider["source_commit"] == engine["commit"]
                 == "5088db4c9154ca833c6d558381074b33672e127a"
                 and provider["engine_id_x86_64"] == artifact["engine_id"]
                 and provider["artifact_sha256_x86_64"] == artifact["artifact_sha256"]
                 and provider["target_config"] == CFG and provider["flash_driver"] == DRIVER,
                 "Unified Engine identity drift")
        _require(lock["qualification_packet"] == {"path": PACKET, "sha256": _sha(root, PACKET)},
                 "qualification packet hash")
        verify_family_catalog_source(root, MANIFEST, CATALOG, VENDOR, "STM32F4",
                                     packet["canonical_catalog_sha256"])
        _require(packet["canonical_catalog_sha256"] == _sha(root, CATALOG),
                 "canonical inventory hash")
        _require(packet["status"] == "reviewed_source_only"
                 and packet["reviewed_operation_scope"] == list(OPERATIONS)
                 and packet["non_claims"] == {"physical_programming_qualified": False,
                                              "installed_runtime_attested": False,
                                              "hardware_runtime_ready": False,
                                              "l3_promoted": False}
                 and not packet["blocked_candidates"], "source-only boundary")
        _require(set(lock["files"]) == set(SOURCE_SHA256), "Provider file set")
        for name, expected in SOURCE_SHA256.items():
            item = lock["files"][name]
            _require(item["sha256"] == expected and len(item["git_blob_sha1"]) == 40,
                     "reviewed Provider source drift: " + name)
        docs = packet["official_documents"]
        _require({key: value["pdf_sha256"] for key, value in docs.items()}
                 == lock["official_document_sha256"], "official document hash lock")
        for name, item in docs.items():
            _require(item["url"].startswith("https://www.st.com/resource/en/")
                     and "Rev " in item["document"]
                     and len(item["pdf_sha256"]) == 64 and item["reviewed_sections"]
                     and item["applicability"], "official document metadata: " + name)
        paths = {g["programming_profile_path"] for g in packet["device_classes"].values()}
        paths |= {f"data/ic-support/profiles/memory-geometry/{r['geometry_id']}.json"
                  for r in packet["records"]}
        _require(paths == set(lock["profiles"]), "profile set")
        profiles = {}
        for path in paths:
            _require(_sha(root, path) == lock["profiles"][path], "profile hash: " + path)
            value = _load(root, path)
            _require(value["provider_source_lock_id"] == lock["source_lock_id"]
                     and value["status"] == "reviewed_source_only"
                     and value["profile_id"] not in profiles
                     and value["evidence"]
                     and all(ref["source_id"] in docs and ref["sections"]
                             for ref in value["evidence"]), "profile provenance: " + path)
            profiles[value["profile_id"]] = value
        for name, group in packet["device_classes"].items():
            p = profiles[group["programming_profile_id"]]
            data = p["data"]
            _require(name in IDS and group["device_id"] == IDS[name]
                     and group["reviewed_rev_ids"]
                     and all(isinstance(rev, str) and re.fullmatch(r"0x[0-9A-F]{4}", rev)
                             for rev in group["reviewed_rev_ids"])
                     and p["kind"] == "programming"
                     and p["scope"]["exact_device_id"] == IDS[name]
                     and p["scope"]["series"] == group["series"]
                     and p["scope"]["base_devices"] == group["base_devices"]
                     and data["expected_device_id"] == IDS[name]
                     and data["device_id_register"] == "0xE0042000"
                     and data["flash_size_register"] == "0x1FFF7A22"
                     and data["supported_flash_sizes_bytes"] == group["supported_flash_sizes_bytes"]
                     and data["flash_size_read_fail_closed"] is True
                     and data["user_flash_size_override_as_authority"] is False
                     and data["electrical"]["vdd_programming_v"] == {"min": 2.4, "max": 3.6}
                     and data["electrical"]["psize_program"] == "x16"
                     and data["electrical"]["psize_erase"] == "x8"
                     and data["program_granularity_bytes"] == 2
                     and data["control_bits"] == {"PG": "0x00000001", "SER": "0x00000002",
                                                  "MER": "0x00000004", "STRT": "0x00010000",
                                                  "LOCK": "0x80000000"}
                     and data["operation_mode_bits"] == ["PG", "SER"]
                     and data["operation_mode_mask"] == "0x00000003"
                     and data["allowed_bank_modes"] ==
                     (["single", "dual"] if name in ("f42x43x", "f469479") else ["single"])
                     and data["required_protection"] == {"rdp_level": 0,
                                                         "wrp_unprotected": True,
                                                         "pcrop_disabled": True},
                     "programming class: " + name)
        with (root / CATALOG).open(newline="", encoding="utf-8") as fh:
            inventory = {r["icpn"]: r for r in csv.DictReader(fh)}
        _require(len(inventory) == len(packet["records"]) == 387
                 and len({r["icpn"] for r in packet["records"]}) == 387
                 and {r["icpn"] for r in packet["records"]} == set(inventory)
                 and Counter(r["batch"] for r in packet["records"]) ==
                 {"F4-B1": 119, "F4-B2": 95, "F4-B3": 39, "F4-B4": 134},
                 "387 exact inventory reconciliation")
        records = {}
        for entry in packet["records"]:
            icpn = entry["icpn"]
            row = catalog.resolve(VENDOR, icpn)
            source = inventory[icpn]
            group = packet["device_classes"][entry["device_class"]]
            size = entry["flash_size_bytes"]
            route = f"{entry['package']}/{entry['pin_count']}"
            pinmap = PIN_CLASSES[entry["device_class"]].get(route,
                       ({} if entry["device_class"] == "f469479" else PIN_COMMON).get(route))
            geom = profiles[entry["geometry_id"]]
            profile = profiles[entry["profile_id"]]
            doc_ids = entry["official_document_ids"]
            _require(row is not None and row.production_admitted
                     and row.identity_state == "IDENTIFIED" and row.mapping_status == "mapped"
                     and row.target_config == CFG and row.subfamily == source["series"] == entry["series"]
                     and row.base_device == source["base_device"] == entry["base_device"]
                     and row.package == source["package"] == entry["package"]
                     and int(row.pin_count or 0) == int(source["pin_count"]) == entry["pin_count"]
                     and row.flash_size == source["flash_size"] == f"{size // 1024} KiB"
                     and (row.option_suffix or "") == source["option_suffix"] == entry["option_suffix"]
                     and row.source_reference == source["source_reference"] == entry["source_reference"]
                     and entry["series"] in BATCH_SERIES[entry["batch"]]
                     and entry["series"] in group["series"]
                     and entry["base_device"] in group["base_devices"]
                     and entry["device_id"] == group["device_id"]
                     and size in group["supported_flash_sizes_bytes"]
                     and entry["profile_id"] == group["programming_profile_id"]
                     and profile["data"]["supported_flash_sizes_bytes"] == group["supported_flash_sizes_bytes"]
                     and pinmap == (entry["swdio_pin"], entry["swclk_pin"])
                     and entry["swdio_signal"] == "PA13/JTMS/SWDIO"
                     and entry["swclk_signal"] == "PA14/JTCK/SWCLK"
                     and packet["package_routes_by_series"][entry["series"]][route]
                     == {"swdio": pinmap[0], "swclk": pinmap[1]}
                     and geom["kind"] == "memory_geometry"
                     and geom["data"]["main_flash_size_bytes"] == size
                     and geom["data"]["program_unit_bytes"] == 2
                     and geom["data"]["variants"] == _variants(size // 1024)
                     and len(doc_ids) == 3 and all(x in docs for x in doc_ids)
                     and entry["series"] in docs[doc_ids[0]]["applicability"]
                     and entry["base_device"] in docs[doc_ids[1]]["applicability"]
                     and entry["base_device"] in docs[doc_ids[2]]["applicability"],
                     "exact identity/route/geometry/doc drift: " + icpn)
            records[(VENDOR, icpn)] = entry
        self._records = records
        self._packet = packet
        self._profiles = profiles
        self._provider = {"provider_id": "plasma-openocd", "version": provider["version"],
                          "source_commit": provider["source_commit"],
                          "runtime_id": provider["engine_id_x86_64"],
                          "target_config": CFG, "flash_driver": "stm32f2x"}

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
        geometry = self._profiles[entry["geometry_id"]]["data"]
        return {"schema_version": "1.0.0", "registry_id": self._packet["qualification_id"],
                "software_state": "SUPPORTED", "reviewed": True,
                "provider": dict(self._provider),
                "operations": {op: {"state": "SUPPORTED", "scope": "host_only_source_review"}
                               for op in OPERATIONS},
                "programming": {"programming_profile_id": entry["profile_id"],
                                "memory_geometry_profile_id": entry["geometry_id"],
                                "debug_transport": ["SWD"],
                                "electrical": profile["data"]["electrical"],
                                "flash_geometry": {"main_flash_start": "0x08000000",
                                                   "main_flash_size_bytes": geometry["main_flash_size_bytes"],
                                                   "erase_unit": "sector", "program_unit": "halfword",
                                                   "program_unit_bytes": 2,
                                                   "variants": [{**variant,
                                                                 "db1m": (0 if geometry["main_flash_size_bytes"] == 512 * 1024
                                                                           else variant["db1m"])
                                                                 if entry["device_class"] in ("f42x43x", "f469479")
                                                                 else None}
                                                                for variant in geometry["variants"]
                                                                if variant["bank_mode"] in profile["data"]["allowed_bank_modes"]]},
                                "blocked_operations": self._packet["blocked_operations"],
                                "backend_constraints": self._packet["runtime_limits"]},
                "installed_runtime_attested": False,
                "hardware_runtime_ready": False,
                "physical_programming_qualified": False}


@lru_cache(maxsize=1)
def get_default_stm32f4_qualification_provider() -> Stm32F4QualificationProvider | None:
    root = default_runtime_evidence_root()
    if not source_files_available(root, (PACKET, LOCK, CATALOG, MANIFEST,
                                         ENGINE, ARTIFACTS)):
        return None
    assert root is not None
    return Stm32F4QualificationProvider(get_default_device_catalog(), root)
