#!/usr/bin/env python3
"""Bounded STM32L0 evidence replay and optional pinned noinit acceptance.

Inventory and parse evidence never qualify a device or authorize operations.
"""
import argparse
import csv
import hashlib
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACKET = ROOT / "data/ic-support/research/stm32l0-qualification-candidates-v1.json"
MANIFEST = ROOT / "data/device-catalog/production/icpn-v1-manifest.json"
COUNTS = (12, 29, 8, 47, 13, 35, 31, 22, 3, 5, 50, 44, 30, 7, 7, 17)
SERIES = ("010", "011", "021", "031", "041", "051", "052", "053",
          "062", "063", "071", "072", "073", "081", "082", "083")
CFG_BLOB = "249698fb10ac926e4633a45cac322d71d4eea580"


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def blob(raw):
    return hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()


def validate(q):
    catalog = q["catalog"]
    require(catalog["path"] == "data/device-catalog/research/stm32l0-commercial-icpn.csv", "catalog path")
    raw = (ROOT / catalog["path"]).read_bytes()
    require(blob(raw) == catalog["manifest_git_blob_sha1"] and
            hashlib.sha256(raw).hexdigest() == catalog["manifest_sha256"], "catalog lock")
    sources = json.loads(MANIFEST.read_text())["sources"]
    locked = [s for s in sources if s["manufacturer"] == "STMicroelectronics" and s["family"] == "STM32L0"]
    require(len(locked) == 1 and locked[0]["row_count"] == catalog["row_count"] == 360 and
            locked[0]["git_blob_sha"] == blob(raw) and locked[0]["sha256"] == catalog["manifest_sha256"], "manifest lock")
    rows = list(csv.DictReader(raw.decode().splitlines()))
    require(len(rows) == len({r["icpn"] for r in rows}) == 360, "exact inventory")
    cohorts = q["cohorts"]
    require(tuple(c["series"] for c in cohorts) == tuple("STM32L" + s for s in SERIES) and
            tuple(c["exact_count"] for c in cohorts) == COUNTS, "series count")
    for c in cohorts:
        require(c["exact_icpns"] == [r["icpn"] for r in rows if r["series"] == c["series"]] and
                len(c["exact_icpns"]) == c["exact_count"], "exact cohort binding")
    require(all(r["manufacturer"] == "STMicroelectronics" and r["family"] == "STM32L0" and
                r["openocd_target_config"] == "tcl/target/stm32l0.cfg" for r in rows), "route binding")
    engine = q["pinned_engine"]
    require(engine["source_commit"] == json.loads((ROOT / "release/plasma-openocd-engine.json").read_text())["upstream"]["commit"] ==
            "5088db4c9154ca833c6d558381074b33672e127a" and
            engine["target_config"] == "tcl/target/stm32l0.cfg" and engine["target_config_blob"] == CFG_BLOB and
            engine["flash_driver"] == "stm32lx" and engine["flash_driver_blob"] == "2e949c5dba42933d74b65a815c4289ecec12fc37", "pinned engine")
    d = q["driver_observations"]
    require(d["hardware_page_bytes"] == 128 and d["driver_sector_bytes"] == 4096 and d["word_bytes"] == 4 and
            [(x["id"], x["category"], x["max_kib"]) for x in d["classes"]] ==
            [("0x457", 1, 16), ("0x425", 2, 32), ("0x417", 3, 64), ("0x447", 5, 192)], "driver geometry")
    require(q["status"] == "bounded_review_complete_all_retained_l1" and q["reviewed_exact_keys"] == [] and
            q["pending_exact_count"] == 360 and q["promoted_l2"] == q["promoted_l3"] == 0 and
            not q["operations_executed"] and q["runtime_execution_authorized"] is False and
            q["physical_programming_qualified"] is False, "no false qualification")

    category_review(q, rows)
    pin_inventory(q)
    pin_content_review(q, rows)
    errata_review(q, rows)
    closeout_review(q, rows)


def category_review(q, rows):
    from collections import Counter
    screen = q["category_screen"]
    require(screen["status"] == "BOUNDED_CATEGORY_REVIEW_NOT_QUALIFICATION", "category review authority")
    observed = screen["rows"]
    require(len(observed) == len(rows) == 360, "category inventory length")
    categories = {1: ("0x457", (8, 16), ("011", "021")),
                  2: ("0x425", (16, 32), ("031", "041")),
                  3: ("0x417", (32, 64), ("051", "052", "053", "062", "063")),
                  5: ("0x447", (64, 128, 192), ("071", "072", "073", "081", "082", "083"))}
    for actual, inv in zip(observed, rows):
        suffix = inv["series"][-3:]
        kib = int(inv["flash_size"].split()[0])
        category = ({8: 1, 16: 1, 32: 2, 64: 3, 128: 5}[kib] if suffix == "010"
                    else next(k for k, v in categories.items() if suffix in v[2]))
        devid, sizes, _ = categories[category]
        manual = "RM0451" if suffix == "010" else {"1": "RM0377", "2": "RM0376", "3": "RM0367"}[suffix[-1]]
        split = category == 5 and kib >= 128
        state = ("L010_SINGLE_BANK_DRIVER_FORCES_DUAL" if split and suffix == "010"
                 else "DUAL_BANK_ROUTE_COVERAGE_PENDING" if split else "SINGLE_BANK_CANDIDATE")
        require(kib in sizes and actual == {
            "icpn": inv["icpn"], "series": inv["series"], "kib": kib, "category": category,
            "device_id": devid, "manual": manual, "bank_review": state,
            "driver_declared_bank_kib": kib // 2 if split else kib,
            "disposition": "RETAIN_L1_PENDING_REVIEW"}, "exact category/bank disposition")
    require(dict(Counter(str(r["category"]) for r in observed)) == screen["counts"] ==
            {"1": 41, "2": 62, "3": 100, "5": 157}, "category totals")
    require(dict(Counter(r["bank_review"] for r in observed)) == screen["bank_counts"] ==
            {"SINGLE_BANK_CANDIDATE": 216, "L010_SINGLE_BANK_DRIVER_FORCES_DUAL": 2,
             "DUAL_BANK_ROUTE_COVERAGE_PENDING": 142}, "bank totals")
    require(screen["manuals"]["RM0451"]["pages"] == [34, 89, 717] and
            screen["manuals"]["RM0451"]["revision"] == 3, "L010 reference evidence")
    receipt = screen["noinit_receipt"]
    require((receipt["source_head"], receipt["run_id"], receipt["job_id"], receipt["engine_id"]) ==
            ("673b5ee190eb1718fe7f6befc2b47424572d4679", 47598632830, 145921458706,
             "0.12.0+dev-5088db4c9154-a6f5c8d07442abea") and
            receipt["result"] == "PASS" and receipt["scope"] == "config_only_noinit" and
            receipt["configured_work_area_bytes"] == 0 and not receipt["operations_executed"] and
            receipt["physical_programming_qualified"] is False, "noinit receipt boundary")


def pin_inventory(q):
    import re
    from collections import Counter
    source = q["manufacturer_pin_source"]
    require(source["repository"] == "STMicroelectronics/STM32_open_pin_data" and
            source["commit"] == "45c04599e2e0a788c5ed9b6218dc5a28a36041f7" and source["tree_complete"] is True,
            "manufacturer pin source identity")
    rows = source["rows"]
    require([r["icpn"] for r in rows] == [r["icpn"] for r in q["category_screen"]["rows"]], "pin exact scope")
    observed = {}
    for row in rows:
        require(row["status"] == "PIN_CONTENT_NOT_REVIEWED" and len(row["candidates"]) <= 1, "pin review boundary")
        for item in row["candidates"]:
            path = Path(item["path"])
            require(path.parent == Path("mcu") and re.fullmatch(r"STM32L0[A-Za-z0-9()\-]+\.xml", path.name),
                    "pin source path")
            pattern = re.sub(r"\(([A-Z0-9-]+)\)", lambda m: "[" + m[1].replace("-", "") + "]", path.stem)
            require(re.fullmatch(pattern.replace("x", "[0-9]") + "(?:TR)?", row["icpn"]) is not None and
                    re.fullmatch(r"[0-9a-f]{40}", item["git_blob_sha1"]) is not None, "exact XML candidate")
            require(observed.setdefault(item["path"], item["git_blob_sha1"]) == item["git_blob_sha1"], "pin blob consistency")
    require(dict(Counter(str(len(r["candidates"])) for r in rows)) == source["match_counts"] == {"0": 24, "1": 336} and
            source["filename_candidate_count"] == 113 and len(observed) == source["matched_unique_files"] == 105,
            "manufacturer pin counts")
    return observed


def acquire_pins(q, checkout):
    """Temporary source acquisition; stdout evidence for immutable later replay."""
    import xml.etree.ElementTree as ET
    from collections import Counter
    source = q["manufacturer_pin_source"]
    require(subprocess.check_output(["git", "-C", str(checkout), "rev-parse", "HEAD"], text=True).strip() ==
            source["commit"], "manufacturer checkout mismatch")
    observed = {}
    for name, digest in pin_inventory(q).items():
        raw = (checkout / name).read_bytes()
        require(blob(raw) == digest, "manufacturer XML bytes mismatch")
        m = ET.fromstring(raw)
        ns = {"m": m.tag.split("}")[0].lstrip("{")}
        def values(tag):
            return [x.text for x in m.findall("m:" + tag, ns)]
        pins = [{"name": p.get("Name"), "position": p.get("Position"), "type": p.get("Type"),
                 "signals": [s.get("Name") for s in p.findall("m:Signal", ns)]}
                for p in m.findall("m:Pin", ns)]
        observed[name] = {"git_blob_sha1": digest, "refname": m.get("RefName"), "package": m.get("Package"),
                          "die": values("Die"), "flash_kib": values("Flash"), "ram_kib": values("Ram"),
                          "voltage": [x.attrib for x in m.findall("m:Voltage", ns)],
                          "temperature": [x.attrib for x in m.findall("m:Temperature", ns)],
                          "pin_count": len(pins),
                          "pins": [p for p in pins if p["name"].startswith(("PA13", "PA14")) or
                                   "BOOT" in p["name"] or p["type"] in ("Power", "Reset")]}
        print("STM32L0_PIN_OBSERVATION " + json.dumps({"path": name, **observed[name]}, sort_keys=True))
    print("STM32L0_PIN_ACQUISITION_PASS: " + json.dumps({"files": len(observed),
          "raw_pin_records": sum(x["pin_count"] for x in observed.values())}, sort_keys=True))


def pin_content_review(q, rows):
    from collections import Counter
    screen = q["pin_content_review"]
    receipt = screen["receipt"]
    require(screen["status"] == "HOSTED_CI_XML_BYTES_MATCH_CORE_SCREEN_NOT_L2" and
            receipt == {"head": "6abc307a459fabb5c30cce874932ad759dee19c5", "run_id": 47611564138,
                        "job_id": 145962205251, "files": 105, "raw_pin_records": 5139}, "pin receipt")
    obs = screen["observed_files"]
    locked = pin_inventory(q)
    require(set(obs) == set(locked) and len(obs) == 105 and
            sum(x["pin_count"] for x in obs.values()) == 5139, "pin evidence set")
    for path, p in obs.items():
        require(p["path"] == path and p["git_blob_sha1"] == locked[path] and
                p["refname"] == Path(path).stem, "pin evidence identity")
    counts, banks, temperatures = Counter(), Counter(), Counter()
    require(len(screen["rows"]) == len(rows) == 360, "pin disposition count")
    for actual, inv, cat, candidate in zip(screen["rows"], rows, q["category_screen"]["rows"],
                                           q["manufacturer_pin_source"]["rows"]):
        state, temp, path = "NO_EXACT_XML", None, None
        if candidate["candidates"]:
            path = candidate["candidates"][0]["path"]
            p = obs[path]
            require(p["die"] == ["DIE" + cat["device_id"][2:]] and
                    p["package"] == inv["package"] + inv["pin_count"] and
                    cat["kib"] in [int(v) for v in p["flash_kib"]] and
                    p["pin_count"] == int(inv["pin_count"]), "pin identity geometry")
            pins = p["pins"]
            swd = [x for x in pins if x["name"] == "PA13" and "SYS_SWDIO" in x["signals"]]
            swc = [x for x in pins if x["name"] == "PA14" and "SYS_SWCLK" in x["signals"]]
            require(len(swd) == len(swc) == 1 and swd[0]["position"] != swc[0]["position"] and
                    any(x["type"] == "Reset" for x in pins) and
                    any("BOOT" in x["name"] for x in pins) and
                    any(x["name"].startswith("VDD") for x in pins), "core pin evidence")
            ground = any(x["name"].startswith("VSS") for x in pins)
            require(ground or p["package"] == "UFQFPN32", "unexpected missing ground")
            state = "PIN_CORE_MATCH_GROUND_PIN_PRESENT" if ground else "PIN_CORE_MATCH_EXPOSED_PAD_REVIEW"
            require(len(p["temperature"]) == 1 and len(p["voltage"]) == 1, "raw electrical evidence")
            t = p["temperature"][0]
            temp = "XML_RANGE_MATCH" if inv["temperature_grade"] == t["Min"] + ".." + t["Max"] + " C" else "XML_RANGE_DIFF"
            temperatures[temp] += 1
        require(actual == {"icpn": inv["icpn"], "state": state, "temperature_observation": temp,
                           "option_suffix": inv["option_suffix"], "catalog_temperature": inv["temperature_grade"],
                           "source_reference": inv["source_reference"], "xml_path": path,
                           "qualification_state": "RETAIN_L1_PENDING_REVIEW"}, "exact pin disposition")
        counts[state] += 1
        banks[cat["bank_review"] + "/" + state] += 1
    require(dict(counts) == screen["counts"] ==
            {"PIN_CORE_MATCH_GROUND_PIN_PRESENT": 304, "PIN_CORE_MATCH_EXPOSED_PAD_REVIEW": 32,
             "NO_EXACT_XML": 24} and dict(banks) == screen["bank_counts"] and
            dict(temperatures) == screen["temperature_counts"] == {"XML_RANGE_MATCH": 173, "XML_RANGE_DIFF": 163},
            "pin and electrical disposition totals")


def pin_negative(q):
    screen = q["pin_content_review"]
    first = next(iter(screen["observed_files"].values()))
    for obj, key, bad in ((first, "die", ["DIE000"]), (first, "flash_kib", ["999"]),
                          (first, "git_blob_sha1", "0" * 40),
                          (screen["rows"][0], "qualification_state", "SUPPORTED_SOURCE_ONLY")):
        old = obj[key]
        obj[key] = bad
        try:
            try:
                validate(q)
            except AssertionError:
                pass
            else:
                raise AssertionError("pin negative control accepted: " + key)
        finally:
            obj[key] = old


def errata_review(q, rows):
    from collections import Counter
    screen = q["errata_review"]
    require(screen["status"] == "VISUAL_TABLE_1_2_AND_SYSTEM_SUMMARY_REVIEWED_BYTES_NOT_ATTESTED", "errata review boundary")
    docs = screen["documents"]
    require({k: v["revision"] for k, v in docs.items()} ==
            {"ES0483": 3, "ES0332": 6, "ES0322": 5, "ES0251": 6, "ES0292": 8},
            "official errata revisions")
    for document, d in docs.items():
        require(d["reviewed_pages"] == [1, 2] and d["url"].startswith("https://www.st.com/resource/en/errata_sheet/" + document.lower()),
                "official errata source identity")
    require(len(screen["rows"]) == len(rows) == 360, "errata exact inventory")
    counts = Counter()
    for actual, inv, cat in zip(screen["rows"], rows, q["category_screen"]["rows"]):
        suffix = inv["series"][-3:]
        doc = ("ES0483" if suffix == "010" else "ES0332" if suffix in ("011", "021") else
               "ES0322" if suffix in ("031", "041") else "ES0251" if suffix in ("051", "052", "053", "062", "063")
               else "ES0292")
        revs = ({"8": ["0x1008"], "16": ["0x1008"], "32": ["0x2018"], "64": ["0x1008"], "128": ["0x2008"]}[str(cat["kib"])]
                if doc == "ES0483" else ["0x1000"] if suffix == "011" else ["0x1008"] if suffix == "021"
                else ["0x1000", "0x2000", "0x2008", "0x2018"] if doc == "ES0322"
                else ["0x1000", "0x1008", "0x1018", "0x1038"] if doc == "ES0251"
                else ["0x1000", "0x2000", "0x2008"])
        require(inv["base_device"] in [inv["series"] + s for s in docs[doc]["series"][inv["series"]].split()],
                "base device not listed")
        require(actual == {"icpn": inv["icpn"], "base_device": inv["base_device"], "document": doc,
                           "document_revision": docs[doc]["revision"], "base_listed": True, "document_rev_ids": revs,
                           "state": "TABLE_1_2_APPLICABILITY_MATCH", "operation_review": "PENDING",
                           "physical_programming_qualified": False}, "exact errata disposition")
        counts[doc] += 1
    require(dict(counts) == screen["counts"] ==
            {"ES0483": 12, "ES0332": 37, "ES0322": 60, "ES0251": 96, "ES0292": 155} and
            screen["base_listed_count"] == 360 and screen["base_not_listed_count"] == 0 and not screen["missing"],
            "errata totals")
    require(q["publication_boundary_review"]["status"] == "PRODUCT_CODE_UNCHANGED_ENGINEERING_ADMISSION_PENDING",
            "publication boundary")


def errata_negative(q):
    screen = q["errata_review"]
    first = screen["rows"][0]
    for obj, key, bad in ((first, "document_rev_ids", ["0xffff"]),
                          (first, "base_listed", False),
                          (screen["documents"]["ES0483"], "revision", 4),
                          (first, "operation_review", "PASS")):
        old = obj[key]
        obj[key] = bad
        try:
            try:
                validate(q)
            except AssertionError:
                pass
            else:
                raise AssertionError("errata negative control accepted: " + key)
        finally:
            obj[key] = old


def closeout_review(q, rows):
    from collections import Counter
    c = q["closeout"]
    require(c["status"] == "EVIDENCE_ONLY_RETAIN_L1", "closeout authority")
    require(c["result"] == {"reviewed_exact_count": 360, "retained_l1": 360, "promoted_l2": 0,
            "promoted_l3": 0, "physical_programming": "NOT_RUN", "sqlite_publication": "NOT_RUN",
            "controller_product_code_changed": False, "engine_recompiled": False}, "closeout non-claims")
    a = c["algorithm_specification"]
    require(a["status"] == "REVIEW_REQUIREMENTS_NOT_EXECUTABLE" and
            (a["hardware_page_bytes"], a["openocd_sector_bytes"], a["program_word_bytes"], a["erased_byte"]) ==
            (128, 4096, 4, 0) and
            a["operation_results"] == {op: "NOT_RUN" for op in ("probe", "erase", "program", "read", "verify")},
            "algorithm review only")
    gap = c["blockers"]["L0-ALG-02"]
    sample = gap["counterexample"]
    require(gap["adapter_blob"] == "89b0c1226b6fbe6a6dbddfd0c593bb9df60bf683" and
            gap["driver_blob"] == q["pinned_engine"]["flash_driver_blob"] and
            sample == {"correctly_erased_byte": 0, "expected_adapter_byte": 255, "adapter_blank_check": False} and
            bytes([sample["correctly_erased_byte"]]) * 4096 != bytes([sample["expected_adapter_byte"]]) * 4096,
            "static erased-byte mismatch")
    exact = c["exact_reasons"]
    require(set(exact) == {r["icpn"] for r in rows} and len(exact) == 360, "closeout exact keys")
    counter = Counter()
    for inv, cat, pin in zip(rows, q["category_screen"]["rows"], q["pin_content_review"]["rows"]):
        reasons = ["L0-ADMISSION-01", "L0-ALG-01", "L0-ALG-02", "L0-ALG-03", "L0-ALG-04",
                   "L0-ERRATA-01", "L0-ELEC-01"]
        if cat["bank_review"] == "L010_SINGLE_BANK_DRIVER_FORCES_DUAL":
            reasons.append("L0-BANK-01")
        if cat["bank_review"] == "DUAL_BANK_ROUTE_COVERAGE_PENDING":
            reasons.append("L0-BANK-02")
        if pin["state"] == "NO_EXACT_XML":
            reasons.append("L0-PIN-01")
        if pin["state"] == "PIN_CORE_MATCH_EXPOSED_PAD_REVIEW":
            reasons.append("L0-PIN-02")
        if pin["temperature_observation"] == "XML_RANGE_DIFF":
            reasons.append("L0-TEMP-01")
        if pin["option_suffix"] not in ("", "TR"):
            reasons.append("L0-OPTION-01")
        require(exact[inv["icpn"]] == reasons, "exact retained L1 reason binding")
        counter.update(reasons)
    require(dict(counter) == c["reason_counts"] and set(counter) == set(c["blockers"]), "closeout reason totals")


def closeout_negative(q):
    c = q["closeout"]
    first = next(iter(c["exact_reasons"]))
    for obj, key, bad in ((c["result"], "promoted_l2", 1),
                          (c["algorithm_specification"], "erased_byte", 255),
                          (c["exact_reasons"], first, []),
                          (c["result"], "sqlite_publication", "PASS")):
        old = obj[key]
        obj[key] = bad
        try:
            try:
                validate(q)
            except AssertionError:
                pass
            else:
                raise AssertionError("closeout negative control accepted: " + key)
        finally:
            obj[key] = old


def category_negative(q):
    screen = q["category_screen"]
    split = next(r for r in screen["rows"] if r["bank_review"] == "L010_SINGLE_BANK_DRIVER_FORCES_DUAL")
    for obj, key, bad in ((split, "driver_declared_bank_kib", 128),
                          (split, "bank_review", "SINGLE_BANK_CANDIDATE"),
                          (screen["rows"][0], "category", 9),
                          (screen["noinit_receipt"], "operations_executed", ["erase"])):
        old = obj[key]
        obj[key] = bad
        try:
            try:
                validate(q)
            except AssertionError:
                pass
            else:
                raise AssertionError("negative category control accepted: " + key)
        finally:
            obj[key] = old


def negative(q):
    for obj, key, bad in ((q, "promoted_l2", 1),
                         (q["cohorts"][0], "exact_icpns", ["UNKNOWN"]),
                         (q["driver_observations"], "driver_sector_bytes", 128),
                         (q["pinned_engine"], "source_commit", "0" * 40),
                         (q, "physical_programming_qualified", True)):
        old = obj[key]
        obj[key] = bad
        try:
            try:
                validate(q)
            except AssertionError:
                pass
            else:
                raise AssertionError("negative control accepted: " + key)
        finally:
            obj[key] = old


def noinit(engine_root):
    from unified_openocd_engine import load_installed_engine
    engine = load_installed_engine(engine_root)
    cfg = engine["scripts_root"] / "target/stm32l0.cfg"
    require(blob(cfg.read_bytes()) == CFG_BLOB, "installed CFG drift")
    base = [str(engine["binary"]), "-s", str(engine["scripts_root"]), "-c", "noinit"]
    negative = subprocess.run(base + ["-c", "adapter driver dummy", "-c", "transport select swd",
                                     "-f", "target/stm32l0.cfg", "-c", "shutdown"],
                              text=True, capture_output=True, timeout=15)
    require(negative.returncode != 0 and "transport" in (negative.stdout + negative.stderr).lower(),
            "dummy negative transport")
    commands = ["remote_bitbang port 0", "remote_bitbang host /nonexistent/plasma-l0-no-adapter",
                "set b [flash list]", "echo PLASMA_L0_COUNT=[llength $b]", "array set f [lindex $b 0]",
                "echo PLASMA_L0_FLASH=$f(name):$f(driver):$f(base)",
                "echo PLASMA_L0_TRANSPORT=[transport select]", "echo PLASMA_L0_TARGETS=[target names]",
                "echo PLASMA_L0_WORKAREA=[stm32l0.cpu cget -work-area-size]", "shutdown"]
    argv = base + ["-c", "adapter driver remote_bitbang", "-c", "transport select swd",
                   "-c", "set WORKAREASIZE 0", "-f", "target/stm32l0.cfg"]
    for command in commands:
        argv += ["-c", command]
    r = subprocess.run(argv, text=True, capture_output=True, timeout=15)
    output = r.stdout + r.stderr
    require(r.returncode == 0 and all(m in output for m in (
        "PLASMA_L0_COUNT=1", "PLASMA_L0_FLASH=stm32l0.flash:stm32lx:0x08000000",
        "PLASMA_L0_TRANSPORT=swd", "PLASMA_L0_TARGETS=stm32l0.cpu",
        "PLASMA_L0_WORKAREA=0x00000000")), "L0 noinit: " + output[-1200:])
    return {"result": "PASS", "scope": "config_only_noinit", "engine_id": engine["engine_id"],
            "target_config_git_blob_sha1": CFG_BLOB, "negative_dummy_transport": "PASS",
            "configured_work_area_bytes": 0, "operations_executed": [],
            "physical_programming_qualified": False}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine-root", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--pin-checkout", type=Path)
    args = parser.parse_args()
    if args.engine_root:
        proof = noinit(args.engine_root)
        if args.output:
            args.output.write_text(json.dumps(proof, indent=2) + "\n")
        print("STM32L0_NOINIT_PASS: " + json.dumps(proof, sort_keys=True))
    else:
        q = json.loads(PACKET.read_text())
        validate(q)
        negative(q)
        category_negative(q)
        pin_negative(q)
        errata_negative(q)
        closeout_negative(q)
        print("STM32L0_CLOSEOUT_PASS: 360 exact dispositions retained L1; erased-byte static mismatch; 4 negative controls; no promotion/publication")
        print("STM32L0_ERRATA_REPLAY_PASS: 5 official covers and system tables, 360 exact base/revision matches, 4 negative controls; E/P/V NOT_RUN")
        print("STM32L0_PIN_REPLAY_PASS: 105 files, 5139 raw records, 304 ground-pin matches, 32 pad review, 24 no exact XML; 4 negative controls")
        if args.pin_checkout:
            acquire_pins(q, args.pin_checkout)
        print("STM32L0_CATEGORY_REVIEW_PASS: 360 exact rows; 216 single-bank candidates, 2 L010 bank conflicts, 142 dual-bank route pending; 4 negative controls")
        print("STM32L0_INVENTORY_PASS: 360 exact ICPNs, 16 cohorts, 5 negative controls; zero promotions; E/P/V NOT_RUN")
