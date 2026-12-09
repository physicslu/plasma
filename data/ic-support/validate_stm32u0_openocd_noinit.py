#!/usr/bin/env python3
"""Pinned Unified Engine STM32U0 noinit acceptance; never Flash PASS or HIL."""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from unified_openocd_engine import git_blob_sha1, load_installed_engine  # noqa: E402

CFG_BLOB = "11470501e8b545b2e7b9faf262282004fd632c5c"


def run(engine_root: Path) -> dict[str, object]:
    engine = load_installed_engine(engine_root)
    cfg = engine["scripts_root"] / "target/stm32u0x.cfg"
    cfg_hash = hashlib.sha256(cfg.read_bytes()).hexdigest()
    if git_blob_sha1(cfg.read_bytes()) != CFG_BLOB:
        raise RuntimeError("pinned STM32U0 target CFG differs from pinned upstream blob")
    binary = engine["binary"]
    base = [str(binary), "-s", str(engine["scripts_root"]), "-c", "noinit"]
    negative = subprocess.run(base + ["-c", "adapter driver dummy", "-c", "transport select swd",
                                      "-c", "set WORKAREASIZE 0x1000", "-f", "target/stm32u0x.cfg",
                                      "-c", "shutdown"], text=True, capture_output=True, timeout=15)
    if negative.returncode == 0 or "transport" not in (negative.stdout + negative.stderr).lower():
        raise RuntimeError("dummy/JTAG negative transport control did not fail")
    commands = ["remote_bitbang port 0",
                "remote_bitbang host /nonexistent/plasma-u0-no-adapter",
                "set b [flash list]", "echo PLASMA_U0_COUNT=[llength $b]",
                "array set f [lindex $b 0]",
                "echo PLASMA_U0_FLASH=$f(name):$f(driver):$f(base)",
                "array set otp [lindex $b 1]",
                "echo PLASMA_U0_OTP=$otp(name):$otp(driver):$otp(base)",
                "echo PLASMA_U0_TRANSPORT=[transport select]",
                "echo PLASMA_U0_TARGETS=[target names]", "shutdown"]
    argv = base + ["-c", "adapter driver remote_bitbang", "-c", "transport select swd",
                   "-c", "set WORKAREASIZE 0x1000", "-f", "target/stm32u0x.cfg"]
    for command in commands:
        argv += ["-c", command]
    result = subprocess.run(argv, text=True, capture_output=True, timeout=15)
    output = result.stdout + result.stderr
    required = ("PLASMA_U0_COUNT=2", "PLASMA_U0_FLASH=stm32u0x.flash:stm32l4x:0x08000000",
                "PLASMA_U0_OTP=stm32u0x.otp:stm32l4x:0x1fff6800",
                "PLASMA_U0_TRANSPORT=swd", "PLASMA_U0_TARGETS=stm32u0x.cpu")
    if result.returncode or any(marker.lower() not in output.lower() for marker in required):
        raise RuntimeError("pinned U0 noinit parse/bank declaration failed: " + output[-800:])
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
