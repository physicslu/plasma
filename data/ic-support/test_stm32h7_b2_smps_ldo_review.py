#!/usr/bin/env python3
"""Replay H7-B2 exact candidate screening; no L2 admission or execution."""
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
p = json.loads((ROOT / "data/ic-support/research/stm32h7-b2-smps-ldo-review-v1.json").read_text())
raw = (ROOT / p["baseline"]["audit_path"]).read_bytes()
assert hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest() == p["baseline"]["audit_git_blob"]
old = json.loads(raw)
rows = old["native_single_bank_package_electrical_review"]["rows"]
listed = set(old["native_single_bank_electrical_review"]["errata"]["listed_exact_icpns"])
expected = {x["icpn"]: x for x in rows if x["positions"]["VDDSMPS"] and x["positions"]["VDDLDO"] and x["icpn"] in listed}
assert len(expected) == len(p["candidates"]) == 34
assert {x["icpn"] for x in p["candidates"]} == set(expected)
assert not set(expected) & {x["icpn"] for x in old["normal_operation_qualification_20261209"]["records"]}
assert old["normal_operation_qualification_20261209"]["promoted_l2"] == p["baseline"]["existing_l2"] == 17
assert p["baseline"]["existing_l1"] == 188
for x in p["candidates"]:
    y = expected[x["icpn"]]
    assert (x["series"], x["package"], x["xml_git_blob"], x["smps_pin_positions"]) == (y["series"], y["package"], y["xml_git_blob"], y["positions"])
    assert all(x["smps_pin_positions"][n] for n in ("VDDSMPS", "VLXSMPS", "VFBSMPS", "VSSSMPS", "VDDLDO", "VCAP"))
    assert x["state"] == "SUPPORTED_SOURCE_ONLY"
assert p["promoted_l2"] == 34 and p["retained_candidates_l1"] == 0
assert p["runtime_execution_authorized"] is False and p["physical_programming"] == "NOT_RUN"
assert {d["id"] for d in p["documents"]} == {"DS13311", "DS13312", "DS13315", "AN5419", "RM0468", "ES0491"}
print("H7_B2_SCREENING_PASS exact=34 existing_l2=17 proposed_l2=34")

# Seal actual hosted PDF receipts; preserve original #1662 document locks.
receipt = p["document_receipt"]
assert receipt == {"head": "ebcc873b1597d47508973b423672751648a72807", "run_id": 48467051909, "job_id": 148881624510}
prior = {d["document"]: d for d in old["early_ldo_cohort"]["verified_document_lock"]["receipts"]}
for d in p["documents"]:
    assert d["status"] == "BYTE_AND_COVER_REVISION_OBSERVED"
    assert len(bytes.fromhex(d["observed_sha256"])) == 32 and d["byte_length"] > 0
    assert d["url"] == d["final_url"] and d["url"].startswith("https://www.st.com/")
    if d["id"] in prior:
        assert d["observed_sha256"] == d["prior_sha256"] == prior[d["id"]]["sha256"]
        assert d["revision"] == prior[d["id"]]["expected_revision"]
    else:
        assert d["id"] in ("DS13311", "DS13312") and d["prior_sha256"] is None
print("H7_B2_DOCUMENT_LOCK_PASS 6/6; 4 prior hashes match")

# Replay nine actual manufacturer pin-table fields against each locked XML row.
c = p["power_pin_crosscheck"]
assert c["receipt"] == {"head": "29380b2e5e2c24577a1f0f91e30507176e94b687", "run_id": 48469202740, "job_id": 148888843676}
assert c["matched_exact"] == 34 and len(c["groups"]) == 17
assert len(c["fields"]) == 9
covered = set()
for group, g in c["groups"].items():
    n = c["document_column_counts"][g["document"]]
    i = g["column_zero_based"]
    assert 0 <= i < n
    for k in c["fields"]:
        observed = sorted({r["cells"][i] for r in c["source_rows"] if r["document"] == g["document"] and r["cells"][n] == k and r["cells"][i] != "-"})
        assert observed == g["positions"][k]
    for icpn in g["exact_icpns"]:
        assert icpn not in covered
        covered.add(icpn)
        row = expected[icpn]
        assert group == row["series"] + " " + row["package"]
        assert g["positions"] == {k: sorted(row["positions"][k]) for k in c["fields"]}
assert covered == set(expected)
print("H7_B2_POWER_PIN_CROSSCHECK_PASS exact=34 groups=17 fields=9")

# Full critical programming/power mapping from actual locked manufacturer rows.
c = p["full_pin_crosscheck"]
assert c["receipt"] == {"head": "1e36a5c6ae7a73f8139248ea4a5eb95bd4861c01", "run_id": 48473366826, "job_id": 148902856925}
assert c["matched_exact"] == 34 and len(c["groups"]) == 17 and len(c["fields"]) == 20
covered = set()
for group, g in c["groups"].items():
    n = c["document_column_counts"][g["document"]]
    i = g["column_zero_based"]
    assert 0 <= i < n
    for k in c["fields"]:
        observed = sorted({r["cells"][i] for r in c["source_rows"] if r["document"] == g["document"] and r["cells"][n] == k and r["cells"][i] != "-"})
        assert observed == g["positions"][k]
    for icpn in g["exact_icpns"]:
        assert icpn not in covered
        covered.add(icpn)
        row = expected[icpn]
        assert group == row["series"] + " " + row["package"]
        assert g["positions"] == {k: sorted(pin["position"] for pin in row["critical_pins"] if pin["name"] == k or pin["name"].startswith(k + "(")) for k in c["fields"]}
assert covered == set(expected)
print("H7_B2_FULL_PIN_CROSSCHECK_PASS exact=34 groups=17 fields=20")

# Explicit bounded source-only disposition; not execution or hardware evidence.
q = p["normal_operation_qualification"]
prior = old["normal_operation_qualification_20261209"]
assert q["status"] == "REVIEWED_SOURCE_ONLY_PARTIAL"
assert q["provider"] == prior["provider"] and q["normal_path"] == prior["normal_path"]
assert q["electrical"] == prior["electrical"] and q["operations"] == prior["operations"]
assert q["blocked_operations"] == prior["blocked_operations"]
assert q["prior_audit_blob"] == p["baseline"]["audit_git_blob"]
assert q["existing_l2"] == 17 and q["promoted_l2"] == 34 and q["retained_l1"] == 154 and q["promoted_l3"] == 0
assert q["physical_programming"] == "NOT_RUN" and q["runtime_execution_authorized"] is False
assert q["reviewed_exact_keys"] == [["STMicroelectronics", e["icpn"]] for e in q["records"]]
assert len(q["records"]) == 34 and {e["icpn"] for e in q["records"]} == set(expected)
assert q["route_evidence"]["operations_executed"] == [] and not q["route_evidence"]["physical_programming_qualified"]
assert q["datasheet_review"]["sector_erase_x64_max_s"] is None
assert q["datasheet_review"]["word_program_max_us"] == 200
geom = {x["id"]: x for x in old["early_ldo_cohort"]["profile_candidate"]["profiles"]}
for e in q["records"]:
    row = expected[e["icpn"]]
    assert e["group"] == row["series"] + " " + row["package"]
    assert e["icpn"] in c["groups"][e["group"]]["exact_icpns"]
    assert e["pin_xml_blob"] == row["xml_git_blob"] and e["rev_ids"] == ["0x1000", "0x1001"]
    assert geom[e["geometry_id"]]["flash_kib"] == e["flash_kib"] == (128 if e["series"] == "STM32H730" else 1024)
    assert not e["runtime_execution_authorized"] and not e["physical_programming_qualified"]
    assert e["state"] == "SUPPORTED_SOURCE_ONLY"
print("H7_B2_SOURCE_ONLY_DISPOSITION_PASS proposed=34 retained_family_l1=154 prior_l2=17")
