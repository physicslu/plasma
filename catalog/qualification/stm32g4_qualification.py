"""Exact STM32G4 source-only qualification, reusing Unified Engine and existing registry."""
from __future__ import annotations

import csv
import hashlib
import json
import re
from collections import Counter
from copy import deepcopy
from functools import lru_cache
from pathlib import Path

from plasma_web.device_catalog import DeviceCatalog, DeviceCatalogIntegrityError, get_default_device_catalog
from plasma_web.runtime_evidence_root import default_runtime_evidence_root, source_files_available
from plasma_web.catalog_product_projection import project_page_bank_variants

VENDOR = "STMicroelectronics"
PACKET = "data/ic-support/research/stm32g4-qualification-candidates-v1.json"
PACKET_BLOB = "daff8fa1ad8f28ea5179b555eca7b1c798b3a108"
CATALOG = "data/device-catalog/research/stm32g4-commercial-icpn.csv"
ENGINE = "release/plasma-openocd-engine.json"
ARTIFACTS = "release/plasma-openocd-engine-artifacts.json"
CFG = "tcl/target/stm32g4x.cfg"
SOURCE_COMMIT = "5088db4c9154ca833c6d558381074b33672e127a"
CFG_BLOB = "795de43b87b41cf70058a3b55685e6cf8f8e6abf"
DRIVER_BLOB = "efdbccb3c189acc661633b005e2c11ba02950379"
HEADER_BLOB = "7ee62d6636c9c353b67c50da403f54c96b4d5a5e"
PIN_COMMIT = "45c04599e2e0a788c5ed9b6218dc5a28a36041f7"
LOCK_ID = "plasma-openocd-stm32g4-5088-v1"
OPERATIONS = ("probe", "erase", "program", "read", "verify")
BATCHES = {"G4-B1": 66, "G4-B2": 50, "G4-B3": 80, "G4-B4": 77}
DEVICES = {"0x468": (("0x2001",), (32, 64, 128)), "0x479": (("0x1000",), (256, 512)),
           "0x469": (("0x2001",), (128, 256, 512))}
BLOCKED = ("mass_erase", "full_bank_mass_erase", "readout_unlock", "option_erase", "option_write",
           "security_mutation", "otp_program", "qspi_program", "bank_mode_change", "bank_swap", "fast_row_program")


def _require(ok: bool, reason: str) -> None:
    if not ok:
        raise DeviceCatalogIntegrityError("STM32G4 qualification: " + reason)


def _blob(raw: bytes) -> str:
    return hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()


def _load(root: Path, name: str, expected: str | None = None) -> dict:
    raw = (root / name).read_bytes()
    _require(expected is None or _blob(raw) == expected, "source lock drift: " + name)
    return json.loads(raw)


def flash_geometry(device_id: str, size: int) -> dict:
    _require(device_id in DEVICES and type(size) is int and
             size in tuple(x * 1024 for x in DEVICES[device_id][1]), "unsupported exact capacity")
    result = {"main_flash_start": "0x08000000", "main_flash_size_bytes": size,
              "erase_unit": "page", "program_unit": "doubleword", "program_unit_bytes": 8}
    if device_id != "0x469":
        result.update(erase_unit_bytes=2048, page_count=size // 2048)
        return result
    variants = []
    for dbank in (0, 1):
        count, page = dbank + 1, 2048 if dbank else 4096
        variants.append({"bank_mode": "dual" if dbank else "single", "dbank": dbank,
                         "erase_unit_bytes": page, "page_count": size // page,
                         "banks": [{"bank": i + 1, "start": f"0x{0x08000000 + i * 0x40000:08X}",
                                    "size_bytes": size // count, "page_count": size // count // page,
                                    "first_page_index": i * (size // count // page)}
                                   for i in range(count)]})
    result["variants"] = variants
    _require(project_page_bank_variants(result) == variants, "DBANK geometry projection")
    return result


class Stm32G4QualificationProvider:
    def __init__(self, catalog: DeviceCatalog, root: Path) -> None:
        packet = _load(root, PACKET, PACKET_BLOB)
        engine = _load(root, ENGINE)["upstream"]
        artifact = _load(root, ARTIFACTS)["artifacts"]["x86_64"]
        _require(packet["status"] == "reviewed_source_only"
                 and packet["provider_source_lock_id"] == LOCK_ID
                 and packet["provider"] == {"source_commit": SOURCE_COMMIT, "target_config": CFG,
                     "target_config_blob": CFG_BLOB, "flash_driver": "src/flash/nor/stm32l4x.c",
                     "flash_driver_blob": DRIVER_BLOB, "driver_header_blob": HEADER_BLOB}
                 and engine["commit"] == SOURCE_COMMIT and engine["version"] == "0.12.0+dev"
                 and packet["reviewed_operation_scope"] == list(OPERATIONS)
                 and packet["blocked_operations"] == list(BLOCKED) and not packet["pending_reviews"]
                 and packet["non_claims"] == {"physical_programming_qualified": False,
                     "runtime_execution_authorized": False, "installed_runtime_attested": False,
                     "hardware_runtime_ready": False, "l3_promoted": False}, "source-only boundary")
        pins = packet["manufacturer_pin_source"]["files"]
        _require(packet["manufacturer_pin_source"]["commit"] == PIN_COMMIT and len(pins) == 72
                 and all(v["status"] == "observed" and re.fullmatch(r"[0-9a-f]{40}", v["git_blob_sha1"])
                         for v in pins.values()), "pin source lock")
        raw = (root / CATALOG).read_bytes()
        _require(_blob(raw) == packet["catalog_blob_sha1"], "exact catalog lock")
        inventory = {r["icpn"]: r for r in csv.DictReader(raw.decode().splitlines())}
        records = packet["records"]
        _require(len(records) == len(inventory) == 273 and {r["icpn"] for r in records} == set(inventory)
                 and Counter(r["batch"] for r in records) == BATCHES
                 and packet["reviewed_exact_keys"] == [[VENDOR, r["icpn"]] for r in records], "exact reconciliation")
        profiles = {path: _load(root, path, sha) for path, sha in packet["reviewed_profiles"].items()}
        _require(len(profiles) == 11 and all(p["status"] == "reviewed_source_only"
                 and p["provider_source_lock_id"] == LOCK_ID and p["evidence"] for p in profiles.values()), "profile locks")
        groups = packet["device_classes"]
        _require(set(groups) == set(DEVICES), "device class set")
        for devid, group in groups.items():
            revs, sizes = DEVICES[devid]
            data = profiles[group["programming_profile_path"]]["data"]
            _require(group["device_id"] == devid and group["reviewed_rev_ids"] == list(revs)
                     and data["expected_device_id"] == devid and data["reviewed_rev_ids"] == list(revs)
                     and data["supported_flash_sizes_bytes"] == [x * 1024 for x in sizes]
                     and data["flash_size_register"] == "0x1FFF75E0"
                     and data["device_id_register"] == "0xE0042000"
                     and data["flash_register_base"] == "0x40022000"
                     and data["flash_size_read_fail_closed"] is True
                     and data["user_flash_size_override_as_authority"] is False
                     and data["program_granularity_bytes"] == 8
                     and data["required_protection"] == {"rdp_level": 0, "wrp_unprotected": True,
                          "pcrop_disabled": True, "securable_areas_inactive": True}
                     and data["work_area"] == {"start": "0x20000000", "size_bytes": 16384,
                          "exclusive_sram1": True, "config_override": "WORKAREASIZE=0x4000"}
                     and data["electrical"]["vdd_programming_v"] == {"min": 2.7, "max": 3.6}
                     and data["control_bits"]["BKER"] == "0x00000800", "programming class " + devid)
        self._entries = {}
        for entry in records:
            icpn, devid, size = entry["icpn"], entry["device_id"], entry["flash_size_bytes"]
            row, source, group = catalog.resolve(VENDOR, icpn), inventory[icpn], groups[devid]
            geom = profiles[entry["geometry_path"]]
            data = geom["data"]
            projected = flash_geometry(devid, size)
            if devid == "0x469":
                _require(data["variants"] == projected["variants"] and
                         data["main_flash_end"] == f"0x{0x08040000 + size // 2 - 1:08X}", "DBANK profile")
            else:
                _require(data["page_size_bytes"] == data["erase_granularity_bytes"] == 2048
                         and data["page_count"] == size // 2048 and data["program_granularity_bytes"] == 8
                         and data["main_flash_end"] == f"0x{0x08000000 + size - 1:08X}", "fixed page profile")
            if entry["pin_source"]:
                pin = pins[entry["pin_source"]]
                pattern = re.sub(r"\(([A-Z0-9-]+)\)", lambda m: "[" + m.group(1).replace("-", "") + "]",
                                 Path(entry["pin_source"]).stem)
                pattern = re.sub(r"x$", "[0-9]", pattern)
                _require(re.fullmatch(pattern + "(?:TR)?", icpn) is not None
                         and devid == "0x" + pin["die"] and size // 1024 in pin["flash_kib"]
                         and pin["package"] == entry["package"] + str(entry["pin_count"])
                         and pin["ram_kib"] >= 16
                         and pin["pins"]["PA13"] == {"position": entry["observed_swdio"], "signal": True}
                         and pin["pins"]["PA14"] == {"position": entry["observed_swclk"], "signal": True},
                         "exact XML applicability: " + icpn)
                document_ids = group["document_ids"]
            else:
                supplemental = entry["supplemental_pin_evidence"]
                _require(icpn == "STM32G491RCY6TR" and devid == "0x479" and size == 262144
                         and entry["package"] == "WLCSP" and entry["pin_count"] == 64
                         and supplemental["document"] == "DS13122 Rev 4"
                         and supplemental["PA13"] == entry["observed_swdio"] == "C3"
                         and supplemental["PA14"] == entry["observed_swclk"] == "C4"
                         and supplemental["raw_pdf_bytes"] == "NOT_ATTESTED", "exact DS13122 exception")
                document_ids = group["document_ids"] + ["st_ds13122_rev4_g4"]
            _require(row is not None and row.production_admitted and row.identity_state == "IDENTIFIED"
                     and row.mapping_status == "mapped"
                     and row.target_config == source["openocd_target_config"] == entry["target_config"] == CFG
                     and row.subfamily == source["series"] == entry["series"]
                     and row.base_device == source["base_device"] == entry["base_device"]
                     and row.package == source["package"] == entry["package"]
                     and int(row.pin_count or 0) == int(source["pin_count"]) == entry["pin_count"]
                     and row.flash_size == source["flash_size"] == f"{size // 1024} KiB"
                     and (row.option_suffix or "") == source["option_suffix"] == entry["option_suffix"]
                     and row.source_reference == source["source_reference"] == entry["source_reference"]
                     and entry["series"] in group["series"] and entry["base_device"] in group["base_devices"]
                     and not entry["pin_source_issues"] and entry["observed_swdio"] != entry["observed_swclk"]
                     and entry["official_document_ids"] == document_ids
                     and all(k in packet["official_documents"] for k in document_ids)
                     and entry["programming_profile_id"] == group["programming_profile_id"]
                     and entry["geometry_path"] in group["geometry_paths"] and geom["profile_id"] == entry["geometry_id"]
                     and geom["kind"] == "memory_geometry" and data["main_flash_size_bytes"] == size
                     and data["main_flash_start"] == projected["main_flash_start"], "exact identity/profile drift: " + icpn)
            self._entries[(VENDOR, icpn)] = entry
        self._profiles, self._groups, self._packet = profiles, groups, packet
        self._provider = {"provider_id": "plasma-openocd", "version": engine["version"],
                          "source_commit": SOURCE_COMMIT, "runtime_id": artifact["engine_id"],
                          "target_config": CFG, "flash_driver": "stm32l4x"}

    @property
    def reviewed_exact_keys(self) -> tuple[tuple[str, str], ...]:
        return tuple(self._entries)

    def lookup(self, manufacturer: str, exact_icpn: str) -> dict | None:
        return self.describe(manufacturer, exact_icpn) if (manufacturer, exact_icpn) in self._entries else None

    def describe(self, manufacturer: str, exact_icpn: str) -> dict:
        entry = self._entries.get((manufacturer, exact_icpn))
        if entry is None:
            return {"software_state": "UNKNOWN", "reviewed": False}
        program = self._profiles[self._groups[entry["device_id"]]["programming_profile_path"]]["data"]
        return {"schema_version": "1.0.0", "registry_id": LOCK_ID, "software_state": "SUPPORTED",
                "reviewed": True, "provider": dict(self._provider),
                "operations": {op: {"state": "SUPPORTED", "scope": "host_only_source_review"} for op in OPERATIONS},
                "programming": {"programming_profile_id": entry["programming_profile_id"],
                                "memory_geometry_profile_id": entry["geometry_id"], "debug_transport": ["SWD"],
                                "electrical": deepcopy(program["electrical"]),
                                "flash_geometry": flash_geometry(entry["device_id"], entry["flash_size_bytes"]),
                                "blocked_operations": list(BLOCKED), "backend_constraints": list(self._packet["runtime_limits"])},
                "installed_runtime_attested": False, "hardware_runtime_ready": False,
                "physical_programming_qualified": False}


@lru_cache(maxsize=1)
def get_default_stm32g4_qualification_provider() -> Stm32G4QualificationProvider | None:
    root = default_runtime_evidence_root()
    if not source_files_available(root, (PACKET, CATALOG, ENGINE, ARTIFACTS)):
        return None
    assert root is not None
    return Stm32G4QualificationProvider(get_default_device_catalog(), root)
