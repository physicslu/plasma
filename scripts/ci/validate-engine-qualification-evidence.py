#!/usr/bin/env python3
"""Fail closed when Catalog source reviews outgrow reusable Engine evidence."""
from __future__ import annotations

import hashlib
import json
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


if __name__ == "__main__":
    validate()
