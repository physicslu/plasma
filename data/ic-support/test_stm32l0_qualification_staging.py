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
    require(q["status"] == "inventory_locked_review_pending" and q["reviewed_exact_keys"] == [] and
            q["pending_exact_count"] == 360 and q["promoted_l2"] == q["promoted_l3"] == 0 and
            not q["operations_executed"] and q["runtime_execution_authorized"] is False and
            q["physical_programming_qualified"] is False, "no false qualification")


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
        print("STM32L0_INVENTORY_PASS: 360 exact ICPNs, 16 cohorts, 5 negative controls; zero promotions; E/P/V NOT_RUN")
