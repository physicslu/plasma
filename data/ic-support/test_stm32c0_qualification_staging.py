#!/usr/bin/env python3
"""Offline replay of STM32C0 exact inventory and sealed CI observations.
No device operation or L2 promotion from filename, pin or document matches.
"""
import csv
import hashlib
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACKET = ROOT / "data/ic-support/research/stm32c0-qualification-candidates-v1.json"
MANIFEST = ROOT / "data/device-catalog/production/icpn-v1-manifest.json"
COUNTS = (22, 44, 27, 63, 70)
PIN_COMMIT = "45c04599e2e0a788c5ed9b6218dc5a28a36041f7"

def require(condition, message):
    if not condition:
        raise AssertionError(message)

def blob(raw):
    return hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\x00" + raw).hexdigest()

def pattern(path):
    stem = Path(path).stem
    require(re.fullmatch(r"[A-Za-z0-9()\-]+", stem), "invalid XML filename")
    return re.compile(re.sub(r"\(([A-Z0-9-]+)\)", lambda m: "[" + m[1].replace("-", "") + "]", stem).replace("x", "[0-9]") + r"(?:TR)?")

def validate(q):
    c = q["catalog"]
    raw = (ROOT / c["path"]).read_bytes()
    require(blob(raw) == c["manifest_git_blob_sha1"] and hashlib.sha256(raw).hexdigest() == c["manifest_sha256"], "CSV lock")
    manifest = json.loads(MANIFEST.read_text())
    entries = [e for e in manifest["sources"] if e["manufacturer"] == "STMicroelectronics" and e["family"] == "STM32C0"]
    require(len(entries) == 1 and entries[0]["row_count"] == 226 and entries[0]["git_blob_sha"] == blob(raw) and entries[0]["sha256"] == c["manifest_sha256"], "manifest reconciliation")
    with (ROOT / c["path"]).open(newline="") as f:
        rows = list(csv.DictReader(f))
    records = q["records"]
    require(len(rows) == len(records) == 226 and len({r["icpn"] for r in records}) == 226, "exact count")
    require(tuple(sum(r["batch"] == f"C0-B{i}" for r in records) for i in range(1, 6)) == COUNTS, "batch count")
    require(q["status"] == "bounded_review_complete_all_retained_l1" and q["reviewed_exact_keys"] == [r["icpn"] for r in records], "no inventory-only promotions")
    pin = q["manufacturer_pin_source"]
    require(pin["commit"] == PIN_COMMIT and len(pin["candidates"]) == 84, "pin source lock")
    for r, row in zip(records, rows):
        for field in ("icpn", "series", "base_device", "package", "flash_size", "temperature_grade", "option_suffix", "source_reference", "source_authority"):
            require(r[field] == row[field], f"{r['icpn']}: identity drift")
        require(r["pin_count"] == int(row["pin_count"]) and r["target_config"] == row["openocd_target_config"] == "tcl/target/stm32c0x.cfg", "route")
        require(r["qualification_state"] == "REVIEWED_RETAIN_L1_BLOCKED" and not r["catalog_promotion_authorized"] and not r["physical_programming_qualified"] and not r["runtime_execution_authorized"], "non-authority")
        require(r["pin_xml_candidates"] == [p for p in pin["candidates"] if pattern(p["path"]).fullmatch(r["icpn"])], "exact filename binding")
        cls = q["classes"][r["batch"]]
        require(r["series"] in cls["series"] and int(r["flash_size"].split()[0]) in cls["sizes"], "capacity class")
        require(r["errata_applicability"]["base_listed"] == (r["base_device"][len(r["series"]):] in cls["bases"]), "errata applicability")
        g = r["geometry_candidate"]
        require(g["flash_size_bytes"] == int(r["flash_size"].split()[0]) * 1024 and g["page_size_bytes"] == 2048 and g["page_count"] * 2048 == g["flash_size_bytes"] and g["program_unit_bytes"] == 8, "candidate geometry")
    print("STM32C0_INVENTORY_PASS: 226 exact identities; 0 L2 promotions")

OBSERVATIONS = ROOT / "data/ic-support/research/stm32c0-qualification-ci-observations-v1.json"
OBSERVATIONS_BLOB = "5233f6396a0ea70888baf845ef01dfdb0e32610a"
SOURCE_HEAD = "4c752de34d1128500e25b80c817265da270580d7"

def roles_for(pins):
    return {
        "power": [p for p in pins if p["type"] == "Power"],
        "reset": [p for p in pins if "NRST" in p["name"] or any("NRST" in s for s in p["signals"])],
        "boot": [p for p in pins if "BOOT" in p["name"] or any("BOOT" in s for s in p["signals"])],
        "swd": [p for p in pins if any("SWD" in s or "SWCLK" in s or "JTMS" in s or "JTCK" in s for s in p["signals"]) or re.match(r"PA1[34](?:\b|$)", p["name"])],
        "reference": [p for p in pins if "VREF" in p["name"]],
    }

def replay(q, evidence):
    require(evidence["status"] == "historical_ci_observations_not_qualification", "evidence authority")
    require((evidence["source_head"], evidence["source_run_id"], evidence["source_job_id"], evidence["source_pin_commit"]) ==
            (SOURCE_HEAD, 47457736760, 145475344199, PIN_COMMIT), "source CI identity")
    pins = evidence["pin_observations"]
    by_path = {p["path"]: p for p in pins}
    expected = {p["path"]: p["git_blob_sha1"] for p in q["manufacturer_pin_source"]["candidates"]}
    require(len(pins) == len(by_path) == len(expected) == 84, "pin observation count")
    require({k: v["git_blob_sha1"] for k, v in by_path.items()} == expected, "pin source lock")
    for p in pins:
        records = p["pin_records"]
        require(records and all(r["name"] and r["position"] and isinstance(r["signals"], list) for r in records), "pin identity")
        require(p["physical_positions"] == sorted({r["position"] for r in records}), "physical position set")
        require(p["roles"] == roles_for(records), "raw role projection")
    receipts = evidence["pdf_receipts"]
    require(len(receipts) == len({p["url"] for p in receipts}) == len(q["official_documents"]) == 11, "PDF receipt count")
    by_url = {p["url"]: p for p in receipts}
    for d in q["official_documents"]:
        p = by_url[d["url"]]
        require((p["document"], p["requested_revision"]) == (d["document"], d["revision"]), "PDF identity")
        require(p["status"] == "RAW_PDF_BYTES_HASHED_REVISION_NOT_ATTESTED" and
                re.fullmatch(r"[0-9a-f]{64}", p["sha256"]) and 0 < p["bytes"] <= 100 * 1024 * 1024, "PDF receipt only")
    observed = evidence["exact_observations"]
    require(len(observed) == len(q["records"]) == 226, "exact observation count")
    for r, row in zip(q["records"], observed):
        require((row["icpn"], row["batch"]) == (r["icpn"], r["batch"]), "exact row identity")
        paths = [p["path"] for p in r["pin_xml_candidates"]]
        require(row["xml_paths"] == paths, "exact XML association")
        checks = None
        if len(paths) == 1:
            p = by_path[paths[0]]
            checks = {
                "blob_match": p["git_blob_sha1"] == r["pin_xml_candidates"][0]["git_blob_sha1"],
                "position_count_match": len(p["physical_positions"]) == r["pin_count"],
                "flash_capacity_list_contains_exact": int(r["flash_size"].split()[0]) in p["flash_kib"],
                "swdio_present": any("DEBUG_SWDIO" in x["signals"] for x in p["pin_records"]),
                "swclk_present": any("DEBUG_SWCLK" in x["signals"] for x in p["pin_records"]),
                "power_present": bool(p["roles"]["power"]),
                "reset_present": bool(p["roles"]["reset"]),
                "boot_present": bool(p["roles"]["boot"]),
                "voltage_xml_present": bool(p["voltage_xml"]),
                "temperature_xml_present": bool(p["temperature_xml"]),
            }
        require(row["xml_checks"] == checks, "exact checks drift: " + r["icpn"])
        reasons = [] if checks is not None else ["NO_EXACT_XML_MATCH" if not paths else "AMBIGUOUS_XML_MATCH"]
        if checks is not None:
            reasons.extend(k.upper() + "_NOT_VERIFIED" for k, v in checks.items() if not v)
        reasons.append("DATASHEET_REVISION_AND_ELECTRICAL_PROFILE_NOT_ATTESTED")
        reasons.append("RM_APPLICABILITY_AND_BUSY_MASK_UNRESOLVED" if r["batch"] == "C0-B5" else "CFGBSY_ENGINE_COMPATIBILITY_UNRESOLVED")
        if r["batch"] in ("C0-B1", "C0-B2"):
            reasons.append("REV_A_SRAM_ERRATUM_UNRESOLVED")
        require(row["reasons"] == reasons, "exact retention reason drift")
        require(row["disposition"] == "L1_RETAIN_PENDING_QUALIFICATION" and
                all(row[k] is False for k in ("catalog_promotion_authorized", "runtime_execution_authorized", "physical_programming_qualified")), "unexpected admission")
    counts = {
        "exact_rows": len(observed),
        "pin_observations": len(pins),
        "pin_records": sum(len(p["pin_records"]) for p in pins),
        "pdf_receipts": len(receipts),
        "exact_single_xml": sum(r["xml_checks"] is not None for r in observed),
        "no_exact_xml": sum(not r["xml_paths"] for r in observed),
        "voltage_xml_missing_among_matched": sum(r["xml_checks"] is not None and not r["xml_checks"]["voltage_xml_present"] for r in observed),
        "temperature_xml_missing_among_matched": sum(r["xml_checks"] is not None and not r["xml_checks"]["temperature_xml_present"] for r in observed),
        "l2_promotions": 0,
    }
    require(evidence["counts"] == counts, "aggregate counts drift")
    require(counts["exact_single_xml"] == 217 and counts["no_exact_xml"] == 9, "sealed coverage")
    return counts

def negative_checks(q, evidence):
    row = evidence["exact_observations"][0]
    for obj, key, bad in (
        (row, "catalog_promotion_authorized", True),
        (row, "xml_paths", []),
        (row, "reasons", []),
        (evidence["pdf_receipts"][0], "status", "VERIFIED"),
        (evidence["pin_observations"][0], "git_blob_sha1", "0" * 40),
    ):
        old = obj[key]
        obj[key] = bad
        try:
            try:
                replay(q, evidence)
            except AssertionError:
                pass
            else:
                raise AssertionError("negative control accepted: " + key)
        finally:
            obj[key] = old

def validate_source_review(q):
    review = q["source_review"]
    blocker = review["cfbgsy"]
    require(blocker["status"] == "BLOCKED_ALL_226_PINNED_ENGINE_SOURCE_MISMATCH", "source review disposition")
    require(blocker["affected_exact_icpns"] == len(q["records"]) == 226, "affected exact count")
    require(blocker["affected_batches"] == [
        {"batch": r["batch"], "exact_icpns": r["total"]} for r in q["batch_counts"]
    ], "affected batch coverage")
    require(tuple(r["exact_icpns"] for r in blocker["affected_batches"]) == COUNTS, "affected batch count")
    require(q["pinned_engine"]["source_commit"] == "5088db4c9154ca833c6d558381074b33672e127a", "review engine source")
    source_paths = {
        "src/flash/nor/stm32l4x.h",
        "src/flash/nor/stm32l4x.c",
        "contrib/loaders/flash/stm32/stm32l4x.c",
    }
    witnesses = blocker["pinned_code_review"]
    require(len(witnesses) == 3 and {w["path"] for w in witnesses} == source_paths, "host and loader review scope")
    require(all(w["git_blob_sha1"] == q["pinned_engine"]["source_files"][w["path"]] for w in witnesses), "review source locks")
    required_mask = int(blocker["required_mask"], 16)
    actual_mask = int(blocker["pinned_driver_mask"], 16)
    require((required_mask, actual_mask) == (0x50000, 0x10000), "busy mask review")
    witness = blocker["counterexample"]
    sr = int(witness["status_register"], 16)
    require(sr == 0x40000 and bool(sr & actual_mask) is witness["pinned_poll_busy"] is False and
            bool(sr & required_mask) is witness["required_poll_busy"] is True, "busy predicate counterexample")
    require(blocker["manufacturer_evidence"]["revision"] == 6 and
            blocker["manufacturer_evidence"]["byte_revision_attested"] is False, "manufacturer attestation boundary")
    require("RM0490 Rev6" in q["classes"]["C0-B5"]["rm"], "C09 scope")
    require(review["algorithm_candidate"]["status"] == "SPECIFICATION_DRAFT_NOT_EXECUTABLE", "algorithm authority")
    require(all(r["catalog_promotion_authorized"] is False for r in q["records"]), "source mismatch blocks promotion")

def source_review_negative_checks(q):
    review = q["source_review"]["cfbgsy"]
    for key, bad in (("affected_exact_icpns", 156), ("pinned_driver_mask", "0x00050000"),
                     ("status", "QUALIFIED")):
        old = review[key]
        review[key] = bad
        try:
            try:
                validate_source_review(q)
            except AssertionError:
                pass
            else:
                raise AssertionError("negative source control accepted: " + key)
        finally:
            review[key] = old

def validate_supplemental_review(q):
    review = q["source_review"]["supplemental_manufacturer_review"]
    require(review["status"] == "DOCUMENT_REVIEW_NOT_PROGRAMMING_QUALIFICATION", "supplemental authority")
    docs = review["datasheet_observations"]
    require(len(docs) == 5 and {d["batch"] for d in docs} == {r["batch"] for r in q["records"]}, "document cohort scope")
    require(all(d["byte_revision_attested"] is False and d["vdd_operating_range_v"] == [2, 3.6] for d in docs), "document evidence boundary")
    gaps = {r["icpn"]: r for r in q["records"] if not r["pin_xml_candidates"]}
    maps = review["pin_gap_review"]
    keys = [icpn for m in maps for icpn in m["exact_icpns"]]
    require(len(keys) == len(set(keys)) == 9 and set(keys) == set(gaps), "exact XML gap coverage")
    require(len(maps) == 3, "package cohort count")
    resolved = 0
    conflicts = 0
    for m in maps:
        pins = m["pin_map"]
        require(all(gaps[k]["batch"] == m["batch"] for k in m["exact_icpns"]), "cohort mismatch")
        positions = set(str(i) for i in range(1, 33)) if m["batch"] == "C0-B3" else {a + str(i) for a in "ABCDEFGH" for i in range(1, 9)}
        require(set(pins) == positions and all(pins.values()), "complete physical position set")
        roles = m["programming_pin_positions"]
        for role, signal in (("SWDIO", "PA13"), ("SWCLK_BOOT0", "PA14-BOOT0"), ("NRST", "PF2-NRST"), ("VDD_VDDA", "VDD/VDDA"), ("VSS_VSSA", "VSS/VSSA")):
            require(pins[roles[role]] == signal, "programming pin role")
        if m["batch"] == "C0-B3":
            require(m["status"] == "VISUAL_PACKAGE_MAP_REVIEWED_EXACT_CODES_LISTED" and m["exposed_pad"] == "VSS", "QFN evidence")
            require(len(m["exact_icpns"]) == 6, "QFN exact count")
            resolved += len(m["exact_icpns"])
        else:
            require(m["status"] == "PACKAGE_MAP_OBSERVED_EXACT_CAPACITY_CONFLICT", "capacity conflict must remain")
            c = m["conflict"]
            expected = (128, 64) if m["batch"] == "C0-B4" else (256, 128)
            require((c["datasheet_package_flash_kib"], c["catalog_flash_kib"]) == expected, "capacity evidence")
            require(all(int(gaps[k]["flash_size"].split()[0]) == expected[1] for k in m["exact_icpns"]), "catalog capacity changed")
            conflicts += len(m["exact_icpns"])
        if m["batch"] == "C0-B4":
            require(m["swd_supply_domain"] == "VDDIO2" and pins[roles["VDDIO2"]] == "VDDIO2", "N version rail")
            require({roles["SWDIO"], roles["SWCLK_BOOT0"]} <= set(m["vddio2_positions"]) <= set(pins), "SWD rail membership")
    require(review["counts"] == {"missing_xml_historical": 9, "exact_codes_with_visual_pin_map_no_known_capacity_conflict": resolved, "exact_codes_with_document_capacity_conflict": conflicts} and (resolved, conflicts) == (6, 3), "gap disposition totals")
    electrical = review["electrical_observations"]
    require(electrical["vddio2_range_v"] == [1.65, 3.6] and electrical["vdd_operating_range_v"] == [2, 3.6], "rail ranges")
    sram = q["source_review"]["sram"]
    require(sram["status"] == "REV_A_APPLICABILITY_CONFIRMED_WORKAROUND_NOT_QUALIFIED" and sram["affected_potential_exact_icpns"] == sum(COUNTS[:2]) == 66, "SRAM boundary")
    require(set(sram["revision_policy"]) == {"0x1000", "0x1001", "unknown"}, "revision policy")
    require(sram["source_path_review"]["cfg_blob"] == q["pinned_engine"]["source_files"]["tcl/target/stm32c0x.cfg"], "SRAM cfg lock")
    require(sram["source_path_review"]["driver_blob"] == q["pinned_engine"]["source_files"]["src/flash/nor/stm32l4x.c"], "SRAM driver lock")

def supplemental_negative_checks(q):
    review = q["source_review"]["supplemental_manufacturer_review"]
    maps = review["pin_gap_review"]
    c071 = next(m for m in maps if m["batch"] == "C0-B4")
    c09 = next(m for m in maps if m["batch"] == "C0-B5")
    for obj, key, bad in (
        (c071, "swd_supply_domain", "VDD"),
        (c09, "status", "QUALIFIED"),
        (review["datasheet_observations"][0], "byte_revision_attested", True),
        (q["source_review"]["sram"], "status", "QUALIFIED"),
    ):
        old = obj[key]
        obj[key] = bad
        try:
            try:
                validate_supplemental_review(q)
            except AssertionError:
                pass
            else:
                raise AssertionError("negative supplemental control accepted: " + key)
        finally:
            obj[key] = old

def validate_bounded_disposition(q, evidence):
    by_path = {p["path"]: p for p in evidence["pin_observations"]}
    maps = {k: m for m in q["source_review"]["supplemental_manufacturer_review"]["pin_gap_review"] for k in m["exact_icpns"]}
    counts = dict.fromkeys(("retained_l1", "promoted_l2", "promoted_l3", "xml_matched",
        "visual_map_no_known_capacity_conflict", "visual_map_capacity_conflict", "xml_temperature_matches",
        "xml_temperature_discrepancy", "xml_temperature_absent", "xml_voltage_present", "xml_voltage_absent",
        "vddio2_observed", "sram_rev_a_potential"), 0)
    require(q["source_review"]["status"] == "REVIEWED_BLOCKED_NOT_L2", "bounded review authority")
    def positions(rows):
        return sorted({r["position"] for r in rows})
    for r in q["records"]:
        b = r["bounded_review"]
        key = r["icpn"]
        pin = by_path[r["pin_xml_candidates"][0]["path"]] if r["pin_xml_candidates"] else None
        m = maps.get(key)
        require((pin is None) != (m is None), "exact mapping source")
        grade = [int(v) for v in re.fullmatch(r"(-?\d+) to (-?\d+) C", r["temperature_grade"]).groups()]
        temps = pin["temperature_xml"] if pin else []
        volts = pin["voltage_xml"] if pin else []
        ts = "ABSENT" if not temps else "MATCH" if any([float(t["Min"]), float(t["Max"])] == grade for t in temps) else "DISCREPANCY"
        if pin:
            status = "XML_OBSERVED"
            ref = pin["path"]
            pp = {"SWDIO": positions(x for x in pin["pin_records"] if "DEBUG_SWDIO" in x["signals"]),
                  "SWCLK": positions(x for x in pin["pin_records"] if "DEBUG_SWCLK" in x["signals"]),
                  "NRST": positions(pin["roles"]["reset"]), "BOOT": positions(pin["roles"]["boot"])}
            power = [{"name": x["name"], "position": x["position"]} for x in pin["roles"]["power"]]
        else:
            status = "VISUAL_MAP_NO_KNOWN_CAPACITY_CONFLICT" if m["status"] == "VISUAL_PACKAGE_MAP_REVIEWED_EXACT_CODES_LISTED" else "VISUAL_MAP_CAPACITY_CONFLICT"
            ref = m["id"]
            mp = m["programming_pin_positions"]
            pp = {"SWDIO": [mp["SWDIO"]], "SWCLK": [mp["SWCLK_BOOT0"]],
                  "NRST": [mp["NRST"]], "BOOT": [mp["SWCLK_BOOT0"]]}
            power = [{"name": k, "position": v} for k, v in mp.items() if k in ("VDD_VDDA", "VSS_VSSA", "VDDIO2", "VSS", "VREF_PLUS")]
        io2 = any(x["name"] == "VDDIO2" for x in power)
        sram = r["batch"] in ("C0-B1", "C0-B2")
        reasons = ["PINNED_ENGINE_CFGBSY_MISMATCH", "PROGRAMMING_ELECTRICAL_PROFILE_INCOMPLETE",
                   "DOCUMENT_CONTENT_APPLICABILITY_NOT_FULLY_REVIEWED", "ERRATA_OPERATION_REVIEW_INCOMPLETE"]
        if status == "VISUAL_MAP_CAPACITY_CONFLICT":
            reasons.append("MANUFACTURER_CAPACITY_CONFLICT")
        if ts == "DISCREPANCY":
            reasons.append("XML_TEMPERATURE_GRADE_DISCREPANCY")
        if sram:
            reasons.append("REV_A_SRAM_WORKAROUND_NOT_QUALIFIED")
        if io2:
            reasons.append("VDDIO2_DOMAIN_REQUIRES_EXACT_PACKAGE_REVIEW")
        require(b == {"pin_evidence": status, "pin_evidence_ref": ref, "programming_positions": pp,
                      "observed_supply_positions": power, "temperature_grade_c": grade,
                      "xml_temperature_status": ts, "xml_voltage_present": bool(volts),
                      "vddio2_observed": io2, "swd_supply_domain": (m or {}).get("swd_supply_domain", "NOT_ATTESTED_PER_EXACT_PACKAGE"),
                      "electrical_profile_status": "INCOMPLETE_NOT_EXECUTABLE", "blockers": reasons,
                      "disposition": "RETAIN_L1"}, "bounded disposition drift: " + key)
        counts["retained_l1"] += 1
        counts[{"XML_OBSERVED": "xml_matched", "VISUAL_MAP_NO_KNOWN_CAPACITY_CONFLICT": "visual_map_no_known_capacity_conflict", "VISUAL_MAP_CAPACITY_CONFLICT": "visual_map_capacity_conflict"}[status]] += 1
        counts["xml_temperature_" + {"MATCH": "matches", "DISCREPANCY": "discrepancy", "ABSENT": "absent"}[ts]] += 1
        counts["xml_voltage_present" if volts else "xml_voltage_absent"] += 1
        counts["vddio2_observed"] += io2
        counts["sram_rev_a_potential"] += sram
    d = q["source_review"]["bounded_disposition"]
    require(d["source_evidence_blob"] == OBSERVATIONS_BLOB and d["counts"] == counts, "bounded disposition totals")
    require(counts["retained_l1"] == 226 and counts["promoted_l2"] == counts["promoted_l3"] == 0, "no promotion")
    return counts

def bounded_negative_checks(q, evidence):
    b = q["records"][0]["bounded_review"]
    for key, bad in (("disposition", "PROMOTE_L2"), ("xml_temperature_status", "DISCREPANCY"),
                     ("electrical_profile_status", "QUALIFIED"), ("blockers", [])):
        old = b[key]
        b[key] = bad
        try:
            try:
                validate_bounded_disposition(q, evidence)
            except AssertionError:
                pass
            else:
                raise AssertionError("negative bounded control accepted: " + key)
        finally:
            b[key] = old

def validate_algorithm_requirements(q):
    a = q["source_review"]["algorithm_candidate"]
    require(a["status"] == "SPECIFICATION_DRAFT_NOT_EXECUTABLE", "algorithm non-executable")
    require(a["acceptance_status"] == "REQUIREMENTS_ONLY_NOT_RUN", "no fabricated acceptance")
    g = a["geometry"]
    require(g == {"start": "0x08000000", "page_bytes": 2048, "program_unit_bytes": 8,
                  "bank_count": 1, "allowed_sizes_kib": [16, 32, 64, 128, 256],
                  "require_exact_size_register": True, "allow_size_fallback": False,
                  "allow_bank_size_override": False}, "exact geometry policy")
    for r in q["records"]:
        rg = r["geometry_candidate"]
        require(rg["page_size_bytes"] == g["page_bytes"] and rg["program_unit_bytes"] == g["program_unit_bytes"]
                and int(r["flash_size"].split()[0]) in g["allowed_sizes_kib"], "algorithm geometry compatibility")
    gaps = a["implementation_gaps"]
    require([(x["id"], x["scope"], x["severity"]) for x in gaps] ==
            [("C0-ALG-01", 226, "BLOCKING"), ("C0-ALG-02", 226, "BLOCKING"),
             ("C0-ALG-03", 226, "BLOCKING"), ("C0-ALG-04", 226, "BLOCKING"),
             ("C0-ALG-05", 66, "BLOCKING_REVISION_DEPENDENT")], "algorithm blockers")
    require(len(a["acceptance_cases"]) == 8 and all(a[k] for k in ("probe", "erase", "program", "verify", "recovery")), "requirements scope")
    require(any("EOPIE" in t and "ERRIE" in t for t in a["program"]), "completion flag policy")
    require(any("CFGBSY" in t and "BSY1" in t and "cleanup" in t for t in a["recovery"]), "cleanup invariant")
    c = q["source_review"]["closeout"]
    require(c["status"] == "BOUNDED_REVIEW_COMPLETE_L2_BLOCKED_PREFLIGHT_PENDING" and
            c["reviewed_exact_icpns"] == c["retained_l1"] == 226 and c["promoted_l2"] == c["promoted_l3"] == 0
            and c["engine_change_authorized"] is False and c["production_catalog_changed"] is False
            and c["gate2_claim"].startswith("NOT_READY"), "bounded closeout")

def algorithm_negative_checks(q):
    a = q["source_review"]["algorithm_candidate"]
    for obj, key, bad in (
        (a["geometry"], "allow_size_fallback", True),
        (a["geometry"], "allow_bank_size_override", True),
        (a, "acceptance_status", "PASS"),
        (q["source_review"]["closeout"], "promoted_l2", 226),
    ):
        old = obj[key]
        obj[key] = bad
        try:
            try:
                validate_algorithm_requirements(q)
            except AssertionError:
                pass
            else:
                raise AssertionError("negative algorithm control accepted: " + key)
        finally:
            obj[key] = old

def validate_electrical_domain_review(q):
    review = q["source_review"]["electrical_domain_review"]
    require(review["status"] == "DOCUMENT_SCOPE_REVIEWED_NOT_EXECUTABLE", "electrical review authority")
    require([(s["document"], s["visual_pages"]) for s in review["sources"]] ==
            [("DS13866 Rev5", [37]), ("DS13867 Rev4", [42]), ("DS14693 Rev2", [16, 38, 40, 41])], "visual source scope")
    require(all(s["byte_revision_attested"] is False for s in review["sources"]), "byte custody boundary")
    grades = {"3": [-40, 125], "6": [-40, 85], "7": [-40, 105]}
    cond = review["general_conditions_b1_b2"]
    require(cond["temperature_suffix_ambient_c"] == grades and cond["vdd_v"] == [2, 3.6]
            and cond["vdd_fall_time_us_per_v_min"] == 10 and cond["por_delay_us_max"] == 500, "general conditions")
    expected_temp = []
    expected_rails = []
    matrix = {"WLCSP/19": ["C2", "A2", None], "TSSOP/20": ["18", "19", "15"],
              "UFQFPN/28": ["20", "21", "17"], "LQFP/32": ["24", "25", "20"],
              "UFQFPN/32": ["24", "25", "20"], "LQFP/48": ["35", "36", "31"],
              "UFQFPN/48": ["35", "36", "31"], "LQFP/64": ["45", "46", "41"],
              "UFBGA/64": ["D7", "C7", "D8"]}
    rule = review["c071_supply_rule"]
    require(rule["package_pin_matrix"] == matrix and rule["pad_type"] == "FT_sa"
            and rule["external_vddio2_v"] == [1.65, 3.6] and rule["main_vdd_v"] == [2, 3.6], "C071 source rule")
    require("must not be applied without valid VDD" in rule["sequencing"], "rail sequence invariant")
    for r in q["records"]:
        b = r["bounded_review"]
        if r["batch"] in ("C0-B1", "C0-B2"):
            code = r["icpn"][:len(r["icpn"]) - len(r["option_suffix"])][-1]
            require(grades[code] == b["temperature_grade_c"], "exact grade")
            expected_temp.append({"icpn": r["icpn"], "grade_digit": code, "ambient_c": grades[code],
                "raw_xml_status": b["xml_temperature_status"],
                "disposition": "DATASHEET_GRADE_CONFIRMED_NOT_PROGRAMMING_TEMPERATURE_APPROVAL"})
        if r["batch"] == "C0-B4":
            dio, clk, io2 = matrix[r["package"] + "/" + str(r["pin_count"])]
            require(b["programming_positions"]["SWDIO"] == [dio] and b["programming_positions"]["SWCLK"] == [clk], "exact SWD pins")
            ext = b["vddio2_observed"]
            require(ext == ("N" in r["option_suffix"]), "exact rail suffix")
            pins = [p["position"] for p in b["observed_supply_positions"] if p["name"] == "VDDIO2"]
            require(pins == ([io2] if ext else []), "exact supply pin")
            expected_rails.append({"icpn": r["icpn"], "swdio": dio, "swclk": clk, "pad_supply": "VDDIO2",
                "rail_binding": "EXTERNAL_VDDIO2" if ext else "INTERNAL_TO_VDD_VDDA",
                "external_rail_pin": io2 if ext else None, "voltage_range_v": [1.65, 3.6] if ext else [2, 3.6],
                "capacity_conflict": b["pin_evidence"] == "VISUAL_MAP_CAPACITY_CONFLICT",
                "disposition": "DATASHEET_DOMAIN_REVIEWED_NOT_SOCKET_OR_PROGRAMMING_APPROVAL"})
    require(review["temperature_rows"] == expected_temp and review["c071_domain_rows"] == expected_rails, "electrical exact projection")
    counts = {"temperature_grade_confirmed": len(expected_temp),
              "raw_xml_discrepancy_explained": sum(r["raw_xml_status"] == "DISCREPANCY" for r in expected_temp),
              "c071_domain_reviewed": len(expected_rails),
              "c071_external_vddio2": sum(r["rail_binding"] == "EXTERNAL_VDDIO2" for r in expected_rails),
              "c071_internal_vddio2": sum(r["rail_binding"] == "INTERNAL_TO_VDD_VDDA" for r in expected_rails),
              "c071_capacity_conflict_retained": sum(r["capacity_conflict"] for r in expected_rails)}
    require(counts == review["counts"] == {"temperature_grade_confirmed": 66, "raw_xml_discrepancy_explained": 28,
            "c071_domain_reviewed": 63, "c071_external_vddio2": 19, "c071_internal_vddio2": 44,
            "c071_capacity_conflict_retained": 1}, "electrical review totals")
    return counts

def electrical_negative_checks(q):
    e = q["source_review"]["electrical_domain_review"]
    rail = next(r for r in e["c071_domain_rows"] if r["rail_binding"] == "EXTERNAL_VDDIO2")
    for obj, key, bad in ((rail, "rail_binding", "INTERNAL_TO_VDD_VDDA"),
                         (e["temperature_rows"][0], "ambient_c", [0, 100]),
                         (e["sources"][0], "byte_revision_attested", True),
                         (e, "status", "QUALIFIED")):
        old = obj[key]
        obj[key] = bad
        try:
            try:
                validate_electrical_domain_review(q)
            except AssertionError:
                pass
            else:
                raise AssertionError("negative electrical control accepted: " + key)
        finally:
            obj[key] = old

def validate_errata_route_screen(q):
    screen = q["source_review"]["errata_route_screen"]
    require(screen["status"] == "TABLE3_VISUAL_SCREEN_COMPLETE_OPERATION_NOT_QUALIFIED", "errata authority")
    rows = screen["cohorts"]
    require([r["batch"] for r in rows] == ["C0-B" + str(i) for i in range(1, 6)], "errata cohorts")
    require([r["exact_count"] for r in rows] == list(COUNTS), "errata exact counts")
    require([r["visual_pages"] for r in rows] == [[2, 3], [2, 3], [2], [2], [2]], "errata summary pages")
    require([r["system_sections"] for r in rows] == [
        ["2.2." + str(i) for i in range(1, 6)], ["2.2." + str(i) for i in range(1, 9)],
        ["2.2.1"], ["2.2.1"], ["2.2.1"]], "system limitation coverage")
    for r in rows:
        cls = q["classes"][r["batch"]]
        doc = next(d for d in q["official_documents"] if d["document"] == cls["errata"])
        require(r["document"] == cls["errata"] and r["revision"] == cls["rev"] and r["rev_ids"] == cls["revs"] and r["url"] == doc["url"], "errata identity")
        require(r["flash_specific_entry_listed"] is False and r["byte_revision_attested"] is False and r["operation_qualification"] == "NOT_RUN", "errata non-claim")
        require(r["sram_first_access_erratum_listed"] == (r["batch"] in ("C0-B1", "C0-B2")), "SRAM scope")
    require(screen["counts"] == {"reviewed_exact_icpns": 226, "summary_tables": 5, "rev_a_sram_potential": 66,
            "other_cohorts_without_listed_first_sram_erratum": 160}, "errata totals")
    require(all(r["qualification_state"] == "REVIEWED_RETAIN_L1_BLOCKED" for r in q["records"]), "no false promotion")

def errata_route_negative_checks(q):
    screen = q["source_review"]["errata_route_screen"]
    for obj, key, bad in ((screen["cohorts"][2], "sram_first_access_erratum_listed", True),
                         (screen["cohorts"][0], "operation_qualification", "PASS"),
                         (screen["cohorts"][4], "byte_revision_attested", True)):
        old = obj[key]
        obj[key] = bad
        try:
            try:
                validate_errata_route_screen(q)
            except AssertionError:
                pass
            else:
                raise AssertionError("negative errata control accepted: " + key)
        finally:
            obj[key] = old

def validate_pdf_revision_receipts(q, evidence):
    sealed = q["source_review"]["pdf_revision_receipts"]
    require(sealed["status"] == "HOSTED_CI_BYTES_AND_COVER_REVISION_MATCH", "PDF receipt authority")
    require((sealed["source_head"], sealed["source_run_id"], sealed["source_job_id"], sealed["historical_receipt_blob"]) ==
            ("a1887ea7606676a3b805807342dde9f9b2b9f897", 47505116426, 145627527232, OBSERVATIONS_BLOB), "PDF receipt provenance")
    expected_ds = [("DS13866", 5), ("DS13867", 4), ("DS14721", 2), ("DS14693", 2), ("DS14720", 3)]
    expected = [(d["url"], d["document"], d["revision"]) for d in q["official_documents"] if d["document"] != "Datasheet"]
    expected += [(d["url"], doc, rev) for d, (doc, rev) in zip(
        [d for d in q["official_documents"] if d["document"] == "Datasheet"], expected_ds)]
    prior = {r["url"]: r for r in evidence["pdf_receipts"]}
    rows = sealed["rows"]
    require(len(rows) == len(expected) == len(prior) == 11, "PDF count")
    require(len({r["url"] for r in rows}) == 11, "unique PDF URL")
    for row, (url, doc, rev) in zip(rows, expected):
        require(row["url"] == row["final_url"] == url and row["expected_document"] == doc
                and row["expected_revision"] == rev, "PDF document identity")
        require(row["cover_document_revision_pairs"] == [[doc, rev]] and row["cover_match"] is True, "cover revision")
        require(row["status"] == "HISTORICAL_BYTES_AND_COVER_REVISION_MATCH"
                and row["historical_sha256_match"] is True, "byte match status")
        require(row["sha256"] == prior[url]["sha256"] and row["bytes"] == prior[url]["bytes"]
                and re.fullmatch(r"[0-9a-f]{64}", row["cover_text_sha256"]), "byte and cover receipt integrity")
    require(sealed["counts"] == {"documents": 11, "hash_matches": 11, "cover_revision_matches": 11}, "PDF totals")

def pdf_revision_negative_checks(q, evidence):
    sealed = q["source_review"]["pdf_revision_receipts"]
    row = sealed["rows"][0]
    for obj, key, bad in ((row, "cover_document_revision_pairs", [["RM0490", 5]]),
                         (row, "sha256", "0" * 64),
                         (row, "bytes", row["bytes"] + 1),
                         (sealed, "source_job_id", 0)):
        old = obj[key]
        obj[key] = bad
        try:
            try:
                validate_pdf_revision_receipts(q, evidence)
            except AssertionError:
                pass
            else:
                raise AssertionError("negative PDF revision control accepted: " + key)
        finally:
            obj[key] = old

if __name__ == "__main__":
    q = json.loads(PACKET.read_text())
    validate(q)
    validate_source_review(q)
    source_review_negative_checks(q)
    validate_algorithm_requirements(q)
    algorithm_negative_checks(q)
    validate_errata_route_screen(q)
    errata_route_negative_checks(q)
    print("STM32C0_ERRATA_ROUTE_SCREEN_PASS: 5 tables, 226 identities; operation NOT_RUN; 3 negative controls")
    print("STM32C0_ELECTRICAL_DOMAIN_REVIEW_PASS: " + json.dumps(validate_electrical_domain_review(q), sort_keys=True))
    electrical_negative_checks(q)
    print("STM32C0_ELECTRICAL_NEGATIVE_PASS: 4 cases")
    print("STM32C0_ALGORITHM_REQUIREMENTS_PASS: requirements only; 5 gaps, 4 negative controls; E/P/V NOT_RUN")
    validate_supplemental_review(q)
    supplemental_negative_checks(q)
    print("STM32C0_SUPPLEMENTAL_REVIEW_PASS: 6 visual mappings, 3 conflicts, 66 revision-sensitive ICPNs; 4 negative controls")
    print("STM32C0_SOURCE_REVIEW_PASS: 226 blocked; static counterexample and 3 negative controls")
    raw = OBSERVATIONS.read_bytes()
    require(blob(raw) == OBSERVATIONS_BLOB, "sealed CI observation blob changed")
    evidence = json.loads(raw)
    validate_pdf_revision_receipts(q, evidence)
    pdf_revision_negative_checks(q, evidence)
    print("STM32C0_PDF_REVISION_REPLAY_PASS: 11 byte and cover revision receipts; 4 negative controls")
    print("STM32C0_OFFLINE_REPLAY_PASS: " + json.dumps(replay(q, evidence), sort_keys=True))
    negative_checks(q, evidence)
    print("STM32C0_BOUNDED_DISPOSITION_PASS: " + json.dumps(validate_bounded_disposition(q, evidence), sort_keys=True))
    bounded_negative_checks(q, evidence)
    print("STM32C0_BOUNDED_NEGATIVE_PASS: 4 cases")
    print("STM32C0_NEGATIVE_CONTROLS_PASS: 5 cases")
