#!/usr/bin/env python3
"""Replay H7 single-bank source audit, not a hardware/driver test."""
import csv
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
q = json.loads((ROOT / "data/ic-support/research/stm32h7-single-bank-source-audit-v1.json").read_text())
raw = (ROOT / q["catalog"]["path"]).read_bytes()
assert hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest() == q["catalog"]["git_blob_sha"]
rows = list(csv.DictReader(raw.decode().splitlines()))
assert len(rows) == q["catalog"]["total"] == 205
expected = {}
for r in rows:
    s, size = r["series"], int(r["flash_size"].split()[0])
    if s.startswith(("STM32H72", "STM32H73")) or size == 128:
        expected.setdefault((s, size), set()).add(r["icpn"])
seen = set()
for g in q["cohorts"]:
    key = (g["series"], g["flash_kib"])
    assert key in expected and set(g["exact_icpns"]) == expected.pop(key)
    assert not seen.intersection(g["exact_icpns"])
    seen.update(g["exact_icpns"])
    device = "0x483" if g["series"].startswith(("STM32H72", "STM32H73")) else ("0x450" if g["series"] == "STM32H750" else "0x480")
    sector, word = (8, 16) if device == "0x480" else (128, 32)
    assert g["device_id_candidate"] == device and g["base"] == "0x08000000"
    assert g["sector_kib"] == sector and g["write_bytes"] == word
    assert g["sectors"] * sector == g["flash_kib"]
assert not expected and len(seen) == q["catalog"]["single_bank"] == 78

# Static arithmetic model of pinned driver lines 916-1001, not driver execution.
def probe_model(device, raw_kib):
    p = q["driver_classes"][device]
    n = p["max_kib"] if raw_kib is None else raw_kib
    dual = p["dual_capable"] and n != 128
    if dual:
        n //= 2
    if n == 0xffff:
        n = p["max_kib"]
    return n, dual

for case in q["source_model_cases"]:
    assert probe_model(case["id"], case["raw"]) == (case["bank_kib"], case["dual"])
# Source-only precondition, not a production guard.
def capacity_allowed(expected_kib, raw_kib):
    return raw_kib not in (None, 0, 0xffff) and raw_kib == expected_kib

for g in q["cohorts"]:
    n = g["flash_kib"]
    assert capacity_allowed(n, n)
    for bad in (None, 0, 0xffff, n + 128):
        assert not capacity_allowed(n, bad)
assert q["promoted_l2"] == q["promoted_l3"] == 0
assert q["runtime_execution_authorized"] is False
assert "NOT_VERIFIED" in q["sources"]["manual_evidence_status"]
print("H7 single-bank source audit: 78 exact ICPNs, geometry, 8 static driver cases and capacity negatives PASS; no qualification")

# Replay observed page evidence and exact applicability; not a device test.
e = q["native_single_bank_electrical_review"]
native_rows = [r for r in rows if r["series"].startswith(("STM32H72", "STM32H73"))]
assert len(native_rows) == 63
assert {d["series"] for d in e["datasheets"]} == {r["series"] for r in native_rows}
assert len(e["datasheets"]) == 5 and all(d["rendered_page_reviewed"] and d["raw_pdf_sha256"] is None for d in e["datasheets"])
ep = e["programming"]
assert (ep["parallelism_bits"], ep["voltage_min_mv"], ep["voltage_max_mv"]) == (64, 1800, 3600)
assert (ep["data_word_bits"], ep["ecc_bits"], ep["word_max_us"]) == (256, 10, 200)
assert ep["sector_erase_x64_max_ms"] is None
es = e["errata"]
listed = set(es["table1_base_devices"])
assert set(es["listed_exact_icpns"]) == {r["icpn"] for r in native_rows if r["base_device"] in listed}
assert set(es["not_listed_exact_icpns"]) == {r["icpn"] for r in native_rows if r["base_device"] not in listed}
assert len(es["listed_exact_icpns"]) == 55 and len(es["not_listed_exact_icpns"]) == 8
assert es["revision_codes"] == {"A": "0x1000", "Z": "0x1001"}
assert e["promoted_l2"] == 0 and e["reference_manual"]["rendered_page_reviewed"] is False
print("H7 native source-page replay: 63 exact rows, 55 listed / 8 unlisted; no promotion")

# Source-derived operation model only: distinguish the two programming paths.
op = q["native_single_bank_operation_review"]
a, d = op["paths"]["async_loader"], op["paths"]["direct"]
for x in (a, d):
    assert x["psize"] == (x["cr"] >> 4) & 3
    assert x["parallelism_bits"] == 8 << x["psize"]
    assert x["word_bytes"] == 32 and x["polls_qw"]
assert a["parallelism_bits"] == 8 and d["parallelism_bits"] == 64
assert a["initial_fifo_bytes"] == 8 + 512 * 32
assert a["min_accepted_fifo_bytes"] == 8 + 512
assert a["bounded_poll_inside_loader"] is False
assert op["errata"]["rendered_summary_pages"] == [2, 3, 4, 5]
assert op["errata"]["raw_pdf_sha256"] is None
assert op["promoted_l2"] == 0 and op["runtime_execution_authorized"] is False
print("H7 source-derived operation distinctions replay PASS; no execution qualification")

# Reproduce static facts only; not a simulation of target recovery.
h = q["native_single_bank_host_recovery_review"]
inc = h["sources"]["loader_inc"]
code = bytes.fromhex(inc["bytes_hex"])
assert len(code) == inc["byte_count"] == 108
assert code[inc["pg_instruction_offset_bytes"]:][:6].hex() == inc["pg_instruction_hex"] == "4ff00207ef60"
assert inc["blob"] == "015644ffa5e2331ea40f992f1e69978b17956fe2"
host = h["host"]
assert host["fifo_timeout_sleep_only_ms"] == (host["fifo_timeout_postincrement_threshold"] + 1) * host["fifo_poll_sleep_ms"] == 5002
assert host["fifo_timeout_early_return"] and not host["fifo_timeout_calls_common_abort"] and not host["fifo_timeout_calls_wait_algorithm"]
assert host["completion_wait_ms"] == 10000 and host["forced_halt_wait_ms"] == 500
assert not host["common_abort_write_result_checked"] and not host["corrupt_rp_break_sets_error"]
assert not host["completion_timeout_restores_register_context"] and not host["timeout_clears_running_algorithm_flag"]
assert h["adapter_boundary"]["site_safe_off_is_not_target_flash_idle"]
assert not h["candidate_failure_disposition"]["automatic_replay_after_unknown_flash_outcome"]
assert h["promoted_l2"] == 0 and not h["runtime_execution_authorized"]
print("H7 host recovery and checked-in loader bytes source replay PASS; target recovery NOT_VERIFIED")

# Exact pin topology replay from the pinned existing H7 staging packet.
e = q["native_single_bank_package_electrical_review"]
packet = (ROOT / e["pin_packet"]["path"]).read_bytes()
assert hashlib.sha1(b"blob " + str(len(packet)).encode() + b"\0" + packet).hexdigest() == e["pin_packet"]["git_blob"]
staging = json.loads(packet)
src = staging["pin_source_review"]
assert src["commit"] == e["pin_packet"]["upstream_commit"]
native = {x["icpn"]: x for x in staging["entries"] if x["driver_class_candidate"] == "0x483"}
xml = {x["icpn"]: x for x in src["exact_rows"]}
assert len(e["rows"]) == len(native) == len({x["icpn"] for x in e["rows"]}) == 63
assert {x["icpn"] for x in e["rows"]} == set(native)
groups = {}
for x in e["rows"]:
    m = xml[x["icpn"]]
    assert len(m["paths"]) == 1 and x["xml_path"] == m["paths"][0]["path"]
    s = src["receipts"][x["xml_path"]]
    assert x["xml_git_blob"] == s["git_blob_sha1"] == m["paths"][0]["git_blob_sha1"]
    assert x["series"] == native[x["icpn"]]["series"] and x["package"] == s["package"]
    pos = {n: [p["position"] for p in s["critical_pins"] if p["name"] == n or p["name"].startswith(n + "_")] for n in e["signature_fields"]}
    assert x["positions"] == pos
    assert x["critical_pins"] == [{k: p[k] for k in ("name", "position", "type")} for p in s["critical_pins"]]
    sig = "/".join(str(len(pos[n])) for n in e["signature_fields"])
    assert x["signature"] == sig
    groups.setdefault(x["series"] + " " + x["package"] + " " + sig, []).append(x["icpn"])
    assert x["disposition"] == "PIN_TOPOLOGY_SCREENED_NOT_ELECTRICALLY_QUALIFIED"
assert groups == e["groups"] and len(groups) == 31
smps = [x for x in e["rows"] if x["positions"]["VDDSMPS"]]
assert len(smps) == e["summary"]["smps_pins"] == 46
assert 63 - len(smps) == e["summary"]["no_smps_pins"] == 17
assert sum(not x["positions"]["VDDLDO"] for x in smps) == e["summary"]["smps_without_exposed_vddldo"] == 5
assert sum(not x["positions"]["PDR_ON"] for x in e["rows"]) == e["summary"]["pdr_on_not_exposed"]
assert e["application_note"]["raw_pdf_sha256"] is None
assert e["promoted_l2"] == 0 and not e["runtime_execution_authorized"]
print("H7 63 exact package topology replay PASS; electrical qualification NOT_VERIFIED")

# Cross-check the first LDO cohort against manufacturer Table 7 transcription.
ldo = q["early_ldo_cohort"]
power_rows = {x["icpn"]: x for x in e["rows"] if not x["positions"]["VDDSMPS"]}
assert len(power_rows) == len(ldo["rows"]) == ldo["summary"]["matched"] == 17
assert {x["icpn"] for x in ldo["rows"]} == set(power_rows)
for x in ldo["rows"]:
    p = power_rows[x["icpn"]]
    assert x["source_xml_git_blob"] == p["xml_git_blob"] and x["package"] == p["package"]
    expected = ldo["pin_map"][x["package"]]
    actual = {n: sorted(k["position"] for k in p["critical_pins"] if k["name"] == n or k["name"].startswith((n+"(", n+"_"))) for n in expected}
    assert x["observed_pin_positions"] == actual
    assert actual == {k: sorted(v) for k,v in expected.items()}
    assert x["matched"] and not x["mismatches"] and x["errata_table_listed"]
    assert x["icpn"] in q["native_single_bank_electrical_review"]["errata"]["listed_exact_icpns"]
    assert x["status"] == "L1_RETAINED_PENDING_L2_ADMISSION"
assert len(ldo["pin_map"]) == 4
assert ldo["summary"]["pdr_internal"] == sum(not x["observed_pin_positions"]["PDR_ON"] for x in ldo["rows"]) == 5
assert ldo["promoted_l2"] == 0 and not ldo["runtime_execution_authorized"]
print("H7 early LDO exact 17 package pin cross-check replay PASS; L2 admission pending")

# Actual hosted acquisition receipts, not a completed document source lock.
raw = ldo["raw_acquisition"]
assert raw["status"] == "RAW_BYTES_OBSERVED_REVISION_PENDING"
assert raw["origin_head"] == "950f3d3c96b1e646470148998b8d79eb97935a5b"
assert (raw["run_id"], raw["job_id"]) == (47745844423, 146387329704)
assert raw["observed_bytes"] == len(raw["receipts"]) == 6 and raw["observed_cover_revision"] == 0
assert {x["document"] for x in raw["receipts"]} == {"DS13313", "DS13314", "DS13315", "AN5419", "RM0468", "ES0491"}
for x in raw["receipts"]:
    assert x["byte_length"] > 0 and len(bytes.fromhex(x["sha256"])) == 32
    assert x["url"] == x["final_url"] and x["url"].startswith("https://www.st.com/")
    assert x["status"] == "NOT_VERIFIED" and "pdftotext" in x["error"]
assert not raw["qualification"]
print("H7 six hosted raw PDF receipts retained; cover revision remains NOT_VERIFIED")

# Seal observed hosted byte/revision verification, without network in routine CI.
lock = ldo["verified_document_lock"]
assert lock["status"] == "BYTE_AND_COVER_REVISION_VERIFIED"
assert lock["origin_head"] == "59e0c6e5b6186febb507d2ace7f3956e322b7754"
assert (lock["run_id"], lock["job_id"]) == (47749450222, 146398678775)
old_receipts = {x["document"]: x for x in raw["receipts"]}
assert lock["verified"] == len(lock["receipts"]) == 6
assert {x["document"] for x in lock["receipts"]} == set(old_receipts)
for x in lock["receipts"]:
    prev = old_receipts[x["document"]]
    for k in ("sha256", "byte_length", "url", "final_url", "expected_revision"):
        assert x[k] == prev[k]
    assert x["matches_prior_bytes"] and x["status"] == "BYTE_AND_COVER_REVISION_OBSERVED"
    assert any(t.replace(" - ", " ") == f'{x["document"]} Rev {x["expected_revision"]}' for t in x["observed_cover_revision_tokens"])
assert not lock["qualification"]

# Candidate profile/geometry consistency. Not registration or target execution.
c = ldo["profile_candidate"]
geom = {p["id"]: p for p in c["profiles"]}
assert {p["flash_kib"] for p in geom.values()} == {128, 512, 1024}
assert len(c["bindings"]) == 17 and {x["icpn"] for x in c["bindings"]} == {x["icpn"] for x in ldo["rows"]}
size = {icpn: g["flash_kib"] for g in q["cohorts"] for icpn in g["exact_icpns"]}
for p in geom.values():
    assert p["base"] == 0x08000000 and p["end_exclusive"] == p["base"] + p["flash_kib"] * 1024
    assert p["sector_bytes"] == 131072 and p["program_word_bytes"] == 32
    assert len(p["sector_ranges"]) == p["sector_count"] == p["flash_kib"] // 128
    for i, s in enumerate(p["sector_ranges"]):
        assert s == {"index": i, "base": p["base"] + i * 131072, "size": 131072, "snb": i}
for b in c["bindings"]:
    assert geom[b["geometry_id"]]["flash_kib"] == size[b["icpn"]]
    assert set(b["required_document_ids"]) <= set(old_receipts)
    assert len(b["required_document_ids"]) == 4
assert c["promoted_l2"] == 0 and not c["runtime_execution_authorized"]
print("H7 six byte/revision receipts and 17 candidate geometry bindings replay PASS; no L2 registration")

# Pinned zero-work-area direct-write review: static source facts, not execution.
dw = q["native_single_bank_direct_write_review"]
assert dw["status"] == "SOURCE_REVIEW_ONLY_L1_RETAINED"
assert dw["upstream_commit"] == "5088db4c9154ca833c6d558381074b33672e127a"
assert {x for x in dw["disposition"]["exact_icpns"]} == {b["icpn"] for b in c["bindings"]}
assert len(dw["disposition"]["exact_icpns"]) == 17
assert dw["sources"]["cfg"]["git_blob"] == "9da421f271d96cf665b27faa930df3306cdd8844"
assert dw["sources"]["driver"]["git_blob"] == "c91ab51602e192016d69a1ceff018dc1db481738"
assert dw["sources"]["allocator"]["git_blob"] == "b1e28f0087ff5c94b2c77faebb7607705338777f"
assert dw["sources"]["manual"]["revision"] == 3
assert dw["sources"]["manual"]["pages"] == [163, 166, 200]
cfg = dw["candidate_configuration"]
assert cfg["work_area_size"] == cfg["dual_bank"] == cfg["dual_core"] == 0
assert cfg["program_word_bytes"] == 32 and cfg["sector_bytes"] == 131072
assert cfg["program_cr"] == (1 << 1) | (cfg["program_psize"] << 4)
assert cfg["program_parallelism_bits"] == 8 << cfg["program_psize"] == 64
assert cfg["erase_psize"] == 3 and cfg["flash_size_register"] == "0x1FF1E880"
r = dw["path_reasoning"]
assert r["positive_loader_size_bytes"] == inc["byte_count"] == 108
assert r["zero_work_area_rejects_positive_allocation"] and r["allocation_precedes_target_code_write"]
assert r["resource_unavailable_selects_direct_fallback"] and r["other_block_failure_does_not_select_fallback"]
assert r["direct_write_polls_qw_after_word"] and not r["initial_qw_read_before_first_cr_mutation_explicit"]
assert r["cleanup_lock_after_status_error_or_timeout"] and not r["cleanup_lock_requires_observed_idle"]
assert not r["physical_direct_path_observed"] and not r["installed_runtime_enforcement_observed"]
assert dw["status_bits"] == {"bsy": 0, "wbne": 1, "qw": 2}
assert dw["disposition"]["promoted_l2"] == dw["disposition"]["promoted_l3"] == 0
assert not dw["disposition"]["runtime_execution_authorized"]
print("H7 zero-work-area direct-path static replay PASS; initial idle/cleanup and execution remain unverified")

# Replay observed, SHA-identified source facts, not live Runtime admission.
# Keep this historical review independent of unrelated L4 profile changes.
boundary = q["native_single_bank_qualification_boundary_review"]
assert boundary["status"] == "L1_RETAINED_SOURCE_ONLY_BOUNDARY"
precedent = boundary["approved_precedent"]
assert precedent["blob"] == "a1ad3ed79ca41033d8a3888ec6b2c66d74e294b0"
assert precedent["work_area_override"] == "WORKAREASIZE=0"
assert precedent["exact_raw_capacity_required"] and not precedent["execution_authorized"]
adapter = boundary["adapter"]
assert adapter["blob"] == "89b0c1226b6fbe6a6dbddfd0c593bb9df60bf683"
assert not adapter["config_override_forwarded"]
assert adapter["raw_capacity_guard_xl_only"] and adapter["h7_bank_probe"] == 0
assert adapter["h7_workarea_default_bytes"] == 65536
result = boundary["decision"]
assert set(result["exact_icpns"]) == set(dw["disposition"]["exact_icpns"])
assert result["retained_l1"] == 17 and result["promoted_l2"] == result["promoted_l3"] == 0
assert result["physical_programming"] == "NOT_RUN" and not result["runtime_execution_authorized"]
print("H7 L4-precedent/ABI5 source boundary replay PASS; 17 retained L1")

# The historical audit remains immutable in meaning; the new disposition is explicit.
normal = q["normal_operation_qualification_20261209"]
assert normal["status"] == "REVIEWED_SOURCE_ONLY_PARTIAL"
assert normal["reviewed_exact_keys"] == [["STMicroelectronics", x["icpn"]] for x in normal["records"]]
assert {x["icpn"] for x in normal["records"]} == set(dw["disposition"]["exact_icpns"])
assert normal["promoted_l2"] == 17 and normal["retained_l1"] == 188 and normal["promoted_l3"] == 0
assert normal["operations"] == ["probe", "erase", "program", "read", "verify"]
assert "target_sram_loader" in normal["blocked_operations"]
assert all(x["state"] == "SUPPORTED_SOURCE_ONLY" and not x["runtime_execution_authorized"]
           and not x["physical_programming_qualified"] for x in normal["records"])
assert normal["physical_programming"] == "NOT_RUN" and not normal["runtime_execution_authorized"]
print("H7 revised source-only exact disposition replay PASS: 17 proposed L2, 188 retained L1")
