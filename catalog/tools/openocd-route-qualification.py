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
    "nxp-lpc111x": [
        "validate_nxp_lpc111x_openocd_noinit.py",
        "data/device-catalog/research/nxp-lpc111x-47-l2-review-v1.json",
        "data/device-catalog/research/nxp-lpc111x-81-l1-source-review-v1.json"
    ],
    "stm32l0": [
        "test_stm32l0_qualification_staging.py"
    ],
    # Keep the original pinned NoInit input path and blob.
    "stm32h7-classic": [
        "test_stm32h7_classic_qualification_staging.py"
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
    if route == "stm32h7-classic" and report.get("routes") != [
        {"dual_bank": 0, "dual_core": 0, "declared_banks": 1},
        {"dual_bank": 1, "dual_core": 0, "declared_banks": 2},
        {"dual_bank": 1, "dual_core": 1, "declared_banks": 4},
    ]:
        return False
    return (report.get("result") == "PASS"
            and report.get("scope") in ("config_only_noinit", "pinned_unified_engine_config_only_noinit")
            and report.get("engine_id") == pin
            and report.get("operations_executed") == []
            and report.get("physical_programming_qualified") is False)

def receipts_of(table, route):
    """The reviewed receipt first, then the appended ones of later Engines (ADR-0002)."""
    first = table["routes"].get(route)
    return ([] if first is None else [first]) + table.get("later_routes", {}).get(route, [])

def plan():
    table = load(EVIDENCE)["route_acceptance"]
    require(table["schema"] == 1 and table["scope"] == "Host-only NoInit; no L2/L3 or execution authority", "route evidence scope")
    pin = load(ENGINE_PIN)["artifacts"]["armv7l"]["engine_id"]
    require({*table["routes"], *table.get("later_routes", {})} <= set(ROUTES), "unknown route receipt")
    root = ROOT / "data/ic-support"
    discovered = {p.name for p in root.glob("validate_*_openocd_noinit.py")}
    for path in root.glob("test_*_qualification_staging.py"):
        content = path.read_text()
        if all(marker in content for marker in ("--engine-root", "--output", "noinit")):
            discovered.add(path.name)
    require(discovered <= {x[0] for x in ROUTES.values()}, "unregistered NoInit route test")
    pending = []
    for route in ROUTES:
        wanted, found = inputs(route), False
        for receipt in receipts_of(table, route):
            source = table["sources"][receipt["source"]]
            require(isinstance(source["run_id"], int) and source["run_id"] > 0
                    and re.fullmatch(r"[0-9a-f]{40}", source["head"])
                    and re.fullmatch(r"sha256:[0-9a-f]{64}", source["artifact_digest"])
                    and isinstance(source["artifact_id"], int), "invalid route provenance")
            if receipt["inputs"] == wanted:
                require(valid_report(route, receipt["report"], pin), "invalid route report: " + route)
                found = True
        if not found:
            pending.append(route)
    return pending

def accepted_base(base):
    require(re.fullmatch(r"[0-9a-f]{40}", base) is not None, "missing trusted base SHA")
    # Verify the base commit itself exists; absence of the new table is allowed
    # only during migration. An inaccessible base is never a reuse authorization.
    subprocess.run(["git", "cat-file", "-e", base + "^{commit}"], cwd=ROOT, check=True)
    raw = subprocess.check_output(["git", "show", base + ":" + EVIDENCE], cwd=ROOT, text=True)
    return json.loads(raw).get("route_acceptance", {"sources": {}, "routes": {}})

def gh_json(endpoint):
    return json.loads(subprocess.check_output(["gh", "api", endpoint], text=True))

def verify_new_receipts(base):
    """Previously reviewed main receipts are immutable input; new receipts must
    match actual successful GitHub run, source input blobs and report artifact."""
    import tempfile
    previous = accepted_base(base)
    current = load(EVIDENCE)["route_acceptance"]
    plan()
    groups = {}
    for route in ROUTES:
        old, new = receipts_of(previous, route), receipts_of(current, route)
        require(new[:len(old)] == old, "accepted route receipts are append only: " + route)
        for receipt in new[len(old):]:
            groups.setdefault(receipt["source"], []).append((route, receipt))
    require(all(current["sources"].get(key) == source for key, source in previous["sources"].items()),
            "accepted route sources are append only")
    repo = "repos/physicslu/plasma"
    for key, routes in groups.items():
        src = current["sources"][key]
        run_id = src["run_id"]
        run = gh_json(f"{repo}/actions/runs/{run_id}")
        require(run["head_sha"] == src["head"] and run["status"] == "completed"
                and run["conclusion"] == "success"
                and run["path"] in (".github/workflows/ic-support-validation.yml",
                                    ".github/workflows/openocd-route-qualification.yml"),
                "route source run mismatch")
        jobs = gh_json(f"{repo}/actions/runs/{run_id}/jobs?per_page=100")["jobs"]
        require(any(j["name"] == "unified-engine-software-qualification (armv7l)"
                    and j["conclusion"] == "success" and any(
                        step["name"] == "Air-gapped install and pinned target software acceptance"
                        and step["conclusion"] == "success" for step in j["steps"])
                    for j in jobs), "route source job not successful")
        artifacts = gh_json(f"{repo}/actions/runs/{run_id}/artifacts?per_page=100")["artifacts"]
        matches = [a for a in artifacts if a["id"] == src["artifact_id"]]
        require(len(matches) == 1 and matches[0]["name"] == src["artifact_name"]
                and matches[0]["digest"] == src["artifact_digest"]
                and not matches[0]["expired"], "route artifact provenance mismatch/unavailable")
        match = re.fullmatch(r"unified-openocd-software-qualification-armv7l-([0-9a-f]{40})",
                             src["artifact_name"])
        require(match is not None, "invalid ARMv7 artifact name")
        # GitHub pull_request checks out the synthetic merge tree, not just HEAD.
        # Verify both trees to ensure the recorded inputs were actually exercised.
        trees = []
        for commit in {src["head"], match.group(1)}:
            tree = gh_json(f"{repo}/git/trees/{commit}?recursive=1")
            require(not tree["truncated"], "incomplete source tree")
            trees.append({item["path"]: item["sha"] for item in tree["tree"]})
        with tempfile.TemporaryDirectory() as directory:
            subprocess.run(["gh", "run", "download", str(run_id), "--repo", "physicslu/plasma",
                            "--name", src["artifact_name"], "--dir", directory], check=True)
            for route, receipt in routes:
                require(all(t.get(path) == digest for t in trees
                            for path, digest in receipt["inputs"].items()),
                        "route receipt input/source mismatch: " + route)
                report = Path(directory) / (route + "-unified-armv7l.json")
                require(report.is_file() and not report.is_symlink()
                        and json.loads(report.read_text()) == receipt["report"],
                        "route report differs from actual artifact: " + route)
                print("Verified source receipt: " + route, file=sys.stderr)
    print("New ARMv7 route provenance PASS", file=sys.stderr)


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
    parser.add_argument("--verify-base")
    parser.add_argument("--engine-root", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--routes", nargs="*", default=[])
    args = parser.parse_args()
    pending = plan()
    if args.verify_base:
        verify_new_receipts(args.verify_base)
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
