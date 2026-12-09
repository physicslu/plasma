"""STM32F7 exact ICPN source-only qualification using the existing Unified Engine."""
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

VENDOR = "STMicroelectronics"
PACKET = "data/ic-support/research/stm32f7-qualification-candidates-v1.json"
PACKET_BLOB = "55878112b3e7ac976aacbe47825edef47cf4b1a7"
CATALOG = "data/device-catalog/research/stm32f7-commercial-icpn.csv"
ENGINE = "release/plasma-openocd-engine.json"
ARTIFACTS = "release/plasma-openocd-engine-artifacts.json"
CFG = "tcl/target/stm32f7x.cfg"
SOURCE_COMMIT = "5088db4c9154ca833c6d558381074b33672e127a"
CFG_BLOB = "345995c37f7b294911f93ca7b0df86495358579a"
DRIVER_BLOB = "5276d323c98e4c1c67ac4826b238e9f65f2c309f"
PIN_COMMIT = "45c04599e2e0a788c5ed9b6218dc5a28a36041f7"
LOCK_ID = "plasma-openocd-stm32f7-5088-v1"
OPERATIONS = ("probe", "erase", "program", "read", "verify")
BATCHES = {"F7-B1": 53, "F7-B2": 54, "F7-B3": 66}
DEVICES = {"F7-B1": ("0x452", ("0x1000",), 128, "0x1FF07A22"),
           "F7-B2": ("0x449", ("0x1001",), 256, "0x1FF0F442"),
           "F7-B3": ("0x451", ("0x1000", "0x1001"), 256, "0x1FF0F442")}
BLOCKED = ("mass_erase", "full_bank_mass_erase", "readout_unlock", "option_erase",
           "option_write", "security_mutation", "otp_program", "qspi_program",
           "itcm_alias_program", "bank_mode_change")


def _require(ok: bool, reason: str) -> None:
    if not ok:
        raise DeviceCatalogIntegrityError("STM32F7 qualification: " + reason)


def _blob(raw: bytes) -> str:
    return hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()


def _load(root: Path, name: str, expected: str | None = None) -> dict:
    raw = (root / name).read_bytes()
    _require(expected is None or _blob(raw) == expected, "source lock drift: " + name)
    return json.loads(raw)


def sector_variants(batch: str, size: int) -> list[dict]:
    """Independent F7 main-Flash reference from RM0431/RM0385/RM0410 and SNB."""
    _require(batch in DEVICES, "unknown device class")
    allowed = {"F7-B1": (64, 256, 512), "F7-B2": (64, 512, 1024),
               "F7-B3": (1024, 2048)}
    _require(type(size) is int and size in tuple(n * 1024 for n in allowed[batch]),
             "unsupported exact capacity")
    variants = []
    # 1 MiB dual-bank nWRP projection differs from fixed bank-2 bits: exclude.
    for dual in (False, True) if batch == "F7-B3" and size == 2 * 1024 * 1024 else (False,):
        address, sectors = 0x08000000, []
        maximum = DEVICES[batch][2] // (2 if dual else 1)
        for bank in range(2 if dual else 1):
            remaining, local = size // (2 if dual else 1), 0
            while remaining:
                unit = (maximum // 8 if local < 4 else maximum // 2 if local == 4 else maximum) * 1024
                _require(remaining >= unit, "partial sector")
                snb = local | (0x10 if bank else 0)
                sectors.append({"address": f"0x{address:08X}", "size_bytes": unit,
                                "bank": bank + 1, "logical_index": len(sectors),
                                "hardware_sector_encoding": snb, "flash_cr_snb_bits": snb << 3,
                                "protection_bit": local // 2 + 6 * bank if dual else local})
                remaining -= unit
                address += unit
                local += 1
        _require(address == 0x08000000 + size, "sector extent")
        variants.append({"bank_mode": "dual" if dual else "single",
                         "ndbank": int(not dual) if batch == "F7-B3" else None,
                         "sectors": sectors})
    return variants


class Stm32F7QualificationProvider:
    def __init__(self, catalog: DeviceCatalog, root: Path) -> None:
        packet = _load(root, PACKET, PACKET_BLOB)
        engine = _load(root, ENGINE)["upstream"]
        artifact = _load(root, ARTIFACTS)["artifacts"]["x86_64"]
        _require(packet["provider_source_lock_id"] == LOCK_ID
                 and packet["status"] == "reviewed_source_only"
                 and packet["provider"] == {
                     "source_commit": SOURCE_COMMIT, "target_config": CFG,
                     "target_config_blob": CFG_BLOB, "flash_driver": "src/flash/nor/stm32f2x.c",
                     "flash_driver_blob": DRIVER_BLOB}
                 and engine["commit"] == SOURCE_COMMIT and engine["version"] == "0.12.0+dev"
                 and packet["reviewed_operation_scope"] == list(OPERATIONS)
                 and packet["blocked_operations"] == list(BLOCKED)
                 and not packet["pending_reviews"]
                 and packet["non_claims"] == {
                     "physical_programming_qualified": False, "runtime_execution_authorized": False,
                     "installed_runtime_attested": False, "hardware_runtime_ready": False,
                     "l3_promoted": False}, "provider/source-only boundary")
        pin_source = packet["manufacturer_pin_source"]
        pins = pin_source["files"]
        _require(pin_source["commit"] == PIN_COMMIT and len(pins) == 82
                 and all(v["status"] == "observed" and re.fullmatch(r"[0-9a-f]{40}", v["git_blob_sha1"])
                         for v in pins.values()), "manufacturer pin evidence")
        raw = (root / CATALOG).read_bytes()
        _require(_blob(raw) == packet["catalog_blob_sha1"], "exact catalog lock")
        inventory = {r["icpn"]: r for r in csv.DictReader(raw.decode().splitlines())}
        records = packet["records"]
        _require(len(records) == len(inventory) == 173
                 and len({r["icpn"] for r in records}) == 173
                 and {r["icpn"] for r in records} == set(inventory)
                 and Counter(r["batch"] for r in records) == BATCHES
                 and packet["reviewed_exact_keys"] == [[VENDOR, r["icpn"]] for r in records],
                 "exact candidate reconciliation")
        profiles = {path: _load(root, path, sha) for path, sha in packet["reviewed_profiles"].items()}
        _require(len(profiles) == 11 and all(
            p["status"] == "reviewed_source_only" and p["provider_source_lock_id"] == LOCK_ID
            and p["evidence"] for p in profiles.values()), "profile lock")
        groups = packet["device_classes"]
        _require(set(groups) == set(BATCHES), "device class set")
        for batch, group in groups.items():
            devid, revisions, _, flash_reg = DEVICES[batch]
            data = profiles[group["programming_profile_path"]]["data"]
            _require(group["device_id"] == devid and group["reviewed_rev_ids"] == list(revisions)
                     and data["expected_device_id"] == devid
                     and data["reviewed_rev_ids"] == list(revisions)
                     and data["flash_size_register"] == flash_reg
                     and data["flash_size_read_fail_closed"] is True
                     and data["user_flash_size_override_as_authority"] is False
                     and data["required_protection"] == {
                         "rdp_level": 0, "wrp_unprotected": True, "pcrop_disabled": True,
                         "nwrp_all_12_bits_unprotected": True}
                     and data["work_area"] == {"start": "0x20000000", "size_bytes": 65536,
                                                "exclusive_dtcm": True, "config_override": "WORKAREASIZE=0x10000"}
                     and data["electrical"]["vdd_programming_v"] == {"min": 2.7, "max": 3.6}
                     and data["electrical"]["psize_program"] == "x16"
                     and data["electrical"]["psize_erase"] == "x8"
                     and data["program_granularity_bytes"] == 2, "programming class " + batch)
        self._entries = {}
        for entry in records:
            icpn, batch = entry["icpn"], entry["batch"]
            row, source = catalog.resolve(VENDOR, icpn), inventory[icpn]
            group, pin = groups[batch], pins[entry["pin_source"]]
            size, geom = entry["flash_size_bytes"], profiles[entry["geometry_path"]]
            pattern = re.sub(r"\(([A-Z0-9])-([A-Z0-9])\)", r"[\1-\2]",
                             Path(entry["pin_source"]).stem)
            pattern = re.sub(r"x$", "[0-9]", pattern)
            _require(row is not None and row.production_admitted
                     and row.identity_state == "IDENTIFIED" and row.mapping_status == "mapped"
                     and row.target_config == source["openocd_target_config"] == entry["target_config"] == CFG
                     and row.subfamily == source["series"] == entry["series"]
                     and row.base_device == source["base_device"] == entry["base_device"]
                     and row.package == source["package"] == entry["package"]
                     and int(row.pin_count or 0) == int(source["pin_count"]) == entry["pin_count"]
                     and row.flash_size == source["flash_size"] == f"{size // 1024} KiB"
                     and (row.option_suffix or "") == source["option_suffix"] == entry["option_suffix"]
                     and row.source_reference == source["source_reference"] == entry["source_reference"]
                     and entry["series"] in group["series"]
                     and entry["base_device"] in group["base_devices"]
                     and entry["base_device"] in group["errata_base_devices"]
                     and entry["device_id"] == group["device_id"] == "0x" + pin["die"]
                     and size in group["supported_flash_sizes_bytes"]
                     and size // 1024 in pin["flash_kib"] and pin["dtcm_kib"] >= 64
                     and pin["package"] == entry["package"] + str(entry["pin_count"])
                     and re.fullmatch(pattern + "(?:TR)?", icpn) is not None
                     and not entry["pin_source_issues"]
                     and pin["pins"]["PA13"] == {"position": entry["observed_swdio"], "signal": True}
                     and pin["pins"]["PA14"] == {"position": entry["observed_swclk"], "signal": True}
                     and entry["observed_swdio"] != entry["observed_swclk"]
                     and entry["official_document_ids"] == group["document_ids"]
                     and all(k in packet["official_documents"] for k in group["document_ids"])
                     and entry["programming_profile_id"] == group["programming_profile_id"]
                     and entry["geometry_path"] in group["geometry_paths"]
                     and geom["profile_id"] == entry["geometry_id"]
                     and geom["kind"] == "memory_geometry"
                     and geom["data"]["main_flash_size_bytes"] == size
                     and geom["data"]["variants"] == sector_variants(batch, size),
                     "exact identity/route/geometry/errata drift: " + icpn)
            self._entries[(VENDOR, icpn)] = entry
        self._profiles, self._groups, self._packet = profiles, groups, packet
        self._provider = {"provider_id": "plasma-openocd", "version": engine["version"],
                          "source_commit": SOURCE_COMMIT, "runtime_id": artifact["engine_id"],
                          "target_config": CFG, "flash_driver": "stm32f2x"}

    @property
    def reviewed_exact_keys(self) -> tuple[tuple[str, str], ...]:
        return tuple(self._entries)

    def lookup(self, manufacturer: str, exact_icpn: str) -> dict | None:
        return self.describe(manufacturer, exact_icpn) if (manufacturer, exact_icpn) in self._entries else None

    def describe(self, manufacturer: str, exact_icpn: str) -> dict:
        entry = self._entries.get((manufacturer, exact_icpn))
        if entry is None:
            return {"software_state": "UNKNOWN", "reviewed": False}
        batch, size = entry["batch"], entry["flash_size_bytes"]
        group = self._groups[batch]
        program = self._profiles[group["programming_profile_path"]]["data"]
        geometry = self._profiles[entry["geometry_path"]]["data"]
        limits = list(self._packet["runtime_limits"])
        if batch == "F7-B3":
            limits.append("Observe nDBANK before operation; never change it. " +
                          ("1 MiB: single bank nDBANK=1 only; dual mode not qualified."
                           if size == 1024 * 1024 else "2 MiB: single/dual with exact SNB and nWRP mapping."))
        return {"schema_version": "1.0.0", "registry_id": LOCK_ID,
                "software_state": "SUPPORTED", "reviewed": True, "provider": dict(self._provider),
                "operations": {op: {"state": "SUPPORTED", "scope": "host_only_source_review"}
                               for op in OPERATIONS},
                "programming": {"programming_profile_id": entry["programming_profile_id"],
                                "memory_geometry_profile_id": entry["geometry_id"], "debug_transport": ["SWD"],
                                "electrical": deepcopy(program["electrical"]),
                                "flash_geometry": {"main_flash_start": "0x08000000",
                                                   "main_flash_size_bytes": size,
                                                   "erase_unit": "sector", "program_unit": "halfword",
                                                   "program_unit_bytes": 2,
                                                   "variants": deepcopy(geometry["variants"])},
                                "blocked_operations": list(BLOCKED), "backend_constraints": limits},
                "installed_runtime_attested": False, "hardware_runtime_ready": False,
                "physical_programming_qualified": False}


@lru_cache(maxsize=1)
def get_default_stm32f7_qualification_provider() -> Stm32F7QualificationProvider | None:
    root = default_runtime_evidence_root()
    if not source_files_available(root, (PACKET, CATALOG, ENGINE, ARTIFACTS)):
        return None
    assert root is not None
    return Stm32F7QualificationProvider(get_default_device_catalog(), root)
