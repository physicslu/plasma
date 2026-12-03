#!/usr/bin/env python3
"""Pinned Unified Engine STM32F2 noinit acceptance; never Flash PASS or HIL."""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from unified_openocd_engine import git_blob_sha1, load_installed_engine  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
LOCK = ROOT / "release/openocd-qualification/plasma-openocd-stm32f2-5088-source-lock-v1.json"
CFG_BLOB = "09625bf3e113334b303776cc8b575ee54d4fac0a"


def run(engine_root: Path) -> dict[str, object]:
    engine = load_installed_engine(engine_root)
    cfg = engine["scripts_root"] / "target/stm32f2x.cfg"
    lock = json.loads(LOCK.read_text(encoding="utf-8"))
    cfg_hash = hashlib.sha256(cfg.read_bytes()).hexdigest()
    if (git_blob_sha1(cfg.read_bytes()) != CFG_BLOB
            or cfg_hash != lock["files"]["target_config"]["sha256"]):
        raise RuntimeError("pinned STM32F2 target CFG differs from source lock")
    binary = engine["binary"]
    base = [str(binary), "-s", str(engine["scripts_root"]), "-c", "noinit"]
    negative = subprocess.run(base + ["-c", "adapter driver dummy", "-c", "transport select swd",
                                      "-f", "target/stm32f2x.cfg",
                                      "-c", "shutdown"], text=True, capture_output=True, timeout=15)
    if negative.returncode == 0 or "transport" not in (negative.stdout + negative.stderr).lower():
        raise RuntimeError("dummy/JTAG negative transport control did not fail")
    commands = ["remote_bitbang port 0",
                "remote_bitbang host /nonexistent/plasma-f2-no-adapter",
                "set b [flash list]", "echo PLASMA_F2_COUNT=[llength $b]",
                "array set f [lindex $b 0]",
                "echo PLASMA_F2_FLASH=$f(name):$f(driver):$f(base)",
                "echo PLASMA_F2_TRANSPORT=[transport select]",
                "echo PLASMA_F2_TARGETS=[target names]", "shutdown"]
    argv = base + ["-c", "adapter driver remote_bitbang", "-c", "transport select swd",
                   "-f", "target/stm32f2x.cfg"]
    for command in commands:
        argv += ["-c", command]
    result = subprocess.run(argv, text=True, capture_output=True, timeout=15)
    output = result.stdout + result.stderr
    required = ("PLASMA_F2_COUNT=2", "PLASMA_F2_FLASH=stm32f2x.flash:stm32f2x:0x00000000",
                "PLASMA_F2_TRANSPORT=swd", "PLASMA_F2_TARGETS=stm32f2x.cpu")
    if result.returncode or any(marker not in output for marker in required):
        raise RuntimeError("pinned F2 noinit parse/bank declaration failed: " + output[-800:])
    return {"result": "PASS", "scope": "pinned_unified_engine_config_only_noinit",
            "engine_id": engine["engine_id"], "target_config_git_blob_sha1": CFG_BLOB, "target_config_sha256": cfg_hash,
            "negative_dummy_transport": "PASS", "operations_executed": [],
            "physical_programming_qualified": False}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    proof = run(args.engine_root)
    args.output.write_text(json.dumps(proof, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(proof))


if __name__ == "__main__":
    main()
