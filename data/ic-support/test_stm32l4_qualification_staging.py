#!/usr/bin/env python3
"""STM32L4 exact candidate inventory and pinned manufacturer pin evidence.

The optional source checkout is data only; filename or pin matches never
confer L2 qualification. Permanent inventory checks run offline.
"""
import argparse
import csv
import hashlib
import json
import re
import subprocess
from pathlib import Path
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[2]
PACKET = ROOT / "data/ic-support/research/stm32l4-qualification-candidates-v1.json"
MANIFEST = ROOT / "data/device-catalog/production/icpn-v1-manifest.json"
COUNTS = (43, 101, 61, 94, 52, 46, 52)


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def blob(raw):
    return hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\x00" + raw).hexdigest()


def filename_pattern(path):
    stem = Path(path).stem
    require(re.fullmatch(r"[A-Za-z0-9()\-]+", stem), "invalid XML filename grammar")
    stem = re.sub(r"\(([A-Z0-9-]+)\)", lambda m: "[" + m[1].replace("-", "") + "]", stem)
    return re.compile(stem.replace("x", "[0-9]") + r"(?:TR)?")


def size_kib(value):
    amount, unit = value.split()
    require(unit in ("KiB", "MiB"), "invalid capacity unit")
    return int(amount) * (1024 if unit == "MiB" else 1)


def exact_package_match(row, observed_package):
    return (observed_package == row["package"] + str(row["pin_count"])
            or (row["icpn"] == "STM32L443CCF6TR" and row["package"] == "Thin WLCSP"
                and str(row["pin_count"]) == "49" and observed_package == "WLCSP49"))


def validate_inventory(packet):
    catalog = packet["catalog"]
    source = ROOT / catalog["path"]
    raw = source.read_bytes()
    require(blob(raw) == catalog["manifest_git_blob_sha1"]
            and hashlib.sha256(raw).hexdigest() == catalog["manifest_sha256"],
            "Production CSV digest mismatch")
    manifest = json.loads(MANIFEST.read_text())
    family = [s for s in manifest["sources"] if s["manufacturer"] == "STMicroelectronics"
              and s["family"] == "STM32L4"]
    require(len(family) == 1 and family[0]["row_count"] == 449
            and family[0]["git_blob_sha"] == blob(raw)
            and family[0]["sha256"] == catalog["manifest_sha256"], "manifest reconciliation")
    with source.open(newline="") as f:
        rows = list(csv.DictReader(f))
    records = packet["records"]
    require(len(records) == len(rows) == catalog["row_count"] == 449
            and len({r["icpn"] for r in records}) == 449
            and [r["icpn"] for r in records] == [r["icpn"] for r in rows],
            "exact inventory reconciliation")
    require(tuple(sum(r["batch"] == f"L4-B{i}" for r in records)
                  for i in range(1, 8)) == COUNTS, "batch reconciliation")
    require(packet["status"] == "reviewed_source_only_partial"
            and len(packet["reviewed_exact_keys"]) == 196, "bounded exact admission")
    for r, row in zip(records, rows):
        for k in ("icpn", "series", "base_device", "package", "flash_size",
                  "temperature_grade", "option_suffix", "source_reference", "source_authority"):
            require(r[k] == row[k], f"{r['icpn']}: {k} drift")
        require(r["pin_count"] == int(row["pin_count"])
                and r["target_config"] == row["openocd_target_config"] == "tcl/target/stm32l4x.cfg"
                and r["qualification_state"] in ("SUPPORTED_SOURCE_ONLY", "RETAIN_L1"), "identity or promotion drift")
        require(r["catalog_promotion_authorized"] == (r["qualification_state"] == "SUPPORTED_SOURCE_ONLY")
                and bool(r["l2_review_reasons"]) != r["catalog_promotion_authorized"]
                and not r["physical_programming_qualified"] and not r["runtime_execution_authorized"],
                "L2 review or non-authority drift")
        for item in r["pin_xml_candidates"]:
            require(filename_pattern(item["path"]).fullmatch(r["icpn"]) is not None
                    and re.fullmatch(r"[0-9a-f]{40}", item["git_blob_sha1"]) is not None,
                    "pin-source binding drift")
    counts = [sum(len(r["pin_xml_candidates"]) == i for r in records) for i in (0, 1)]
    require(counts == [5, 444], "pin-source inventory count drift")
    pin_source = packet["manufacturer_pin_source"]
    observed = pin_source["observed_files"]
    require(len(observed) == pin_source["observed_file_count"] == 189, "observed blob count drift")
    used = set()
    review_counts = {}
    dies = ("DIE464", "DIE435", "DIE462", "DIE415", "DIE461", "DIE471", "DIE470")
    for r in records:
        candidates = r["pin_xml_candidates"]
        if not candidates:
            state, issues = "EXACT_FILENAME_NOT_FOUND", ["exact_filename_not_found"]
        else:
            b = candidates[0]
            path = b["path"]
            used.add(path)
            p = observed[path]
            require(p["git_blob_sha1"] == b["git_blob_sha1"]
                    and p["refname"] == Path(path).stem
                    and p["die"] == dies[int(r["batch"][-1]) - 1], "pin observation binding drift")
            require(size_kib(r["flash_size"]) in p["flash_kib"]
                    and p["PA13"]["debug_signal_observed"]
                    and p["PA14"]["debug_signal_observed"]
                    and p["PA13"]["position"] and p["PA14"]["position"]
                    and p["PA13"]["position"] != p["PA14"]["position"], "capacity/SWD observation drift")
            if exact_package_match(r, p["package"]):
                state, issues = "PIN_CONTENT_MATCHED", []
            else:
                state = ("PIN_PACKAGE_LABEL_REVIEW" if p["package"].endswith(str(r["pin_count"]))
                         else "PIN_COUNT_CONFLICT")
                issues = ["package_label_or_pin_count_diff"]
        require(r["pin_evidence_state"] == state and r["pin_content_issues"] == issues,
                f"{r['icpn']}: pin review classification drift")
        review_counts[state] = review_counts.get(state, 0) + 1
    require(used == set(observed), "orphan observation")
    require(review_counts == pin_source["review_counts"] == {
        "PIN_CONTENT_MATCHED": 401, "PIN_PACKAGE_LABEL_REVIEW": 43,
        "EXACT_FILENAME_NOT_FOUND": 5}, "review counts drift")
    applicability = packet["errata_applicability_review"]
    actual = {}
    unlisted = []
    for r in records:
        c = applicability["cohorts"][r["batch"]]
        listed = r["base_device"] in c["listed_base_devices"]
        revs = c["document_revision_scope_by_series"].get(
            r["series"], c["document_revision_scope_by_series"].get("*", [])) if listed else []
        require(r["errata_applicability"] == {
            "document": c["errata"]["document"], "revision": c["errata"]["revision"],
            "base_listed": listed, "document_rev_ids": revs, "device_id": c["device_id"],
            "status": "APPLICABILITY_REVIEWED_NOT_OPERATION_QUALIFIED" if listed else "BASE_NOT_LISTED"},
            "errata applicability drift")
        require(not listed or bool(revs), "missing documented revisions")
        k = actual.setdefault(r["batch"], {"listed": 0, "unlisted": 0})
        k["listed" if listed else "unlisted"] += 1
        if not listed:
            unlisted.append(r["icpn"])
    require(actual == applicability["counts"] and unlisted == applicability["unlisted_icpns"],
            "errata applicability reconciliation")
    geometries = packet["geometry_review"]["profiles"]
    classes = packet["geometry_review"]["classes"]
    expected_sizes = ((64, 128), (128, 256), (256, 512), (256, 512, 1024),
                      (512, 1024), (512, 1024), (1024, 2048))
    require(len(geometries) == 15, "geometry cohort count")
    used_geometries = {}
    for r in records:
        batch = r["batch"]
        kib = size_kib(r["flash_size"])
        i = int(batch[-1]) - 1
        require(kib in expected_sizes[i] and classes[batch]["sizes"] == list(expected_sizes[i]),
                "capacity class drift")
        key = f"{batch}-{kib}KiB"
        require(r["geometry_candidate_id"] == key, "geometry exact binding drift")
        g = geometries[key]
        used_geometries[key] = used_geometries.get(key, 0) + 1
        size = kib * 1024
        start = 0x08000000
        rm = ("RM0394" if i < 3 else "RM0351" if i < 5 else "RM0432")
        devid = ("0x464", "0x435", "0x462", "0x415", "0x461", "0x471", "0x470")[i]
        require(g["device_id"] == devid and g["reference_manual"] == rm
                and g["flash_size_bytes"] == size and g["program_unit_bytes"] == 8
                and int(g["main_flash_start"], 16) == start
                and int(g["main_flash_end"], 16) == start + size - 1
                and g["status"] == "GEOMETRY_SOURCE_RECONCILED_NOT_OPERATION_QUALIFIED",
                "geometry scope drift")
        modes = [1] if i < 3 else [2] if i < 5 and kib == 1024 else [1, 2]
        bit = None if i < 3 or i < 5 and kib == 1024 else (
            21 if i < 5 or kib != expected_sizes[i][-1] else 22)
        selector = None if bit is None else {
            "register": "FLASH_OPTR", "bit": bit, "mode0": "single", "mode1": "dual"}
        require(g["bank_mode_selector"] == selector and len(g["variants"]) == len(modes),
                "geometry mode selection drift")
        for n, variant in zip(modes, g["variants"]):
            page = 2048 if i < 5 else 8192 if n == 1 else 4096
            require(variant["bank_mode"] == ("single" if n == 1 else "dual")
                    and variant["selector_value"] == (None if bit is None else n - 1)
                    and variant["erase_unit_bytes"] == page
                    and variant["page_count"] == size // page
                    and len(variant["banks"]) == n, "geometry variant drift")
            span = size // n
            for b, bank in enumerate(variant["banks"]):
                pages = span // page
                require(bank["bank"] == b + 1 and int(bank["start"], 16) == start + b * span
                        and int(bank["end"], 16) == start + (b + 1) * span - 1
                        and bank["size_bytes"] == span and bank["page_count"] == pages
                        and bank["first_logical_sector_index"] == b * pages
                        and bank["first_rm_page_number"] == (256 if rm == "RM0351" and b else 0)
                        and bank["first_pnb_value"] == 0 and bank["last_pnb_value"] == pages - 1
                        and 1 <= pages <= 256 and bank["bker"] == b
                        and int(bank["first_flash_cr_page_select"], 16) == b << 11
                        and int(bank["last_flash_cr_page_select"], 16) == ((b << 11) | ((pages - 1) << 3)),
                        "bank extent or PNB/BKER drift")
    require(set(used_geometries) == set(geometries)
            and all(geometries[k]["exact_icpn_count"] == n for k, n in used_geometries.items()),
            "geometry coverage drift")
    proof = packet["source_review_discovery"]["no_sram_candidate"]["noinit_receipt"]["proof"]
    require(proof["result"] == proof["negative_dummy_transport"] == "PASS"
            and proof["configured_work_area_bytes"] == 0
            and proof["target_config_git_blob_sha1"] == "db31149b17dc9195f397dd4c34d4bfaa8f5f429c"
            and proof["operations_executed"] == [] and not proof["physical_programming_qualified"]
            and not proof["no_sram_operation_path_qualified"], "noinit scope drift")
    reviewed = [r for r in records if r["catalog_promotion_authorized"]]
    require(len(reviewed) == 196 and len(records) - len(reviewed) == 253
            and packet["reviewed_exact_keys"] == [["STMicroelectronics", r["icpn"]] for r in reviewed]
            and all(r["batch"] in ("L4-B1", "L4-B2", "L4-B3") and
                    r["pin_evidence_state"] == "PIN_CONTENT_MATCHED" and
                    r["option_suffix"] in ("", "TR") for r in reviewed), "source-only exact boundary")
    require(tuple(sum(r["batch"] == f"L4-B{i}" for r in reviewed) for i in range(1, 8))
            == (38, 99, 59, 0, 0, 0, 0), "supported exact cohort drift")
    for path, sha in packet["reviewed_profiles"].items():
        require(blob((ROOT / path).read_bytes()) == sha, "profile source lock drift")
    print("STM32L4_GEOMETRY_CANDIDATE_PASS: 15 capacity cohorts; 449 exact identities")
    delta = packet["delta_review_20261209"]
    corrected = {"STM32L431CBY6TR", "STM32L431CBY7TR", "STM32L431CCY3TR", "STM32L431CCY6TR",
                 "STM32L433CBY6TR", "STM32L433CCY3TR", "STM32L433CCY6TR", "STM32L443CCF6TR", "STM32L443CCY6TR"}
    held = {"STM32L412CBT6P", "STM32L412CBU6P", "STM32L412RBI6P", "STM32L412RBT6P",
            "STM32L412TBY6PTR", "STM32L433RCT6P", "STM32L433RCY6STR", "STM32L452RET6P", "STM32L452REY6PTR"}
    require(delta["scope_exact"] == 18 and len(delta["corrected_and_promoted"]) == len(delta["held"]) == 9
            and {e["icpn"] for e in delta["corrected_and_promoted"]} == corrected
            and {e["icpn"] for e in delta["held"]} == held, "delta exact scope")
    indexed = {e["icpn"]: e for e in records}
    for d in delta["corrected_and_promoted"]:
        e = indexed[d["icpn"]]
        require(d["old_pin_count"] == 48 and d["new_pin_count"] == e["pin_count"] == 49
                and d["pin_xml"] == e["pin_xml_candidates"][0]
                and d["swdio"] == "B2" and d["swclk"] == "A2" and d["nrst"] == "D5"
                and e["catalog_promotion_authorized"] and e["batch"] == "L4-B2", "corrected exact qualification")
    require(all(not indexed[k]["catalog_promotion_authorized"] for k in held), "held special variants")
    require(exact_package_match(indexed["STM32L443CCF6TR"], "WLCSP49")
            and not exact_package_match(dict(indexed["STM32L443CCF6TR"], icpn="UNREVIEWED"), "WLCSP49"),
            "thin package exact-only exception")
    print("STM32L4_DISPOSITION_PASS: 196 source-only L2 candidates; 253 retained L1")


def pin_observation(raw):
    root = ET.fromstring(raw)
    def tag(name):
        return root.findall("{*}" + name)
    def pin(name, signal):
        matches = [p for p in tag("Pin") if p.attrib["Name"].split()[0] == name]
        if len(matches) != 1:
            return {"position": None, "debug_signal_observed": False, "pin_count": len(matches)}
        p = matches[0]
        return {"position": p.attrib.get("Position"),
                "debug_signal_observed": any(s.attrib.get("Name") == signal for s in p.findall("{*}Signal"))}
    return {"git_blob_sha1": blob(raw), "refname": root.attrib.get("RefName"),
            "package": root.attrib.get("Package"), "die": root.findtext("{*}Die"),
            "flash_kib": [int(x.text) for x in tag("Flash")],
            "ram_kib": int(root.findtext("{*}Ram")),
            "PA13": pin("PA13", "SYS_JTMS-SWDIO"), "PA14": pin("PA14", "SYS_JTCK-SWCLK")}


def collect(packet, root):
    pin_source = packet["manufacturer_pin_source"]
    sha = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()
    require(sha == pin_source["commit"], "wrong manufacturer checkout")
    paths = sorted(p.relative_to(root).as_posix() for p in (root / "mcu").glob("STM32L4*.xml"))
    require(len(paths) == pin_source["available_l4_xml_paths"] == 193, "manufacturer tree drift")
    patterns = [(p, filename_pattern(p)) for p in paths]
    observed = {}
    counts = {}
    for r in packet["records"]:
        hits = [p for p, pat in patterns if pat.fullmatch(r["icpn"])]
        require(hits == [x["path"] for x in r["pin_xml_candidates"]], "exact filename candidates drift")
        if not hits:
            continue
        require(len(hits) == 1, "ambiguous filename")
        path = hits[0]
        if path not in observed:
            p = pin_observation((root / path).read_bytes())
            require(p["git_blob_sha1"] == r["pin_xml_candidates"][0]["git_blob_sha1"], "XML blob drift")
            require(p["refname"] == Path(path).stem, "XML RefName drift")
            observed[path] = p
        p = observed[path]
        require(p["git_blob_sha1"] == r["pin_xml_candidates"][0]["git_blob_sha1"], "XML binding drift")
        # Preserve package variants and any discrepancies. No implicit pin-count
        # correction or substitution; a nominal dimensional label is not a
        # substitute for a datasheet pin table.
        package = r["package"] + str(r["pin_count"])
        issues = []
        if not exact_package_match(r, p["package"]):
            issues.append("package_label_or_pin_count_diff")
        if size_kib(r["flash_size"]) not in p["flash_kib"]:
            issues.append("capacity_diff")
        if not p["PA13"]["debug_signal_observed"] or not p["PA14"]["debug_signal_observed"] or (
                not p["PA13"]["position"] or p["PA13"]["position"] == p["PA14"]["position"]):
            issues.append("swd_pin_diff")
        k = r["batch"]
        counts.setdefault(k, {"match": 0, "needs_review": 0})["needs_review" if issues else "match"] += 1
        if issues:
            print("L4_PIN_ISSUE " + json.dumps({"icpn": r["icpn"], "path": path, "issues": issues},
                                               separators=(",", ":")))
    require(len(observed) == pin_source["unique_matched_paths"] == 189, "observed blob count drift")
    for path, p in sorted(observed.items()):
        print("L4_PIN_OBS " + json.dumps({"path": path, **p}, separators=(",", ":")))
    print("L4_PIN_SUMMARY " + json.dumps(counts, separators=(",", ":")))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--pin-root", type=Path)
    args = parser.parse_args()
    packet = json.loads(PACKET.read_text())
    validate_inventory(packet)
    if args.pin_root is not None:
        collect(packet, args.pin_root)


if __name__ == "__main__":
    main()
