"""Pinned, source-only STM32F2 main-Flash qualification for exact ICPNs."""
from __future__ import annotations

import csv
import hashlib
import json
from collections import Counter
from functools import lru_cache
from pathlib import Path
from typing import Any

from plasma_web.device_catalog import DeviceCatalog, DeviceCatalogIntegrityError, get_default_device_catalog
from plasma_web.device_catalog import verify_family_catalog_source
from plasma_web.runtime_evidence_root import default_runtime_evidence_root, source_files_available

VENDOR = "STMicroelectronics"
PACKET = "release/openocd-qualification/plasma-openocd-5088-stm32f2-20261203-v1.json"
LOCK = "release/openocd-qualification/plasma-openocd-stm32f2-5088-source-lock-v1.json"
CATALOG = "data/device-catalog/research/stm32f2-commercial-icpn.csv"
MANIFEST = "data/device-catalog/production/icpn-v1-manifest.json"
ENGINE = "release/plasma-openocd-engine.json"
ARTIFACTS = "release/plasma-openocd-engine-artifacts.json"
CFG = "tcl/target/stm32f2x.cfg"
DRIVER = "src/flash/nor/stm32f2x.c"
OPERATIONS = ("probe", "erase", "program", "read", "verify")
SOURCE_SHA256 = {
    "target_config": "244d3ed8cf5046a90c5dfdc7845ee491935a06f8ea1fae9aa531122956bed7a1",
    "flash_driver": "7b79fe90aa4ef873eb333a21b656665669abf33f70fc4a883bb1605e938a326a",
    "block_write_loader": "e665dbfa1386e1352685ad741b8187376c40f61f94acfbf819acc1be4803f9f3",
}
PIN_COMMON = {"LQFP/64": ("46", "49"), "LQFP/100": ("72", "76"),
              "LQFP/144": ("105", "109"), "LQFP/176": ("124", "137"),
              "UFBGA/176": ("A15", "A14"), "WLCSP/66": ("B2", "A1")}
IDS = {"f20x21x": "0x411"}
SIZES = (128, 256, 512, 768, 1024)
REV_IDS = ["0x2001", "0x2003", "0x2007", "0x200F", "0x201F", "0x203F"]
BATCH_SERIES = {s: {s} for s in ("STM32F205", "STM32F207", "STM32F215", "STM32F217")}
OFFICIAL_DOCS = {
    "rm0033": "2a8c7abda8eee02ef2c5228717375a5ddce8f2aa9546a3e6b2a1b66205b3282d",
    "pm0059": "73cab37290a3d085d66c421f84af29b4d4d6bb629144fe05703b3717c7209637",
    "pm0056": "5518dd7166f9aa0579a4d6924a780bcba0000a03107e671d7418f6769a52911a",
    "ds6329": "774f5ff3acf8fdf57aaed4543da017f03576473abffe24b205a70d748752add5",
    "ds6697": "081e0a9e956467f5ad369a141a0406f830f20051841ac0398f1e929f0afd621f",
    "es0005": "e74e11e81504eaed6df11c2bbeb7819ec7481cc451969732e9363ca7fbf4934a",
}


def _require(ok: bool, reason: str) -> None:
    if not ok:
        raise DeviceCatalogIntegrityError("STM32F2 qualification: " + reason)


def _load(root: Path, rel: str) -> dict[str, Any]:
    return json.loads((root / rel).read_text(encoding="utf-8"))


def _sha(root: Path, rel: str) -> str:
    return hashlib.sha256((root / rel).read_bytes()).hexdigest()


def _variants(size_kib: int) -> list[dict[str, Any]]:
    """Independent exact-capacity single-bank sector reference (PM0059 Table 2)."""
    _require(size_kib in SIZES, "unsupported capacity")
    sectors = []
    address = 0x08000000
    remaining = size_kib
    while remaining:
        index = len(sectors)
        size = 16 if index < 4 else 64 if index == 4 else 128
        _require(remaining >= size, "partial physical sector")
        sectors.append({"address": f"0x{address:08X}", "size_bytes": size * 1024,
                        "bank": 1, "logical_index": index,
                        "hardware_sector_encoding": index,
                        "flash_cr_snb_bits": index << 3, "protection_bit": index})
        remaining -= size
        address += size * 1024
    return [{"bank_mode": "single", "db1m": None, "sectors": sectors}]


class Stm32F2QualificationProvider:
    def __init__(self, catalog: DeviceCatalog, root: Path) -> None:
        packet, lock = _load(root, PACKET), _load(root, LOCK)
        provider = packet["provider"]
        engine = _load(root, ENGINE)["upstream"]
        artifact = _load(root, ARTIFACTS)["artifacts"]["x86_64"]
        _require(lock["source_lock_id"] == packet["provider_source_lock_id"]
                 == "plasma-openocd-stm32f2-5088-v1", "source lock ID")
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
        verify_family_catalog_source(root, MANIFEST, CATALOG, VENDOR, "STM32F2",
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
                 == lock["official_document_sha256"] == OFFICIAL_DOCS, "official document hash lock")
        for name, item in docs.items():
            _require(item["url"].startswith("https://www.st.com/resource/en/")
                     and "Rev " in item["document"]
                     and len(item["pdf_sha256"]) == 64 and item["byte_length"] > 0
                     and item["cover_revision"] and item["reviewed_sections"]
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
                     and group["reviewed_rev_ids"] == REV_IDS
                     and group["supported_flash_sizes_bytes"] == [k * 1024 for k in SIZES]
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
                     and data["allowed_bank_modes"] == ["single"]
                     and data["required_protection"] == {"rdp_level": 0,
                                                         "wrp_unprotected": True},
                     "programming class: " + name)
        with (root / CATALOG).open(newline="", encoding="utf-8") as fh:
            inventory = {r["icpn"]: r for r in csv.DictReader(fh)}
        _require(len(inventory) == len(packet["records"]) == 105
                 and len({r["icpn"] for r in packet["records"]}) == 105
                 and {r["icpn"] for r in packet["records"]} == set(inventory)
                 and Counter(r["batch"] for r in packet["records"]) ==
                 {"STM32F205": 47, "STM32F207": 33, "STM32F215": 12, "STM32F217": 13},
                 "105 exact inventory reconciliation")
        records = {}
        for entry in packet["records"]:
            icpn = entry["icpn"]
            row = catalog.resolve(VENDOR, icpn)
            source = inventory[icpn]
            group = packet["device_classes"][entry["device_class"]]
            size = entry["flash_size_bytes"]
            route = f"{entry['package']}/{entry['pin_count']}"
            pinmap = PIN_COMMON.get(route)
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
                     and doc_ids == ["rm0033", "ds6329" if entry["series"].startswith("STM32F20") else "ds6697", "es0005"]
                     and all(x in docs for x in doc_ids)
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
                                                   "variants": geometry["variants"]},
                                "blocked_operations": self._packet["blocked_operations"],
                                "backend_constraints": self._packet["runtime_limits"]},
                "installed_runtime_attested": False,
                "hardware_runtime_ready": False,
                "physical_programming_qualified": False}


@lru_cache(maxsize=1)
def get_default_stm32f2_qualification_provider() -> Stm32F2QualificationProvider | None:
    root = default_runtime_evidence_root()
    if not source_files_available(root, (PACKET, LOCK, CATALOG, MANIFEST,
                                         ENGINE, ARTIFACTS)):
        return None
    assert root is not None
    return Stm32F2QualificationProvider(get_default_device_catalog(), root)
