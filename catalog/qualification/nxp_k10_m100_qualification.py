"""Existing K10 M100 source-only applicability and its locked Exact cohort."""
from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path

from plasma_web.device_catalog import DeviceCatalog, DeviceCatalogIntegrityError
from plasma_web.runtime_evidence_root import source_files_available

_L4_ENGINE = "release/plasma-openocd-engine.json"
_L4_ARTIFACTS = "release/plasma-openocd-engine-artifacts.json"
_L4_SOURCE = "5088db4c9154ca833c6d558381074b33672e127a"


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise DeviceCatalogIntegrityError(reason)


_K10144_PACKET = "data/device-catalog/research/nxp-k10-m100-144pin-6-l2-source-only-v1.json"
_K10144_PACKET_BLOB = "b172a306febd057df30d516296ce3d086e2183f3"
_K10144_PRIOR = "data/device-catalog/research/nxp-k10-64-commercial-l1-v1.csv"
_K10144_LOCK = "plasma-openocd-nxp-k10-m100-144-5088-v1"
_K10100_PACKET = "data/device-catalog/research/nxp-k10-m100-100pin-1-l2-source-only-v1.json"
_K10100_PACKET_BLOB = "675ea924323c289d99f22151f4ea5d01c4862efe"
_K10100_LOCK = "plasma-openocd-nxp-k10-m100-100-5088-v1"
_K10100_EXACT = "MK10DN512VLL10"


def _source_inputs(root: Path, pin_count: int):
    _require(pin_count in (100, 144), "K10 M100 unreviewed pin count")
    if pin_count == 144:
        packet_path, packet_blob, registry_id, pin_id = _K10144_PACKET, _K10144_PACKET_BLOB, _K10144_LOCK, 10
        allowed_packages, exact_count = {"LQFP144", "LBGA144"}, 6
    else:
        packet_path, packet_blob, registry_id, pin_id = _K10100_PACKET, _K10100_PACKET_BLOB, _K10100_LOCK, 8
        allowed_packages, exact_count = {"LQFP100"}, 1
    def locked(path, expected):
        raw = (root / path).read_bytes()
        actual = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
        _require(actual == expected, f"K10 M100 {pin_count} source lock drift: " + path)
        return raw

    p = json.loads(locked(packet_path, packet_blob))
    locks = p["repo_locks"]
    prior = {r["icpn"]: r for r in csv.DictReader(locked(
        _K10144_PRIOR, locks[_K10144_PRIOR]).decode().splitlines())}
    engine = json.loads(locked(_L4_ENGINE, locks[_L4_ENGINE]))["upstream"]
    artifacts = json.loads(locked(_L4_ARTIFACTS, locks[_L4_ARTIFACTS]))["artifacts"]
    keys = {k for k, r in prior.items() if r["series"] == "Kinetis K10 100 MHz" and r["pin_count"] == str(pin_count)}
    if pin_count == 100:
        _require(keys == {_K10100_EXACT}, "K10 M100 100 exact scope drift")
    _require(len(prior) == 64 and len(keys) == len(p["rows"]) == len({e["material_12nc"] for e in p["rows"]}) == exact_count
             and {e["exact_icpn"] for e in p["rows"]} == keys, f"K10 M100 {pin_count} exact cohort drift")
    return p, prior, engine, artifacts, registry_id, pin_id, allowed_packages, keys


def qualification_sources(root: Path | None):
    """Registered Exact owners used by both full and selective publication."""
    for packet, pins in ((_K10144_PACKET, 144), (_K10100_PACKET, 100)):
        paths = (packet, _K10144_PRIOR, _L4_ENGINE, _L4_ARTIFACTS)
        if source_files_available(root, paths):
            yield paths, pins


def qualification_exact(root: Path, pins: int):
    return frozenset(("NXP", key) for key in _source_inputs(root, pins)[-1])


class _NxpK10M100SourceOnlyProvider:
    """P-Flash only; exact 5N22D M100 cohorts with independent package evidence."""

    def __init__(self, catalog: DeviceCatalog, root: Path, *, pin_count: int = 144):
        p, prior, engine, artifacts, registry_id, pin_id, allowed_packages, _ = _source_inputs(root, pin_count)
        _require(p["schema"] == f"plasma.nxp.kinetis-k10-m100-{pin_count}.source-only.v1"
                 and p["status"] == "REVIEWED_SOURCE_ONLY" and p["registry_id"] == registry_id
                 and p["source_commit"] == engine["commit"] == _L4_SOURCE
                 and (p["target_config"], p["flash_driver"], p["debug_transport"]) == ("tcl/target/kx.cfg", "kinetis", "SWD")
                 and p["revision_scope"] == {"physical_marking": "5N22D", "sim_sdid_revid": 13, "sdid_type": 256, "pin_id": pin_id}
                 and (p["physical_erase_unit"], p["physical_program_unit"], p["section_buffer_bytes"], p["ram_bytes"])
                     == (2048, 8, 2048, 4096)
                 and p["electrical"] == {"vdd": [3.0, 3.6], "t_ambient_c": [0, 85],
                     "flash_clock_nominal_hz": 25000000, "adapter_clock_max_hz": 1000000, "external_vpp": False}
                 and set(p["operations"]) == {"probe", "erase", "program", "read", "verify"}
                 and all(p["operations"].values()) and p["execution_authorized"] is p["installed_runtime_attested"]
                    is p["physical_programming_qualified"] is False, f"K10 M100 {pin_count} bounded source review")
        self._entries = {}
        self._data = p
        self._pin_count = pin_count
        self._provider = {"provider_id": "plasma-openocd", "version": engine["version"],
                          "source_commit": _L4_SOURCE, "runtime_id": artifacts["x86_64"]["engine_id"],
                          "target_config": p["target_config"], "flash_driver": "kinetis"}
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
                     and r.package == b["package"] == e["physical_package"] and r.package in allowed_packages
                     and int(r.pin_count or 0) == e["physical_pins"] == pin_count
                     and r.flash_size == b["flash_size"] == f"{kib} KiB"
                     and e["material_12nc"] in r.source_reference and e["material_12nc"] in b["source_reference"]
                     and e["identity_source"] == r.source_authority == b["source_authority"]
                     and (e["sdid_type"], e["pin_id"], e["revid"]) == (0x100, pin_id, 13)
                     and (e["bank_count"], e["fcfg2_pflsh"], e["ram_path"]) ==
                         ((2, 1, "dedicated_accel_ram") if dn else (1, 0, "already_ordinary_flexram"))
                     and e["fcfg1_pfsize"] == {128: 7, 256: 9, 512: 11}.get(kib)
                     and e["fcfg1_nvmsize"] == {128: 7, 256: 9, 512: 0}.get(kib)
                     and e["fcfg2_maxaddr0"] == e["fcfg2_maxaddr1"] == size // (16384 if dn else 8192)
                     and e["window"] == [2048, size]
                     and all(pins.get(x) for x in ("swdclk", "swdio", "reset_b", "vdd", "vss", "vdda", "vssa", "ezp_cs_b")),
                     f"K10 M100 {pin_count} exact source applicability drift: " + k)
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
        return {"schema_version": "1.0.0", "registry_id": self._data["registry_id"], "software_state": "SUPPORTED",
                "reviewed": True, "provider": dict(self._provider),
                "operations": {op: {"state": "SUPPORTED", "scope": "host_only_source_review"}
                               for op in self._data["operations"]},
                "programming": {"programming_profile_id": f"nxp-k10-m100-{self._pin_count}-ftfl-section-source-v1",
                    "memory_geometry_profile_id": f"nxp-k10-m100-{self._pin_count}-{end // 1024}kib-above-fcf-v1",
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
                        f"5N22D: SIM_SDID type 0x100, PINID {e['pin_id']}, REVID 0xD; RAM path {e['ram_path']}; "
                        f"FCFG1 PFSIZE {e['fcfg1_pfsize']}, NVMSIZE {e['fcfg1_nvmsize']}; PFLSH {e['fcfg2_pflsh']}."]},
                "installed_runtime_attested": False, "hardware_runtime_ready": False,
                "physical_programming_qualified": False}
