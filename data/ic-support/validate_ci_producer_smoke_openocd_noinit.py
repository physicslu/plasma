#!/usr/bin/env python3
"""Temporary CID producer acceptance: no target config or IC operations."""
import argparse
import json
import subprocess
from pathlib import Path

from unified_openocd_engine import load_installed_engine

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--engine-root", type=Path, required=True)
parser.add_argument("--output", type=Path, required=True)
args = parser.parse_args()
engine = load_installed_engine(args.engine_root)
marker = "PLASMA_CID_PRODUCER_SMOKE_PASS"
argv = [str(engine["binary"]), "-s", str(engine["scripts_root"]),
        "-c", "noinit", "-c", "adapter driver dummy",
        "-c", "transport select jtag", "-c", "echo " + marker, "-c", "shutdown"]
result = subprocess.run(argv, text=True, capture_output=True, timeout=15, check=True)
if marker not in result.stdout + result.stderr:
    raise ValueError("CID orchestration marker absent")
report = {"result": "PASS", "scope": "config_only_noinit",
          "engine_id": engine["engine_id"], "operations_executed": [],
          "physical_programming_qualified": False, "ci_producer_smoke_only": True,
          "target_config_loaded": False}
args.output.write_text(json.dumps(report, indent=2) + "\n")
print(json.dumps(report))
