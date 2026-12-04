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
    require(packet["status"] == "inventory_only_not_qualification"
            and not packet["reviewed_exact_keys"], "no L2 admission in inventory stage")
    for r, row in zip(records, rows):
        for k in ("icpn", "series", "base_device", "package", "flash_size",
                  "temperature_grade", "option_suffix", "source_reference", "source_authority"):
            require(r[k] == row[k], f"{r['icpn']}: {k} drift")
        require(r["pin_count"] == int(row["pin_count"])
                and r["target_config"] == row["openocd_target_config"] == "tcl/target/stm32l4x.cfg"
                and r["qualification_state"] == "PENDING_REVIEW"
                and r["catalog_promotion_authorized"] is False, "identity or promotion drift")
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
            if p["package"] == r["package"] + str(r["pin_count"]):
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
        "PIN_CONTENT_MATCHED": 392, "PIN_PACKAGE_LABEL_REVIEW": 43,
        "PIN_COUNT_CONFLICT": 9, "EXACT_FILENAME_NOT_FOUND": 5}, "review counts drift")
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
    print("STM32L4_INVENTORY_ONLY_PASS: 449 exact identities; 189 observed XMLs; 0 promotions")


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
        if p["package"] != package:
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
