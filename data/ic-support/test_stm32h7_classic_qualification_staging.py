#!/usr/bin/env python3
"""STM32H7 Classic exact inventory and pinned noinit evidence; not qualification."""
import argparse
import copy
import csv
import hashlib
import json
import subprocess
from pathlib import Path

from unified_openocd_engine import git_blob_sha1, load_installed_engine

ROOT = Path(__file__).resolve().parents[2]
PACKET = ROOT / "data/ic-support/research/stm32h7-classic-qualification-candidates-v1.json"
CFG = "target/stm32h7x.cfg"
CFG_BLOB = "9da421f271d96cf665b27faa930df3306cdd8844"


def validate(q):
    lock = q["catalog"]
    assert lock["path"] == "data/device-catalog/research/stm32h7-classic-commercial-icpn.csv"
    raw = (ROOT / lock["path"]).read_bytes()
    manifest = json.loads((ROOT / "data/device-catalog/production/icpn-v1-manifest.json").read_text())
    source = next(x for x in manifest["sources"] if x["manufacturer"] == "STMicroelectronics" and x["family"] == "STM32H7")
    assert git_blob_sha1(raw) == lock["git_blob_sha"] == source["git_blob_sha"]
    assert hashlib.sha256(raw).hexdigest() == lock["sha256"] == source["sha256"]
    rows = list(csv.DictReader(raw.decode().splitlines()))
    entries = q["entries"]
    assert len(rows) == len(entries) == len({r["icpn"] for r in rows}) == lock["row_count"] == source["row_count"] == 205
    assert q["engine"]["source_commit"] == json.loads((ROOT / "release/plasma-openocd-engine.json").read_text())["upstream"]["commit"] == "5088db4c9154ca833c6d558381074b33672e127a"
    assert q["engine"]["cfg"] == "tcl/" + CFG and q["engine"]["cfg_blob"] == CFG_BLOB
    assert q["engine"]["driver_blob"] == "c91ab51602e192016d69a1ceff018dc1db481738"
    assert q["status"] == "initial_static_review_not_qualification"
    assert q["promoted_l2"] == q["promoted_l3"] == 0 and not q["operations_executed"] and q["runtime_execution_authorized"] is False
    counts = {}
    dual_count = gap_count = core_count = 0
    for r, e in zip(rows, entries):
        assert r["manufacturer"] == "STMicroelectronics" and r["family"] == "STM32H7" and r["openocd_target_config"] == "tcl/" + CFG
        assert (r["icpn"], r["series"], r["package"], r["pin_count"], int(r["flash_size"].split()[0])) == (e["icpn"], e["series"], e["package"], e["pin_count"], e["flash_kib"])
        series = r["series"]
        device = "0x483" if series.startswith(("STM32H72", "STM32H73")) else "0x480" if series.startswith(("STM32H7A", "STM32H7B")) else "0x450"
        kib = e["flash_kib"]
        dual = device != "0x483" and kib != 128
        core = series in ("STM32H745", "STM32H747", "STM32H755", "STM32H757")
        assert e["driver_class_candidate"] == device and e["sector_kib"] == (8 if device == "0x480" else 128) and e["write_bytes"] == (16 if device == "0x480" else 32)
        assert e["bank_bases"] == (["0x08000000", "0x08100000"] if dual else ["0x08000000"])
        assert e["bank_kib"] == ([kib // 2, kib // 2] if dual else [kib])
        assert e["dual_core_candidate"] is core and e["disposition"] == "PENDING_REVIEW_RETAIN_EXISTING_LEVEL"
        assert "RAW_SIZE_AND_OPERATION_EVIDENCE" in e["pending"]
        assert ("DUAL_BANK_ROUTE" in e["pending"]) == dual
        assert ("NONCONTIGUOUS_BANK_ADDRESS_MODEL" in e["pending"]) == (dual and kib == 1024)
        assert ("SECOND_CORE_POLICY" in e["pending"]) == core
        counts[device] = counts.get(device, 0) + 1
        dual_count += dual
        gap_count += dual and kib == 1024
        core_count += core
    assert counts == q["driver_classes"]
    assert q["summary"] == {"dual_bank_candidates": dual_count, "noncontiguous_1m_candidates": gap_count, "dual_core_candidates": core_count}

    pin = q["pin_source_review"]
    assert pin["commit"] == "45c04599e2e0a788c5ed9b6218dc5a28a36041f7" and pin["tree_complete"] is True
    assert [x["icpn"] for x in pin["exact_rows"]] == [x["icpn"] for x in entries]
    receipts = pin["receipts"]
    sm = pin["summary"]
    assert sm["single_bank_exact_count"] == sum(len(e["bank_bases"]) == 1 for e in entries) == 78
    assert sm["filename_matched_exact"] == sum(len(x["paths"]) == 1 for x in pin["exact_rows"]) == 204
    assert sm["unique_matched_files"] == len({p["path"] for x in pin["exact_rows"] for p in x["paths"]}) == 131
    assert sm["source_files_read"] == len(receipts)
    assert sm["source_files_failed"] == len(pin["fetch_errors"])
    assert sm["source_files_requested"] == len(receipts) + len(pin["fetch_errors"]) == 131
    assert sm["raw_pin_records"] == sum(x["raw_pin_records"] for x in receipts.values())
    for row, entry in zip(pin["exact_rows"], entries):
        if row["screen"] is None:
            assert row["review_status"] != "CONTENT_SCREENED_NOT_ELECTRICAL_QUALIFIED"
            continue
        assert len(row["paths"]) == 1
        link = row["paths"][0]
        receipt = receipts[link["path"]]
        assert link["git_blob_sha1"] == receipt["git_blob_sha1"]
        pins = receipt["critical_pins"]
        import re
        def has(pattern):
            return any(re.search(pattern, p["name"]) for p in pins)
        assert row["screen"] == {
            "die_matches": "DIE" + entry["driver_class_candidate"][2:] in receipt["die"],
            "commercial_flash_matches": entry["flash_kib"] in receipt["flash_kib"],
            "swdiopin": has(r"^PA13(?:\b|_)"), "swclkpin": has(r"^PA14(?:\b|_)"),
            "reset": has(r"^NRST"), "boot": has(r"BOOT0"), "vdd": has(r"^VDD$"), "vss": has(r"^VSS$"),
            "package_pin_count_matches": int(entry["pin_count"]) == receipt["distinct_positions"] if entry["pin_count"].isdigit() else None,
        }
        assert row["review_status"] == "CONTENT_SCREENED_NOT_ELECTRICAL_QUALIFIED"
    singles = {e["icpn"] for e in entries if len(e["bank_bases"]) == 1}
    def screen_summary(rows):
        xs = [x["screen"] for x in rows if x["screen"] is not None]
        return {"exact_count": len(rows), "content_screened_exact": len(xs),
                "die_match": sum(x["die_matches"] for x in xs), "flash_match": sum(x["commercial_flash_matches"] for x in xs),
                "swd_pair": sum(x["swdiopin"] and x["swclkpin"] for x in xs),
                "reset_boot_power_ground": sum(x["reset"] and x["boot"] and x["vdd"] and x["vss"] for x in xs),
                "pin_count_match": sum(x["package_pin_count_matches"] is True for x in xs)}
    assert sm["all"] == screen_summary(pin["exact_rows"])
    assert sm["single_bank"] == screen_summary([x for x in pin["exact_rows"] if x["icpn"] in singles])
    assert sm["dual_bank"] == screen_summary([x for x in pin["exact_rows"] if x["icpn"] not in singles])
    assert q["errata_source_review"]["status"] == "official_rendered_content_review_not_byte_lock"
    assert q["errata_source_review"]["driver_revision_table"]["0x480"] == ["0x1000"]
    assert q["operation_source_review"]["status"] == "PARTIAL_STATIC_REVIEW_NO_OPERATION_QUALIFICATION"


def negative_controls(q):
    for change in (
        lambda x: x["entries"].pop(),
        lambda x: x["entries"][0].update(icpn="BOGUS"),
        lambda x: x["entries"][0].update(bank_kib=[2048]),
        lambda x: x.update(promoted_l2=1),
        lambda x: x.update(runtime_execution_authorized=True),
    ):
        candidate = copy.deepcopy(q)
        change(candidate)
        try:
            validate(candidate)
        except AssertionError:
            continue
        raise AssertionError("negative control accepted")


def noinit(root):
    engine = load_installed_engine(root)
    cfg = engine["scripts_root"] / CFG
    assert git_blob_sha1(cfg.read_bytes()) == CFG_BLOB
    base = [str(engine["binary"]), "-s", str(engine["scripts_root"]), "-c", "noinit",
            "-c", "adapter driver remote_bitbang", "-c", "transport select swd",
            "-c", "remote_bitbang port 0", "-c", "remote_bitbang host /nonexistent/plasma-h7-no-adapter"]
    evidence = []
    for dual_bank, dual_core, expected in ((0, 0, 1), (1, 0, 2), (1, 1, 4)):
        argv = base + ["-c", f"set DUAL_BANK {dual_bank}", "-c", f"set DUAL_CORE {dual_core}", "-f", CFG,
                       "-c", "echo PLASMA_H7_BANK_COUNT=[llength [flash list]]",
                       "-c", "echo PLASMA_H7_TARGETS=[target names]", "-c", "shutdown"]
        result = subprocess.run(argv, text=True, capture_output=True, timeout=20)
        output = result.stdout + result.stderr
        assert result.returncode == 0 and f"PLASMA_H7_BANK_COUNT={expected}" in output and "stm32h7x.cpu0" in output and ("stm32h7x.cpu1" in output) == bool(dual_core), output[-1500:]
        evidence.append({"dual_bank": dual_bank, "dual_core": dual_core, "declared_banks": expected})
    return {"result": "PASS", "scope": "config_only_noinit", "engine_id": engine["engine_id"], "routes": evidence, "operations_executed": [], "physical_programming_qualified": False}


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--engine-root", type=Path)
    p.add_argument("--output", type=Path)
    args = p.parse_args()
    q = json.loads(PACKET.read_text())
    validate(q)
    negative_controls(q)
    print("STM32H7 exact inventory and five negative controls PASS")
    if args.engine_root:
        result = noinit(args.engine_root)
        print(json.dumps(result))
        if args.output:
            args.output.write_text(json.dumps(result, indent=2) + "\n")


if __name__ == "__main__":
    main()
