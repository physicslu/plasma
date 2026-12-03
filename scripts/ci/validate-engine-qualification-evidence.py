#!/usr/bin/env python3
"""Fail closed when Catalog source reviews outgrow reusable Engine evidence."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
EVIDENCE = "release/openocd-qualification/engine-evidence-v1.json"
SOURCE = "5088db4c9154ca833c6d558381074b33672e127a"
REQUIRED = {
    "install_reuse", "relocatable_install", "required_adapter_drivers",
    "required_target_types", "required_flash_drivers", "dummy_adapter",
    "plasma_swd_unowned_init_denied", "plasma_swd_site1_init_denied",
    "stm32f103c8_geometry", "stm32f103xl_source_lock",
    "stm32f103xl_extension_two_banks",
}


def require(ok: bool, message: str) -> None:
    if not ok:
        raise ValueError(message)


def read(path: str) -> dict:
    p = ROOT / path
    require(p.is_file() and p.resolve().is_relative_to(ROOT), f"missing/unsafe path: {path}")
    data = json.loads(p.read_text())
    require(isinstance(data, dict), f"invalid JSON object: {path}")
    return data


def sha(path: str) -> str:
    return hashlib.sha256((ROOT / path).read_bytes()).hexdigest()


def capabilities(source: str) -> list[dict]:
    result = []
    for path in sorted((ROOT / "release/openocd-qualification").glob("*source-lock*.json")):
        relative = path.relative_to(ROOT).as_posix()
        lock = read(relative)
        provider = lock.get("provider", {})
        if not isinstance(provider, dict) or provider.get("source_commit") != source:
            continue
        files = lock.get("files", {})
        target, driver = files.get("target_config"), files.get("flash_driver")
        if not target or not driver:
            continue
        result.append({"path": relative, "target_config": {
            "path": target.get("path"), "git_blob_sha1": target.get("git_blob_sha1")},
            "flash_driver": {"path": driver.get("path"),
                             "git_blob_sha1": driver.get("git_blob_sha1")}})
    return result


def validate() -> None:
    evidence = read(EVIDENCE)
    inputs = read("release/plasma-openocd-engine.json")
    pins = read("release/plasma-openocd-engine-artifacts.json")
    source = inputs["upstream"]["commit"]
    require(inputs.get("schema") == "plasma.openocd.unified-engine-inputs.v1" and
            pins.get("schema") == "plasma.openocd.unified-engine-artifact-pins.v1",
            "unknown Engine inputs/pins schema")
    require(evidence.get("schema") == "plasma.openocd.engine-qualification-evidence.v1",
            "unknown evidence schema")
    require(evidence.get("result") == "PASS" and source == SOURCE
            and evidence.get("engine_source_commit") == source, "stale Engine source/result")
    require(evidence.get("qualification_scope") ==
            "Host-only software acceptance; registry presence for source-reviewed target/driver pairs; STM32F103 C8/XL noinit parse; no physical or per-IC qualification",
            "incompatible qualification scope")
    requirements = json.dumps(inputs["qualification"], sort_keys=True,
                              separators=(",", ":")).encode()
    require(evidence.get("acceptance_requirements_sha256") ==
            hashlib.sha256(requirements).hexdigest(), "Engine acceptance requirements changed")
    require(evidence.get("source_run", "").startswith(
        "https://github.com/physicslu/plasma/actions/runs/")
        and len(evidence.get("source_head", "")) == 40, "missing CI provenance")
    require(set(evidence.get("artifacts", {})) == {"x86_64", "armv7l"},
            "architecture evidence incomplete")
    for arch in ("x86_64", "armv7l"):
        entry = evidence["artifacts"][arch]
        if arch == "armv7l":
            pin = pins["artifacts"][arch]
            require(entry.get("role") == "current" and
                    entry.get("engine_id") == pin["engine_id"] and
                    entry.get("artifact_sha256") == pin["artifact_sha256"],
                    "ARMv7 Engine pin mismatch")
        else:
            # Historic x86 evidence is integrity-checked, but cannot establish
            # current product capability or require rebuilding an x86 binary.
            require(entry.get("role") == "historical" and
                    entry.get("source_run", "").startswith(
                        "https://github.com/physicslu/plasma/actions/runs/") and
                    len(entry.get("source_head", "")) == 40 and
                    len(entry.get("engine_source_commit", "")) == 40 and
                    len(entry.get("acceptance_requirements_sha256", "")) == 64 and
                    len(entry.get("artifact_sha256", "")) == 64,
                    "invalid historical x86 evidence provenance")
        output = entry["evidence"]
        require(output.get("path") ==
                f"release/openocd-qualification/engine-evidence/{arch}.json" and
                output.get("sha256") == sha(output["path"]),
                f"{arch} evidence digest mismatch")
        report = read(output["path"])
        require(report.get("result") == "PASS" and report.get("target_arch") == arch
                and report.get("engine_id") == entry["engine_id"]
                and report.get("qualification_scope") ==
                "Host-only software acceptance; no Site, FPGA, DUT or IC qualification; existing L2/L3 evidence is not transferred",
                f"{arch} Engine report mismatch")
        checks = report.get("checks", {})
        required = REQUIRED | ({"armv7l_shared_library_allowlist"} if arch == "armv7l" else set())
        require(required <= checks.keys() and all(value == "PASS" for value in checks.values()),
                f"{arch} Engine checks incomplete/failed")
        if arch == "armv7l":
            registry = report.get("registry", {})
            require(set(inputs["qualification"]["required_flash_drivers"]) <=
                    set(registry.get("flash_drivers", [])), f"{arch} Flash registry mismatch")
            require(set(inputs["qualification"]["required_target_types"]) <=
                    set(registry.get("target_types", [])), f"{arch} target registry mismatch")
    require(evidence.get("source_reviewed_capabilities") == capabilities(source),
            "new/changed Target CFG or Flash Driver lacks Engine evidence")
    for item in evidence["source_reviewed_capabilities"]:
        driver = Path(item["flash_driver"]["path"]).stem
        report = read(evidence["artifacts"]["armv7l"]["evidence"]["path"])
        require(driver in report["registry"]["flash_drivers"],
                f"armv7l missing Flash Driver: {driver}")
    extension = evidence.get("extension", {})
    packaged_targets = set(inputs["packaging"]["extra_scripts"].values())
    actual_targets = {path.relative_to(ROOT).as_posix() for path in
                      (ROOT / "data/ic-support/target").glob("*.cfg")}
    require(packaged_targets == actual_targets == {extension.get("path")},
            "new Target CFG needs explicit Engine qualification scope")
    require(extension.get("path") == inputs["packaging"]["extra_scripts"][
        "target/plasma_stm32f103xl.cfg"] and extension.get("sha256") == sha(extension["path"]),
        "Target CFG extension changed without Engine evidence")
    print("Engine evidence reuse PASS: current ARMv7; historical x86 integrity; source-reviewed capabilities")


def qualified_artifact_run() -> tuple[str, str] | None:
    """Resolve only the previously qualified bytes of the current ARMv7 pin."""
    evidence = read(EVIDENCE)
    pin = read("release/plasma-openocd-engine-artifacts.json")["artifacts"]["armv7l"]
    entry = evidence["artifacts"]["armv7l"]
    if entry.get("role") != "current" or any(entry.get(k) != pin[k]
                                             for k in ("engine_id", "artifact_sha256")):
        return None
    require(evidence.get("schema") == "plasma.openocd.engine-qualification-evidence.v1"
            and evidence.get("result") == "PASS", "invalid artifact provenance")
    run = re.fullmatch(r"https://github\.com/physicslu/plasma/actions/runs/([0-9]+)",
                       evidence.get("source_run", ""))
    head = evidence.get("source_head", "")
    require(run is not None and re.fullmatch(r"[0-9a-f]{40}", head) is not None,
            "invalid qualified artifact source run")
    report_path = "release/openocd-qualification/engine-evidence/armv7l.json"
    output = entry["evidence"]
    require(output.get("path") == report_path and output.get("sha256") == sha(report_path),
            "qualified artifact report digest mismatch")
    report = read(report_path)
    require(report.get("result") == "PASS" and report.get("target_arch") == "armv7l"
            and report.get("engine_id") == pin["engine_id"],
            "qualified artifact report identity mismatch")
    return run.group(1), head


def restore_qualified_artifact(destination: Path) -> bool:
    """Recover previously accepted artifact bytes without trusting a PR cache.

    An unavailable or expired source artifact is a cache miss. A downloaded
    artifact with incorrect provenance or bytes fails closed.
    """
    source = qualified_artifact_run()
    if source is None:
        return False
    run, head = source
    repo = "physicslu/plasma"
    info = subprocess.run(["gh", "run", "view", run, "--repo", repo, "--json",
                           "conclusion,headSha,status"], capture_output=True, text=True)
    if info.returncode:
        print("Qualified artifact run unavailable; continue existing cache policy", file=sys.stderr)
        return False
    meta = json.loads(info.stdout)
    require(meta.get("headSha") == head and meta.get("status") == "completed"
            and meta.get("conclusion") == "success", "qualified artifact run provenance mismatch")
    with tempfile.TemporaryDirectory(prefix="qualified-armv7-") as temp:
        download = subprocess.run(["gh", "run", "download", run, "--repo", repo,
                                   "--name", "plasma-openocd-armv7l-a", "--dir", temp],
                                  capture_output=True, text=True)
        if download.returncode:
            print("Qualified artifact expired/unavailable; continue existing cache policy", file=sys.stderr)
            return False
        artifacts = list(Path(temp).glob("plasma-openocd-*-linux-armv7l.tar.gz"))
        require(len(artifacts) == 1 and artifacts[0].is_file()
                and not artifacts[0].is_symlink(), "qualified artifact archive missing/ambiguous")
        artifact = artifacts[0]
        sidecar = artifact.with_name(artifact.name + ".sha256")
        require(sidecar.is_file() and not sidecar.is_symlink(), "qualified artifact sidecar missing")
        subprocess.run([sys.executable, str(ROOT / "scripts/openocd-runtime.py"),
                        "check-pin", str(artifact), "--sidecar", str(sidecar), "--pins",
                        str(ROOT / "release/plasma-openocd-engine-artifacts.json")],
                       check=True, stdout=sys.stderr)
        destination.mkdir(parents=True, exist_ok=True)
        shutil.copy2(artifact, destination / artifact.name)
        shutil.copy2(sidecar, destination / sidecar.name)
    print(f"Qualified ARMv7 artifact reused from run {run}", file=sys.stderr)
    return True


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--restore-armv7-artifact", type=Path)
    args = parser.parse_args()
    if args.restore_armv7_artifact is None:
        validate()
    else:
        print("restored=" + str(restore_qualified_artifact(args.restore_armv7_artifact)).lower())

