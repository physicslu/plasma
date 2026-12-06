#!/usr/bin/env python3
"""Reuse reviewed ARMv7 route receipts; execute only changed/missing routes."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
EVIDENCE = "release/openocd-qualification/engine-evidence-v1.json"
COMMON = [
    "release/plasma-openocd-engine.json",
    "release/plasma-openocd-engine-artifacts.json",
    "scripts/openocd-runtime.py",
    "data/ic-support/unified_openocd_engine.py",
    "data/ic-support/target/plasma_stm32f103xl.cfg"
]
ROUTES = {
    "stm32f103": [
        "validate_stm32f103_openocd_real_binary.py",
        "data/ic-support/manufacturer-baseline/stm32f103c8t6-manufacturer-only-v1.json",
        "data/ic-support/manufacturer-baseline/stm32f103c8t6-manufacturer-only-v1.lock.json",
        "data/ic-support/bindings/stm32f103c-pilot-v0.json",
        "release/openocd-qualification/stm32f103-xl-target-config-source-lock-v2.json"
    ],
    "nxp-kl25": [
        "validate_nxp_kl25_runtime_readiness.py",
        "data/device-catalog/research/nxp-kl25-current-source-review-v2.json",
        "release/openocd-qualification/nxp-kl25-unified-target-config-source-lock-v1.json"
    ],
    "stm32g0": [
        "validate_stm32g0_openocd_noinit.py",
        "release/openocd-qualification/plasma-openocd-stm32g0-5088-source-lock-v1.json"
    ],
    "stm32f4": [
        "validate_stm32f4_openocd_noinit.py",
        "release/openocd-qualification/plasma-openocd-stm32f4-5088-source-lock-v1.json"
    ],
    "stm32f2": [
        "validate_stm32f2_openocd_noinit.py",
        "release/openocd-qualification/plasma-openocd-stm32f2-5088-source-lock-v1.json"
    ],
    "stm32f3": [
        "validate_stm32f3_openocd_noinit.py"
    ],
    "stm32f7": [
        "validate_stm32f7_openocd_noinit.py"
    ],
    "stm32g4": [
        "validate_stm32g4_openocd_noinit.py"
    ],
    "stm32l4": [
        "validate_stm32l4_openocd_noinit.py"
    ],
    "stm32l0": [
        "test_stm32l0_qualification_staging.py"
    ]
}
ENGINE_PIN = "release/plasma-openocd-engine-artifacts.json"

def load(path):
    return json.loads((ROOT / path).read_text())

def require(ok, reason):
    if not ok:
        raise ValueError(reason)

def blob(path):
    raw = (ROOT / path).read_bytes()
    return hashlib.sha1(b"blob " + str(len(raw)).encode() + bytes([0]) + raw).hexdigest()

def inputs(route):
    test, *extra = ROUTES[route]
    return {p: blob(p) for p in [*COMMON, "data/ic-support/" + test, *extra]}

def valid_report(route, report, pin):
    if route == "nxp-kl25":
        return (report.get("host_parser") == "PASS"
                and report.get("evidence_boundary") == "HOST_ONLY_NOINIT"
                and report.get("engine", {}).get("engine_id") == pin
                and report.get("execution_authorized") is False
                and report.get("hardware_runtime_ready") is False)
    if route == "stm32f103":
        return (report.get("result") == "PASS"
                and report.get("scope") == "real_openocd_configuration_parse_only_noinit"
                and report.get("engine", {}).get("engine_id") == pin
                and report.get("physical_programming_qualified") is False
                and report.get("flash_operation_requested") is False)
    return (report.get("result") == "PASS"
            and report.get("scope") in ("config_only_noinit", "pinned_unified_engine_config_only_noinit")
            and report.get("engine_id") == pin
            and report.get("operations_executed") == []
            and report.get("physical_programming_qualified") is False)

def plan():
    table = load(EVIDENCE)["route_acceptance"]
    require(table["schema"] == 1 and table["scope"] == "Host-only NoInit; no L2/L3 or execution authority", "route evidence scope")
    pin = load(ENGINE_PIN)["artifacts"]["armv7l"]["engine_id"]
    require(set(table["routes"]) <= set(ROUTES), "unknown route receipt")
    pending = []
    for route in ROUTES:
        receipt = table["routes"].get(route)
        if receipt is None:
            pending.append(route)
            continue
        source = table["sources"][receipt["source"]]
        require(isinstance(source["run_id"], int) and source["run_id"] > 0
                and re.fullmatch(r"[0-9a-f]{40}", source["head"])
                and re.fullmatch(r"sha256:[0-9a-f]{64}", source["artifact_digest"])
                and isinstance(source["artifact_id"], int), "invalid route provenance")
        if receipt["inputs"] != inputs(route):
            pending.append(route)
            continue
        require(valid_report(route, receipt["report"], pin), "invalid route report: " + route)
    return pending

def execute(engine_root, output, routes):
    output.mkdir(parents=True, exist_ok=True)
    for route in routes:
        require(route in ROUTES, "unknown route")
        out = output / (route + "-unified-armv7l.json")
        subprocess.run([sys.executable, str(ROOT / "data/ic-support" / ROUTES[route][0]),
                        "--engine-root", str(engine_root), "--output", str(out)], check=True)
        require(valid_report(route, json.loads(out.read_text()),
                             load(ENGINE_PIN)["artifacts"]["armv7l"]["engine_id"]), "route report failed: " + route)

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--engine-root", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--routes", nargs="*", default=[])
    args = parser.parse_args()
    pending = plan()
    if args.engine_root:
        require(args.output is not None and sorted(args.routes) == sorted(pending), "route execution must match pending plan")
        execute(args.engine_root, args.output, args.routes)
    elif args.plan:
        print("routes=" + " ".join(pending))
        print("required=" + str(bool(pending)).lower())
    else:
        require(not pending, "missing/stale route evidence: " + ", ".join(pending))
        print("ARMv7 route evidence reuse PASS: " + ", ".join(ROUTES))

if __name__ == "__main__":
    main()
