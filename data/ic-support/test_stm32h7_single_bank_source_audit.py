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
