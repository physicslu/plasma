#!/usr/bin/env python3
"""KL25 Host-only parse evidence on the Unified OpenOCD Engine. Never a silicon/flash qualification.

Executes the installed, pinned Unified PLASMA OpenOCD Engine (ADR-0011) with
'noinit' only. The official KL25 Tcl is SWD-only ('transport select swd'), and
the official dummy adapter is JTAG-only, so:

* negative control: dummy + kl25.cfg must fail on the transport (the limit is
  real and is not hidden);
* parse: remote_bitbang, a compiled-in adapter that really declares
  {jtag, swd}, parses kl25.cfg with 'noinit'. It is never initialized, and it
  points at a non-existent Unix socket, so no device can be reached.

The official CFG is never modified and no hardware capability is claimed.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))
from unified_openocd_engine import (  # noqa: E402
    UnifiedEngineError, git_blob_sha1, load_installed_engine, public_identity,
    require_version_banner, sha256_file,
)

ROOT = Path(__file__).resolve().parents[2]
SOURCE_REVIEW = ROOT / "data/device-catalog/research/nxp-kl25-current-source-review-v2.json"
CFG_LOCK = ROOT / "release/openocd-qualification/nxp-kl25-unified-target-config-source-lock-v1.json"
EXPECTED_ICPN = "MKL25Z128VLK4"
SCRIPT_PATHS = ("tcl/target/kl25.cfg", "tcl/target/klx.cfg", "tcl/target/swj-dp.tcl")
NO_ADAPTER_SOCKET = "/nonexistent/plasma-no-adapter"
OPERATIONS = ("READ", "VERIFY", "PROGRAM", "ERASE_SECTOR")
MISSING = (
    "REAL_SWD_SESSION_AND_DEBUG_ID",
    "EXACT_SILICON_SDID_REVISION_FCFG_GEOMETRY",
    "ACTUAL_FCF_MUTATION_AND_SECURITY_BOUNDARY",
    "REAL_TARGET_READ_VERIFY_PROGRAM_ERASE_EVIDENCE",
    "INDEPENDENT_OPERATION_QUALIFICATION_REVIEW",
)
MARKERS = (
    'echo "PLASMA_KL25_TRANSPORT=[transport select]"',
    'echo "PLASMA_KL25_TARGETS=[target names]"',
    "set __plasma_banks [flash list]",
    'echo "PLASMA_KL25_BANKS=[llength $__plasma_banks]"',
    "array set __plasma_bank [lindex $__plasma_banks 0]",
    'echo "PLASMA_KL25_BANK=$__plasma_bank(name):$__plasma_bank(driver):'
    '$__plasma_bank(base):$__plasma_bank(size):$__plasma_bank(target)"',
    'echo "PLASMA_KL25_NOINIT_CONFIG_ONLY=1"',
)
Runner = Callable[..., subprocess.CompletedProcess[str]]


class Kl25ReadinessError(RuntimeError):
    pass


def require(condition: bool, reason: str) -> None:
    if not condition:
        raise Kl25ReadinessError(reason)


def read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Kl25ReadinessError(f"invalid evidence: {path}") from exc
    require(isinstance(data, dict), "evidence object required")
    return data


def validate_inputs(engine_root: Path, *, pins: Path | None = None) -> dict[str, Any]:
    try:
        engine = load_installed_engine(engine_root, **({"pins": pins} if pins else {}))
    except UnifiedEngineError as exc:
        raise Kl25ReadinessError(str(exc)) from exc
    audit, lock = read_json(SOURCE_REVIEW), read_json(CFG_LOCK)
    require(audit.get("review_boundary") == "SOURCE_ONLY_NO_EXECUTION"
            and audit.get("exact") == {
                "manufacturer": "NXP", "icpn": EXPECTED_ICPN,
                "other_kl25_variants_inherited": 0,
            },
            "KL25 upstream source review drift")
    require(audit.get("result", {}).get("programming_qualification_state") == "CANDIDATE"
            and audit["result"].get("catalog_level") == 1
            and audit["result"].get("execution_authorized") is False
            and audit["result"].get("supported_exact_icpn_count_new") == 0,
            "source review cannot grant L2 or execution")
    previous = lock.get("previous_source_review") or {}
    require(lock.get("source_commit") == engine["upstream_commit"]
            and previous.get("source_commit") == audit.get("provider", {}).get("source_commit"),
            "KL25 CFG lock is not bound to this engine and the reviewed source")
    reviewed = audit.get("source_files", {})
    locked = lock.get("target_configs") or {}
    driver = lock.get("flash_driver") or {}
    require(driver.get("v0_12_0_git_blob_sha1")
            == reviewed.get("src/flash/nor/kinetis.c", {}).get("git_blob"),
            "Kinetis driver source lock drift")
    scripts: dict[str, dict[str, str]] = {}
    for rel in SCRIPT_PATHS:
        entry = locked.get(rel) or {}
        require(entry.get("v0_12_0_git_blob_sha1") == reviewed.get(rel, {}).get("git_blob"),
                f"KL25 CFG lock does not chain to the source review: {rel}")
        path = engine["scripts_root"] / rel.removeprefix("tcl/")
        require(path.is_file(), f"missing installed Tcl: {rel}")
        payload = path.read_bytes()
        require(len(payload) == entry.get("bytes") and git_blob_sha1(payload) == entry.get("git_blob_sha1")
                and sha256_file(path) == entry.get("sha256"),
                f"installed Tcl Git blob mismatch: {rel}")
        scripts[rel] = {"git_blob_sha1": entry["git_blob_sha1"], "sha256": entry["sha256"]}
    return {"engine": engine, "lock": lock, "scripts": scripts}


def _base(binary: Path, scripts_root: Path) -> list[str]:
    return [str(binary), "-s", str(scripts_root), "-c", "noinit"]


def build_negative_control_argv(binary: Path, scripts_root: Path) -> list[str]:
    # Official JTAG-only dummy adapter: must be refused by the SWD-only klx.cfg.
    return _base(binary, scripts_root) + [
        "-f", "interface/dummy.cfg", "-f", "target/kl25.cfg", "-c", "shutdown"]


def build_safe_argv(binary: Path, scripts_root: Path) -> list[str]:
    # No 'init', 'reset', 'halt', 'flash', 'mdw' or target commands; the adapter
    # is never initialized and could not connect to anything if it were.
    argv = _base(binary, scripts_root) + [
        "-c", "adapter driver remote_bitbang",
        "-c", "remote_bitbang port 0",
        "-c", f"remote_bitbang host {NO_ADAPTER_SOCKET}",
        "-f", "target/kl25.cfg",
    ]
    for marker in MARKERS:
        argv += ["-c", marker]
    return argv + ["-c", "shutdown"]


def validate_argv(argv: list[str], binary: Path, scripts_root: Path) -> None:
    require(argv in (build_safe_argv(binary, scripts_root),
                     build_negative_control_argv(binary, scripts_root)),
            "unapproved OpenOCD command; noinit-only parser permitted")


def _marker(output: str, name: str) -> str:
    for line in output.splitlines():
        if line.startswith(name + "="):
            return line[len(name) + 1:].strip()
    raise Kl25ReadinessError(f"KL25 parse marker missing: {name}")


def parse_markers(output: str, contract: dict[str, Any]) -> dict[str, Any]:
    try:
        name, driver, base, size, target = _marker(output, "PLASMA_KL25_BANK").split(":")
        banks = [{"name": name, "driver": driver, "base": int(base, 0),
                  "size": int(size, 0), "target": target}]
    except ValueError as exc:
        raise Kl25ReadinessError("KL25 flash bank marker is malformed") from exc
    observed = {
        "transport": _marker(output, "PLASMA_KL25_TRANSPORT"),
        "targets": _marker(output, "PLASMA_KL25_TARGETS").split(),
        "flash_banks": banks,
    }
    require(_marker(output, "PLASMA_KL25_BANKS") == "1", "exactly one KL25 flash bank expected")
    require(_marker(output, "PLASMA_KL25_NOINIT_CONFIG_ONLY") == "1", "noinit marker missing")
    expected = {"transport": contract.get("expected_transport"),
                "targets": contract.get("expected_targets"),
                "flash_banks": contract.get("expected_flash_banks")}
    require(observed == expected, f"KL25 parse mismatch: expected={expected!r}, observed={observed!r}")
    return observed


def qualification_boundary_claim(payload: dict[str, Any]) -> dict[str, Any]:
    """Never interpret host-only or unverified reported PASS as real DUT evidence."""
    require(payload.get("exact_icpn") == EXPECTED_ICPN, "wrong ICPN")
    require(payload.get("evidence_boundary") == "HOST_ONLY_NOINIT",
            "unverified external/hardware evidence is not admissible")
    require(payload.get("software_state") == "CANDIDATE"
            and payload.get("catalog_level") == 1
            and payload.get("job_selectable") is False
            and payload.get("execution_authorized") is False
            and payload.get("installed_runtime_attested") is False
            and payload.get("hardware_runtime_ready") is False,
            "offline evidence must not authorize programming")
    require(payload.get("host_parser") == "PASS"
            and payload.get("parser_adapter") == "remote_bitbang"
            and payload.get("parser_transport") == "swd"
            and payload.get("adapter_initialized") is False
            and payload.get("flash_geometry_probed") is False
            and payload.get("dummy_jtag_negative_control") == "REFUSED"
            and payload.get("swd_session_qualified") is False
            and payload.get("real_silicon_observed") is False,
            "host-only parser may not claim real SWD or silicon observation")
    require(payload.get("operations") == {op: "UNKNOWN" for op in OPERATIONS},
            "host-only evidence cannot qualify operations")
    require(payload.get("missing_gates") == list(MISSING), "qualification blockers missing")
    return {
        "admission": "BLOCKED",
        "catalog_level": 1,
        "software_state": "CANDIDATE",
        "missing_gates": list(MISSING),
    }


def _run(runner: Runner, argv: list[str], timeout: float, what: str) -> tuple[int, str]:
    try:
        cp = runner(argv, check=False, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        raise Kl25ReadinessError(f"{what} execution failed") from exc
    return cp.returncode, (cp.stdout or "") + (cp.stderr or "")


def run_acceptance(engine_root: Path, *, runner: Runner = subprocess.run,
                   timeout: float = 30.0, pins: Path | None = None) -> dict[str, Any]:
    require(0 < timeout <= 60, "timeout out of safe range")
    inputs = validate_inputs(engine_root, pins=pins)
    engine = inputs["engine"]
    binary, scripts_root = engine["binary"], engine["scripts_root"]
    rc, banner = _run(runner, [str(binary), "--version"], timeout, "version probe")
    try:
        require(rc == 0, "version probe failed")
        version_banner = require_version_banner(banner, engine)
    except UnifiedEngineError as exc:
        raise Kl25ReadinessError(str(exc)) from exc
    negative = build_negative_control_argv(binary, scripts_root)
    validate_argv(negative, binary, scripts_root)
    rc, output = _run(runner, negative, timeout, "dummy negative control")
    require(rc != 0 and "transport" in output.lower(),
            f"dummy (JTAG-only) unexpectedly parsed the SWD-only KL25 CFG: {output[-600:]}")
    argv = build_safe_argv(binary, scripts_root)
    validate_argv(argv, binary, scripts_root)
    rc, output = _run(runner, argv, timeout, "noinit parser")
    require(rc == 0, f"KL25 Tcl noinit parse failed: {output[-1200:]}")
    observed = parse_markers(output, inputs["lock"]["host_parse_contract"])
    evidence = {
        "schema_version": 2,
        "exact_icpn": EXPECTED_ICPN,
        "engine": public_identity(engine),
        "openocd_version_banner": version_banner,
        "cfg_source_lock": inputs["lock"]["source_lock_id"],
        "script_identity": inputs["scripts"],
        "evidence_boundary": "HOST_ONLY_NOINIT",
        "host_parser": "PASS",
        "parser_adapter": "remote_bitbang",
        "parser_transport": observed["transport"],
        "parsed_targets": observed["targets"],
        "parsed_flash_banks": observed["flash_banks"],
        "adapter_initialized": False,
        "flash_geometry_probed": False,
        "dummy_jtag_negative_control": "REFUSED",
        "swd_session_qualified": False,
        "real_silicon_observed": False,
        "software_state": "CANDIDATE",
        "catalog_level": 1,
        "job_selectable": False,
        "execution_authorized": False,
        "installed_runtime_attested": False,
        "hardware_runtime_ready": False,
        "operations": {op: "UNKNOWN" for op in OPERATIONS},
        "missing_gates": list(MISSING),
    }
    evidence["qualification"] = qualification_boundary_claim(evidence)
    return evidence


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine-root", type=Path, required=True,
                        help="installed Unified engine directory (programming-engines/openocd/<engine_id>)")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    proof = run_acceptance(args.engine_root)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(proof, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print("NXP_KL25_RUNTIME_READINESS_HOST_ONLY_PASS")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Kl25ReadinessError as exc:
        print(f"NXP_KL25_RUNTIME_READINESS_FAIL: {exc}")
        raise SystemExit(1)
