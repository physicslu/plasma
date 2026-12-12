"""Engineering-only data-driven source qualification.

Evidence formats have explicit validators. Neither these records nor the
manifest grants programming execution or changes the canonical identity store.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
from collections import Counter
from copy import deepcopy
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Any

from plasma_web.device_catalog import DeviceCatalog, DeviceCatalogIntegrityError, verify_family_catalog_source

DIRECTORY = Path("data/device-catalog/qualification")
MANIFEST = DIRECTORY / "manifest.json"
CATALOG_MANIFEST = "data/device-catalog/production/icpn-v1-manifest.json"
ENGINE = "release/plasma-openocd-engine.json"
ARTIFACTS = "release/plasma-openocd-engine-artifacts.json"
ENGINE_RECEIPT = "release/openocd-qualification/engine-evidence-v1.json"
OPERATIONS = ("probe", "erase", "program", "read", "verify")


def _require(ok, reason):
    if not ok:
        raise DeviceCatalogIntegrityError("Data qualification: " + reason)


def load_json(root, name):
    return json.loads((root / name).read_bytes())


def sha256_file(root, name):
    return hashlib.sha256((root / name).read_bytes()).hexdigest()


def git_blob(raw):
    return hashlib.sha1(f"blob {len(raw)}\0".encode() + raw, usedforsecurity=False).hexdigest()


def locked_bytes(root, name, expected):
    raw = (root / name).read_bytes()
    _require(git_blob(raw) == expected, "source lock drift: " + name)
    return raw


def locked_json(root, name, expected):
    return json.loads(locked_bytes(root, name, expected))


def exact_index(rows):
    result = {}
    for row in rows:
        key = row["icpn"]
        _require(isinstance(key, str) and key and key == key.strip()
                 and key.casefold() not in result, "invalid or duplicate exact row")
        result[key.casefold()] = row
    return {row["icpn"]: row for row in result.values()}


def locked_csv(root, name, blob):
    reader = csv.DictReader(io.StringIO(locked_bytes(root, name, blob).decode()), strict=True)
    _require(reader.fieldnames and len(set(reader.fieldnames)) == len(reader.fieldnames),
             "invalid evidence CSV header")
    rows = list(reader)
    _require(all(None not in row and None not in row.values() for row in rows),
             "invalid evidence CSV row")
    return exact_index(rows)


class GenericQualificationProvider:
    """Projects already-reviewed source applicability through the existing registry protocol."""

    def __init__(self, registry_id, binding, programming):
        self._registry_id = registry_id
        self._binding = binding
        self._programming = programming

    @property
    def reviewed_exact_keys(self):
        return tuple(self._programming)

    def lookup(self, manufacturer, exact_icpn):
        key = (manufacturer, exact_icpn)
        if key not in self._programming:
            return None
        return {"schema_version": "1.0.0", "registry_id": self._registry_id,
                "software_state": "SUPPORTED", "reviewed": True,
                "provider": dict(self._binding),
                "operations": {op: {"state": "SUPPORTED", "scope": "host_only_source_review"}
                               for op in OPERATIONS},
                "programming": deepcopy(self._programming[key]),
                "installed_runtime_attested": False, "hardware_runtime_ready": False,
                "physical_programming_qualified": False}

    def describe(self, manufacturer, exact_icpn):
        return self.lookup(manufacturer, exact_icpn) or {"software_state": "UNKNOWN", "reviewed": False}


def _single_bank_sectors(size_kib: int, sizes: list[int]) -> list[dict[str, Any]]:
    """Independent exact-capacity single-bank sector reference (PM0059 Table 2)."""
    _require(size_kib in sizes, "unsupported capacity")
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


def lpc_iap_programming(entry, data, profile_id, geometry_prefix, *, supplement=False,
                        start=0, sector=4096, transfer=256, geometry_suffix="v1"):
    size = entry["flash_kib"] * 1024
    _require(all(type(x) is int for x in (start, sector, transfer, size))
             and 0 <= start < size and 0 < transfer <= sector
             and sector % transfer == start % sector == size % sector == 0,
             "invalid exact IAP Flash window")
    sectors = [{"address": f"0x{offset:08X}", "size_bytes": sector,
                "bank": 1, "logical_index": offset // sector}
               for offset in range(start, size, sector)]
    constraints = list(data["constraints"])
    if supplement:
        constraints[0] = ("Official exact IAP CMD54 Part ID and auto-probed geometry agree; "
                          "a direct DEVICE_ID read is not used.")
        constraints[2] = ("Start with the 1 KiB work area unused: probe uses 260 B; program allocates 180+512 B "
                          "from SRAM base. Preserve top 32 B. No other working-area allocations or active app.")
    return {
        "programming_profile_id": profile_id,
        "memory_geometry_profile_id": f'{geometry_prefix}-{entry["flash_kib"]}kib-{geometry_suffix}',
        "debug_transport": ["SWD"], "electrical": deepcopy(data["electrical"]),
        "flash_geometry": {"main_flash_start": f"0x{start:08X}", "main_flash_size_bytes": size - start,
            "erase_unit": "sector", "erase_unit_bytes": sector, "program_unit": "iap_copy",
            "program_unit_bytes": transfer, "variants": [{"bank_mode": "single", "sectors": sectors}]},
        "blocked_operations": list(data["blocked_operations"]),
        "backend_constraints": [*constraints, "Reviewed Part ID: " + ", ".join(entry["part_ids"]),
                                "Revision marking: " + ", ".join(entry["revision_scope"])],
    }


def _rom_iap_noinit(catalog, root, vendor, family, rules):
    packet = locked_json(root, rules["packet"], rules["packet_blob"])
    original = locked_json(root, rules["ordering_review"], rules["ordering_review_blob"])
    inputs = packet["engine_input_locks"]
    engine = locked_json(root, ENGINE, inputs[ENGINE])["upstream"]
    artifacts = locked_json(root, ARTIFACTS, inputs[ARTIFACTS])["artifacts"]
    receipt = load_json(root, ENGINE_RECEIPT)["route_acceptance"]
    route = receipt["routes"][rules["receipt_route"]]
    proof = route["report"]
    run = receipt["sources"][route["source"]]
    data = packet["profile_candidate"]
    _require(packet["provider_source_lock_id"] == rules["source_lock_id"]
             and packet["source_commit"] == original["source_commit"] == engine["commit"] == rules["source_commit"]
             and original["target_cfg"] == rules["target_config"] and original["driver"] == f'src/flash/nor/{rules["flash_driver"]}.c'
             and route["inputs"][rules["ordering_review"]] == rules["ordering_review_blob"]
             and all(route["inputs"][k] == v for k, v in inputs.items())
             and proof["engine_id"] == artifacts["armv7l"]["engine_id"]
             and proof["result"] == "PASS" and proof["configured_work_area_bytes"] == 1024
             and proof["operations_executed"] == [] and proof["iap_operation_qualified"] is False
             and proof["physical_programming_qualified"] is False
             and run["run_id"] == packet["noinit_receipt"]["run"]
             and run["artifact_id"] == packet["noinit_receipt"]["artifact"]
             and packet["execution_authorized"] is False and packet["physical_programming_qualified"] is False
             and data["status"] == "REVIEWED_SOURCE_ONLY"
             and data["required_operations"] == list(OPERATIONS)
             and all(packet["operations"][op]["state"] == "SUPPORTED_SOURCE_ONLY"
                     for op in data["required_operations"])
             and data["work_area_bytes"] == 1024 and data["reserved_ram_top_bytes"] == 32
             and data["sector_bytes"] == 4096 and data["program_alignment"] == 256,
             "LPC111x source-only review boundary")
    source = {e["icpn"]: e for e in original["rows"]}
    rows = packet["rows"]
    non_xl = {key for key, e in source.items()
              if not any(i.startswith("0x000") for i in e["part_ids"])}
    _require(len(source) == len(original["rows"]) and len(rows) == len(non_xl)
             and len({e["icpn"] for e in rows}) == len(rows)
             and {e["icpn"] for e in rows} == non_xl
             and set(rules["exact_hold"]).issubset(non_xl)
             and packet["promoted"] == len(non_xl) - len(rules["exact_hold"])
             and packet["xl_excluded"] == len(source) - len(non_xl),
             "LPC111x exact cohort boundary")
    entries = {}
    for e in rows:
        key = e["icpn"]
        _require((vendor, key) not in entries, "duplicate LPC IAP claim")
        base = source[key]
        row = catalog.resolve(vendor, key)
        _require(row is not None and row.production_admitted and row.identity_state == "IDENTIFIED"
                 and row.family == family and row.mapping_status == "mapped" and row.target_config == rules["target_config"]
                 and row.base_device == base["base_device"] == e["base_device"]
                 and row.package == base["package"] and int(row.pin_count or 0) == base["pin_count"]
                 and row.flash_size == f'{e["flash_kib"]} KiB' and e["flash_kib"] == base["flash_kib"]
                 and e["nxp_12nc"] == base["nxp_12nc"] and e["part_ids"] == base["part_ids"]
                 and e["official_material_url"] == base["exact_material_url"]
                 and e["nxp_12nc"] in row.source_reference and e["official_material_url"] in row.source_reference,
                 "LPC111x exact identity drift: " + key)
        if key in rules["exact_hold"]:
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
        entries[(vendor, key)] = e
    _require(len(entries) == packet["promoted"]
             and list(entries) == [(vendor, k) for k in packet["reviewed_exact_keys"]],
             "LPC111x reviewed exact count drift")
    # Preserve the original #1705 qualification and NoInit inputs.
    supplement_keys = set()
    if "supplement" in rules:
        delta = locked_json(root, rules["supplement"], rules["supplement_blob"])
        _require(delta["schema"] == "plasma.nxp.lpc111x.l2-exact-supplement.v1"
                 and delta["status"] == data["status"]
                 and delta["prior_snapshot"] == rules["packet"]
                 and delta["source_commit"] == rules["source_commit"]
                 and delta["provider_source_lock_id"] == rules["source_lock_id"]
                 and delta["target_cfg"] == rules["target_config"] and delta["driver"] == "lpc2000"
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
            exact = catalog.resolve(vendor, key)
            parent = source[key]
            sram = e["working_sram"]
            small = e["base_device"] == "LPC1110FD20"
            capacity = 1024 if small else 2048
            pin = packet["pin_profiles"][e["pin_profile"]]
            _require(key in set(rules["exact_hold"]) and key not in supplement_keys
                     and exact is not None and exact.production_admitted and exact.identity_state == "IDENTIFIED"
                     and exact.family == family and exact.target_config == rules["target_config"]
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
            entries[(vendor, key)] = e
            supplement_keys.add(key)
        _require(supplement_keys == set(rules["exact_hold"]), "LPC111x supplemental exact set")
    provider = {"provider_id": "plasma-openocd", "version": engine["version"],
                      "source_commit": rules["source_commit"], "runtime_id": artifacts["x86_64"]["engine_id"],
                      "target_config": rules["target_config"], "flash_driver": rules["flash_driver"]}
    programming = {key: lpc_iap_programming(entry, data, rules["programming_profile_id"],
                                               rules["geometry_prefix"], supplement=key[1] in supplement_keys)
                   for key, entry in entries.items()}
    return rules["source_lock_id"], provider, programming


def _locked_single_bank_profile(catalog, root, vendor, family, rules):
    packet_path, lock_path, catalog_path = (rules[key] for key in ("packet", "lock", "catalog"))
    pin_common = {route: tuple(pins) for route, pins in rules["pin_common"].items()}
    sizes = rules["sizes"]
    packet, lock = load_json(root, packet_path), load_json(root, lock_path)
    provider = packet["provider"]
    engine = load_json(root, ENGINE)["upstream"]
    artifact = load_json(root, ARTIFACTS)["artifacts"]["x86_64"]
    _require(lock["source_lock_id"] == packet["provider_source_lock_id"]
             == rules["lock_id"], "source lock ID")
    _require(provider == lock["provider"] and provider["provider_id"] == "plasma-openocd"
             and provider["version"] == engine["version"] == "0.12.0+dev"
             and provider["source_commit"] == engine["commit"]
             == rules["source_commit"]
             and provider["engine_id_x86_64"] == artifact["engine_id"]
             and provider["artifact_sha256_x86_64"] == artifact["artifact_sha256"]
             and provider["target_config"] == rules["cfg"] and provider["flash_driver"] == rules["driver"],
             "Unified Engine identity drift")
    _require(lock["qualification_packet"] == {"path": packet_path, "sha256": sha256_file(root, packet_path)},
             "qualification packet hash")
    verify_family_catalog_source(root, CATALOG_MANIFEST, catalog_path, vendor, family,
                                 packet["canonical_catalog_sha256"])
    _require(packet["canonical_catalog_sha256"] == sha256_file(root, catalog_path),
             "canonical inventory hash")
    _require(packet["status"] == "reviewed_source_only"
             and packet["reviewed_operation_scope"] == list(OPERATIONS)
             and packet["non_claims"] == {"physical_programming_qualified": False,
                                          "installed_runtime_attested": False,
                                          "hardware_runtime_ready": False,
                                          "l3_promoted": False}
             and not packet["blocked_candidates"], "source-only boundary")
    _require(set(lock["files"]) == set(rules["source_sha256"]), "Provider file set")
    for name, expected in rules["source_sha256"].items():
        item = lock["files"][name]
        _require(item["sha256"] == expected and len(item["git_blob_sha1"]) == 40,
                 "reviewed Provider source drift: " + name)
    docs = packet["official_documents"]
    _require({key: value["pdf_sha256"] for key, value in docs.items()}
             == lock["official_document_sha256"] == rules["official_docs"], "official document hash lock")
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
        _require(sha256_file(root, path) == lock["profiles"][path], "profile hash: " + path)
        value = load_json(root, path)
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
        _require(name in rules["ids"] and group["device_id"] == rules["ids"][name]
                 and group["reviewed_rev_ids"] == rules["rev_ids"]
                 and group["supported_flash_sizes_bytes"] == [k * 1024 for k in sizes]
                 and p["kind"] == "programming"
                 and p["scope"]["exact_device_id"] == rules["ids"][name]
                 and p["scope"]["series"] == group["series"]
                 and p["scope"]["base_devices"] == group["base_devices"]
                 and data["expected_device_id"] == rules["ids"][name]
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
    with (root / catalog_path).open(newline="", encoding="utf-8") as fh:
        inventory = {r["icpn"]: r for r in csv.DictReader(fh)}
    _require(len(inventory) == len(packet["records"]) == sum(rules["batch_sizes"].values())
             and len({r["icpn"] for r in packet["records"]}) == len(inventory)
             and {r["icpn"] for r in packet["records"]} == set(inventory)
             and Counter(r["batch"] for r in packet["records"]) ==
             rules["batch_sizes"],
             "exact inventory reconciliation")
    records = {}
    for entry in packet["records"]:
        icpn = entry["icpn"]
        row = catalog.resolve(vendor, icpn)
        source = inventory[icpn]
        group = packet["device_classes"][entry["device_class"]]
        size = entry["flash_size_bytes"]
        route = f"{entry['package']}/{entry['pin_count']}"
        pinmap = pin_common.get(route)
        geom = profiles[entry["geometry_id"]]
        profile = profiles[entry["profile_id"]]
        doc_ids = entry["official_document_ids"]
        _require(row is not None and row.production_admitted and row.family == family
                 and row.identity_state == "IDENTIFIED" and row.mapping_status == "mapped"
                 and row.target_config == rules["cfg"] and row.subfamily == source["series"] == entry["series"]
                 and row.base_device == source["base_device"] == entry["base_device"]
                 and row.package == source["package"] == entry["package"]
                 and int(row.pin_count or 0) == int(source["pin_count"]) == entry["pin_count"]
                 and row.flash_size == source["flash_size"] == f"{size // 1024} KiB"
                 and (row.option_suffix or "") == source["option_suffix"] == entry["option_suffix"]
                 and row.source_reference == source["source_reference"] == entry["source_reference"]
                 and entry["series"] == entry["batch"]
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
                 and geom["data"]["variants"] == _single_bank_sectors(size // 1024, sizes)
                 and doc_ids == [rules["manual_id"], rules["device_document_by_series"][entry["series"]], rules["errata_id"]]
                 and all(x in docs for x in doc_ids)
                 and entry["series"] in docs[doc_ids[0]]["applicability"]
                 and entry["base_device"] in docs[doc_ids[1]]["applicability"]
                 and entry["base_device"] in docs[doc_ids[2]]["applicability"],
                 "exact identity/route/geometry/doc drift: " + icpn)
        records[(vendor, icpn)] = entry
    binding = {"provider_id": "plasma-openocd", "version": provider["version"],
                      "source_commit": provider["source_commit"],
                      "runtime_id": provider["engine_id_x86_64"],
                      "target_config": rules["cfg"], "flash_driver": Path(rules["driver"]).stem}
    programming = {}
    for key, entry in records.items():
        profile = profiles[entry["profile_id"]]["data"]
        geometry = profiles[entry["geometry_id"]]["data"]
        programming[key] = {
            "programming_profile_id": entry["profile_id"],
            "memory_geometry_profile_id": entry["geometry_id"],
            "debug_transport": ["SWD"], "electrical": profile["electrical"],
            "flash_geometry": {"main_flash_start": "0x08000000",
                "main_flash_size_bytes": geometry["main_flash_size_bytes"],
                "erase_unit": "sector", "program_unit": "halfword", "program_unit_bytes": 2,
                "variants": geometry["variants"]},
            "blocked_operations": packet["blocked_operations"],
            "backend_constraints": packet["runtime_limits"],
        }
    return packet["qualification_id"], binding, programming


def _exact_iap_part(catalog, vendor, families, config, row, prior):
    exact = row["icpn"]
    part = catalog.resolve(vendor, exact)
    _require(part is not None and part.production_admitted and part.identity_state == "IDENTIFIED"
             and part.identifier == prior["icpn"] == exact
             and part.family == prior["family"] and part.family in families
             and part.target_config == config
             and part.base_device == prior["base_device"] == row["base_device"]
             and part.package == prior["package"] == row["package"]
             and int(part.pin_count or 0) == int(prior["pin_count"]) == row["pin_count"]
             and part.flash_size == f'{row["flash_kib"]} KiB'
             and row["nxp_12nc"] in part.source_reference,
             "exact IAP Catalog/ordering applicability: " + exact)
    return part


def _iap_binding(engine, artifact, rules):
    return {"provider_id": "plasma-openocd", "version": engine["version"],
            "source_commit": rules["source_commit"], "runtime_id": artifact["x86_64"]["engine_id"],
            "target_config": rules["target_config"], "flash_driver": "lpc2000"}


def _rom_iap_table(catalog, root, vendor, families, rules, packet):
    """Existing locked-table evidence, projected with the same exact IAP contract."""
    locks = packet["repo_locks"]
    ordering, manufacturer = rules["ordering_review"], rules["manufacturer_review"]
    prior = locked_csv(root, ordering, locks[ordering])
    origin = locked_csv(root, manufacturer, locks[manufacturer])
    engine = locked_json(root, ENGINE, locks[ENGINE])["upstream"]
    artifact = locked_json(root, ARTIFACTS, locks[ARTIFACTS])["artifacts"]
    scope, operations = packet["scope"], packet["operations"]
    rows, held = exact_index(packet["rows"]), rules["held"]
    _require(packet["schema_version"] == rules["packet_schema"]
             and packet["status"] == "REVIEWED_SOURCE_ONLY"
             and packet["registry_id"] == rules["source_lock_id"]
             and packet["source_commit"] == engine["commit"] == rules["source_commit"]
             and packet["target_config"] == rules["target_config"]
             and (packet["helper"], packet["driver"], packet["transport"])
                 == ("tcl/target/lpc1xxx.cfg", "src/flash/nor/lpc2000.c", "SWD")
             and packet["execution_authorized"] is packet["installed_runtime_attested"]
                 is packet["physical_programming_qualified"] is False
             and tuple(operations) == OPERATIONS and all(operations.values())
             and scope == rules["reviewed_scope"]
             and 0 < scope["peak_ram_bytes"] <= scope["work_area_bytes"]
             and 0 < scope["device_min_write_alignment"] <= scope["program_transfer_bytes"]
             and scope["program_transfer_bytes"] % scope["device_min_write_alignment"] == 0,
             "exact IAP table source-only boundary")
    _require(set(rows) == set(prior) == set(origin) and len(rows) == rules["cohort_size"]
             and len({row["nxp_12nc"] for row in rows.values()}) == len(rows)
             and set(held) <= rows.keys() and {row["family"] for row in prior.values()} == set(families),
             "exact IAP table cohort boundary")
    data = {"electrical": {"vdd_programming_v": dict(zip(("min", "max"), scope["vdd_v"], strict=True)),
                          "external_vpp_required": False, "swd_io_supply": "VDD",
                          "swd_probe_level_must_match_supply": True},
            "blocked_operations": packet["excluded"], "constraints": packet["constraints"]}
    programming = {}
    for key, row in rows.items():
        base, original = prior[key], origin[key]
        part = _exact_iap_part(catalog, vendor, families, rules["target_config"], row, base)
        _require(part.base_device == original["manufacturer_base"] and part.package == original["package"]
                 and part.flash_size == base["flash_size"] and part.source_authority == row["manufacturer_url"]
                 and original["manufacturer_status"] == "Active"
                 and row["nxp_12nc"] == original["manufacturer_12nc"]
                 and row["rom_revisions"] == rules["revision_scope"]
                 and row["sram_kib"] >= rules["minimum_sram_kib"]
                 and scope["work_area_bytes"] + scope["reserved_ram_tail_bytes"] <= row["sram_kib"] * 1024
                 and all(row["pinout"].get(pin) for pin in ("reset", "swdio", "swclk", "vdd", "vss")),
                 "exact IAP table source applicability: " + key)
        if key in held:
            _require(row["disposition"] == held[key] and bool(packet["hold_reason"]),
                     "exact IAP held disposition: " + key)
            continue
        _require(row["disposition"] == "SUPPORTED_SOURCE_ONLY"
                 and row["target_id"] == rules["part_ids"].get(row["base_device"]),
                 "exact IAP table Part ID: " + key)
        programming[vendor, key] = lpc_iap_programming(
            {**row, "part_ids": [row["target_id"]], "revision_scope": row["rom_revisions"]},
            data, rules["programming_profile_id"], rules["geometry_prefix"],
            start=scope["start"], sector=scope["erase_unit_bytes"], transfer=scope["program_transfer_bytes"],
            geometry_suffix=rules["geometry_suffix"])
    _require(len(programming) == rules["reviewed_count"], "exact IAP table reviewed count")
    return rules["source_lock_id"], _iap_binding(engine, artifact, rules), programming


def _rom_iap_exact(catalog, root, vendor, families, rules):
    """Project either explicitly recognized locked exact IAP evidence encoding."""
    packet = locked_json(root, rules["packet"], rules["packet_blob"])
    if _exact_encoding(rules) == "repo_locked_tables":
        return _rom_iap_table(catalog, root, vendor, families, rules, packet)
    prior = locked_json(root, rules["ordering_review"], rules["ordering_review_blob"])
    engine = load_json(root, ENGINE)["upstream"]
    artifact = load_json(root, ARTIFACTS)["artifacts"]
    cfg = packet["scope"]
    _require(packet["schema"] == rules["packet_schema"]
             and packet["status"] == "REVIEWED_SOURCE_ONLY"
             and packet["provider_source_lock_id"] == rules["source_lock_id"]
             and packet["source_l1"] == rules["ordering_review"]
             and packet["source_commit"] == prior["source_commit"] == engine["commit"] == rules["source_commit"]
             and packet["target_cfg"] == prior["target_cfg"] == rules["target_config"]
             and packet["helper"] == prior["helper"] == "tcl/target/lpc1xxx.cfg"
             and packet["transport"] == "SWD" and packet["flash_driver"] == "lpc2000"
             and packet["execution_authorized"] is packet["hardware_programming_qualified"] is False
             and (cfg["erase_bytes"], cfg["program_bytes"], cfg["work_area_bytes"], cfg["program_peak_bytes"],
                  cfg["probe_bytes"], cfg["rom_reserved_tail_bytes"], cfg["clock_khz"]) == (4096, 256, 1024, 692, 260, 32, 12000)
             and tuple(packet["source_operations"]) == OPERATIONS
             and all(packet["source_operations"].values()),
             "LPC11Ux exact source-only boundary")
    source = exact_index(prior["rows"])
    rows = packet["rows"]
    _require(len(source) == len(exact_index(rows)) == rules["cohort_size"]
             and set(source) == {i["icpn"] for i in rows} and not set(rules["excluded_exact"]) & source.keys(),
             "LPC11Ux exact cohort boundary")
    programming = {}
    allowed = set(families)
    _require({e["family"] for e in rows} == allowed, "LPC IAP exact family ownership")
    data = {"electrical": packet["electrical"], "blocked_operations": packet["excluded"],
            "constraints": packet["constraints"]}
    for e in rows:
        key = e["icpn"]
        parent = source[key]
        part = _exact_iap_part(catalog, vendor, allowed, rules["target_config"], e, parent)
        rev, excluded, ram = rules["subfamilies"][e["subfamily"]]
        _require(part.family == e["family"] and e["flash_kib"] == parent["flash_kib"]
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
        program = lpc_iap_programming(e, data, rules["programming_profile_id"], rules["geometry_prefix"])
        program["backend_constraints"].append(e["revision_limit"])
        programming[(vendor, key)] = program
    return rules["source_lock_id"], _iap_binding(engine, artifact, rules), programming


def _strict_json(raw):
    def pairs(items):
        obj = dict(items)
        if len(obj) != len(items):
            raise ValueError("duplicate qualification JSON field")
        return obj

    return json.loads(raw, object_pairs_hook=pairs)


def _safe_path(path, suffixes):
    value = PurePosixPath(path)
    return (not value.is_absolute() and ".." not in value.parts
            and value.as_posix() == path and value.suffix in suffixes and "\\" not in path)


def _exact_encoding(rules):
    encoding = rules.get("evidence_encoding", "exact_json")
    if encoding not in ("exact_json", "repo_locked_tables"):
        raise ValueError("unknown exact IAP evidence encoding")
    return encoding


def _method_inputs(rules):
    name = rules["method"]
    if name == "rom_iap_noinit":
        method = _rom_iap_noinit
        inputs = ("packet", "ordering_review", *(("supplement",) if "supplement" in rules else ()))
    elif name == "rom_iap_exact":
        method = _rom_iap_exact
        inputs = ("packet", "ordering_review")
        if _exact_encoding(rules) == "repo_locked_tables":
            inputs += ("manufacturer_review",)
    elif name == "locked_single_bank_profile":
        method = _locked_single_bank_profile
        inputs = ("packet", "lock", "catalog")
    else:
        raise ValueError("unknown qualification method")
    paths = {role: rules[role] for role in inputs}
    if len(set(paths.values())) != len(paths):
        raise ValueError("ambiguous qualification evidence role")
    for role, path in paths.items():
        allowed = (".json",) if role in ("packet", "lock", "supplement") else (".json", ".csv")
        if not (_safe_path(path, allowed)
                and path.startswith(("data/device-catalog/research/", "release/openocd-qualification/"))
                and path != ENGINE_RECEIPT):
            raise ValueError("invalid evidence path")
    return method, paths


def qualification_entries(read, canonical):
    """The same checked manifest/descriptor ownership for the Registry and CTD."""
    index = _strict_json(read(MANIFEST.as_posix()))
    if type(index["schema_version"]) is not int or index["schema_version"] != 1 or not isinstance(index["families"], list):
        raise ValueError("unsupported qualification manifest")
    normalized, paths = set(), set()
    for row in index["families"]:
        vendor, family, path = row["manufacturer"], row["family"], row["descriptor"]
        extra = row.get("additional_families", [])
        if not isinstance(extra, list) or not _safe_path(path, (".json",)) or path == "manifest.json":
            raise ValueError("invalid qualification descriptor path or additional families")
        owners = tuple((vendor, item) for item in (family, *extra))
        identity = {(v.casefold(), f.casefold()) for v, f in owners}
        if (len(identity) != len(owners) or not set(owners) <= canonical
                or normalized & identity or path in paths):
            raise ValueError("unknown or duplicate qualification family/descriptor")
        normalized.update(identity)
        paths.add(path)
        descriptor = (DIRECTORY / path).as_posix()
        rules = _strict_json(read(descriptor))
        method, evidence = _method_inputs(rules)
        if extra and method is not _rom_iap_exact:
            raise ValueError("additional families require an exact cohort method")
        yield owners, descriptor, rules, method, evidence


def qualification_dependency_owners(read, canonical):
    """Return checked family-local edges; shared Engine/profile paths stay full."""
    # The registry factory is also a dependency of checked standalone bindings;
    # those declarations cannot claim its changes for just their own members.
    claims, shared = {}, {ENGINE, ARTIFACTS, ENGINE_RECEIPT,
                         "catalog/qualification/programming_qualification.py"}
    for owners, descriptor, rules, method, paths in qualification_entries(read, canonical):
        packet_raw = read(paths["packet"])
        packet = _strict_json(packet_raw)
        if method is _locked_single_bank_profile:
            lock = _strict_json(read(paths["lock"]))
            if lock["qualification_packet"] != {
                "path": paths["packet"], "sha256": hashlib.sha256(packet_raw).hexdigest()
            } or lock["source_lock_id"] != packet["provider_source_lock_id"] or lock["source_lock_id"] != rules["lock_id"]:
                raise ValueError("unverified qualification packet lock")
            shared.update(lock["profiles"])
            if hashlib.sha256(read(paths["catalog"])).hexdigest() != packet["canonical_catalog_sha256"]:
                raise ValueError("unverified qualification catalog bytes")
        else:
            if git_blob(packet_raw) != rules["packet_blob"]:
                raise ValueError("unverified qualification packet blob")
            if method is _rom_iap_exact and _exact_encoding(rules) == "repo_locked_tables":
                lock = packet["repo_locks"]
                pinned = {role: lock[paths[role]] for role in ("ordering_review", "manufacturer_review")}
                shared.update(set(lock) - {paths[role] for role in pinned})
            else:
                pinned = {role: rules[role + "_blob"] for role in paths if role != "packet"}
                shared.update(packet.get("engine_input_locks") or ())
            if any(git_blob(read(paths[role])) != blob for role, blob in pinned.items()):
                raise ValueError("unverified qualification input blob")
        for role, path in (*paths.items(), ("descriptor", descriptor)):
            previous_role, previous_owners = claims.get(path, (role, set()))
            if previous_role != role:
                raise ValueError("conflicting qualification dependency role")
            claims[path] = (role, previous_owners | set(owners))
    edges = {path: (role, tuple(sorted(owners))) for path, (role, owners) in claims.items()}
    return edges | {path: ("shared", ()) for path in shared}



def affected_source_qualification(before, after, previous, catalog, changed_paths, prior_standalone):
    """Resolve changed declared evidence and its Exact cohort before any Provider."""
    selection = []
    changed_paths = set(changed_paths)
    from catalog.qualification.programming_qualification import qualification_source_bindings
    standalone = tuple(qualification_source_bindings(catalog, after))

    def read_at(root, path):
        return (root / path).read_bytes()

    def snapshot(root, identity):
        read = lambda path: read_at(root, path)
        canonical = {(p.vendor, p.family) for p in identity.records
                     if p.production_admitted and p.identity_state == "IDENTIFIED"}
        edges = qualification_dependency_owners(read, canonical)
        entries = {entry[1]: entry for entry in qualification_entries(read, canonical)}
        return edges, entries

    old_edges, prior = snapshot(before, previous)
    new_edges, current = snapshot(after, catalog)
    _require(old_edges == new_edges and prior.keys() == current.keys(),
             "unproved changed dependency ownership")
    known = {path for path, (role, _) in new_edges.items() if role != "shared"}
    for paths, *_ in standalone:
        known.update(path for path in paths if path not in new_edges or new_edges[path][0] != "shared")
    _require(changed_paths <= known, "unproved Exact ownership for a changed qualification input")

    def cohort(root, identity, owners, rules, method, paths):
        packet = _strict_json(read_at(root, paths["packet"]))
        rows = packet["records"] if method is _locked_single_bank_profile else packet["rows"]
        rows = list(rows)
        if "supplement" in paths:
            rows.extend(_strict_json(read_at(root, paths["supplement"]))["rows"])
        claimed = set()
        for row in rows:
            exact = identity.resolve(owners[0][0], row["icpn"])
            _require(exact is not None and (exact.vendor, exact.family) in owners
                     and exact.identity_state == "IDENTIFIED" and exact.production_admitted,
                     "qualification dependency lacks canonical exact identity")
            claimed.add((exact.vendor, exact.identifier))
        _require(bool(claimed), "qualification dependency has no provable Exact cohort")
        return claimed

    for owner, descriptor, rules, method, inputs in current.values():
        if not changed_paths.intersection({descriptor, *inputs.values()}):
            continue
        old_owner, _, old_rules, old_method, old_inputs = prior[descriptor]
        _require((old_owner, old_method, old_inputs) == (owner, method, inputs),
                 "unproved qualification method/ownership transition")
        old_exact = cohort(before, previous, old_owner, old_rules, old_method, old_inputs)
        new_exact = cohort(after, catalog, owner, rules, method, inputs)
        _require(old_exact == new_exact, "unproved Exact cohort transition")
        selection.append((old_exact, partial(_provider, catalog, after, owner, rules, method), False,
                          (inputs["packet"], ENGINE, ARTIFACTS)))
    previous_members = {tuple(paths): {tuple(exact) for exact in keys} for paths, keys in prior_standalone}
    for paths, members, load, candidate in standalone:
        if changed_paths.intersection(paths):
            exact = members()
            prior_exact = previous_members.pop(tuple(sorted(paths)), None)
            # An explicitly added source can qualify an existing canonical
            # order whose old accepted result had no claim on this source.
            new_source = paths[0] in changed_paths and not (before / paths[0]).is_file()
            _require(prior_exact == exact or (prior_exact is None and new_source),
                     "previous and current Provider Exact ownership do not match")
            selection.append((exact, load, candidate, tuple(paths)))
    _require(not previous_members, "missing previous Provider Exact ownership")
    _require(bool(selection) and all(exact for exact, _, _, _ in selection),
             "no Exact cohort for changed qualification input")
    return tuple(selection)


def _provider(catalog, root, owners, rules, method):
    vendor, family = owners[0]
    target = tuple(f for _, f in owners) if method is _rom_iap_exact else family
    return GenericQualificationProvider(*method(catalog, root, vendor, target, rules))


def load_qualification_family(catalog: DeviceCatalog, root: Path, vendor, family, descriptor, *, additional=()):
    try:
        _require(_safe_path(descriptor, (".json",)), "invalid qualification descriptor path")
        rules = _strict_json((root / DIRECTORY / descriptor).read_bytes())
        method, _ = _method_inputs(rules)
        _require(not additional or method is _rom_iap_exact, "additional families require an exact cohort method")
        return _provider(catalog, root, tuple((vendor, item) for item in (family, *additional)), rules, method)
    except (OSError, KeyError, TypeError, ValueError, AttributeError, csv.Error) as exc:
        raise DeviceCatalogIntegrityError(f"Data qualification {vendor}/{family}: {exc}") from exc


def load_qualification_providers(catalog: DeviceCatalog, root: Path):
    try:
        canonical = {(row.vendor, row.family) for row in catalog.records
                     if row.production_admitted and row.identity_state == "IDENTIFIED"}
        return tuple(_provider(catalog, root, owners, rules, method)
                     for owners, _, rules, method, _ in qualification_entries(
                         lambda path: (root / path).read_bytes(), canonical))
    except (OSError, KeyError, TypeError, ValueError, AttributeError, csv.Error) as exc:
        raise DeviceCatalogIntegrityError(f"Qualification manifest: {exc}") from exc
