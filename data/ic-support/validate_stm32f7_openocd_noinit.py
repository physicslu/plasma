#!/usr/bin/env python3
"""Pinned Unified Engine STM32F7 noinit acceptance; never Flash PASS or HIL."""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from unified_openocd_engine import git_blob_sha1, load_installed_engine  # noqa: E402

CFG_BLOB = "345995c37f7b294911f93ca7b0df86495358579a"


def run(engine_root: Path) -> dict[str, object]:
    engine = load_installed_engine(engine_root)
    cfg = engine["scripts_root"] / "target/stm32f7x.cfg"
    cfg_hash = hashlib.sha256(cfg.read_bytes()).hexdigest()
    if git_blob_sha1(cfg.read_bytes()) != CFG_BLOB:
        raise RuntimeError("pinned STM32F7 target CFG differs from pinned upstream blob")
    binary = engine["binary"]
    base = [str(binary), "-s", str(engine["scripts_root"]), "-c", "noinit"]
    negative = subprocess.run(base + ["-c", "adapter driver dummy", "-c", "transport select swd",
                                      "-c", "set WORKAREASIZE 0x10000", "-f", "target/stm32f7x.cfg",
                                      "-c", "shutdown"], text=True, capture_output=True, timeout=15)
    if negative.returncode == 0 or "transport" not in (negative.stdout + negative.stderr).lower():
        raise RuntimeError("dummy/JTAG negative transport control did not fail")
    commands = ["remote_bitbang port 0",
                "remote_bitbang host /nonexistent/plasma-f7-no-adapter",
                "set b [flash list]", "echo PLASMA_F7_COUNT=[llength $b]",
                "array set f [lindex $b 0]",
                "echo PLASMA_F7_FLASH=$f(name):$f(driver):$f(base)",
                "echo PLASMA_F7_TRANSPORT=[transport select]",
                "echo PLASMA_F7_TARGETS=[target names]", "shutdown"]
    argv = base + ["-c", "adapter driver remote_bitbang", "-c", "transport select swd",
                   "-c", "set WORKAREASIZE 0x10000", "-f", "target/stm32f7x.cfg"]
    for command in commands:
        argv += ["-c", command]
    result = subprocess.run(argv, text=True, capture_output=True, timeout=15)
    output = result.stdout + result.stderr
    required = ("PLASMA_F7_COUNT=3", "PLASMA_F7_FLASH=stm32f7x.flash:stm32f2x:0x00000000",
                "PLASMA_F7_TRANSPORT=swd", "PLASMA_F7_TARGETS=stm32f7x.cpu")
    if result.returncode or any(marker not in output for marker in required):
        raise RuntimeError("pinned F7 noinit parse/bank declaration failed: " + output[-800:])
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
