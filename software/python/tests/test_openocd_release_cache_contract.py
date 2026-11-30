"""Contracts for the Kit's Unified OpenOCD engine (ADR-0011 / U2).

The Runtime Kit carries exactly the pinned Unified ARMv7 engine. CI reuses it
without recompiling: first the pinned artifact itself, then the sealed compile
of the same ``build_inputs_sha256`` (repackage only), and compiles only when
neither exists. Every path ends in ``check-pin``. No hardware, network or
Docker needed here; actual hit/miss evidence comes from CI.
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = ROOT / ".github/workflows/z2-ps-release.yml"
PINS = "release/plasma-openocd-engine-artifacts.json"
ARTIFACT_KEY = ("plasma-openocd-engine-artifact-v1-armv7l-"
                "${{ steps.key.outputs.artifact_sha256 }}")
COMPILE_KEY = ("plasma-openocd-compile-v1-armv7l-${{ steps.key.outputs.build_inputs_sha256 }}-"
               "${{ github.run_id }}")


def job() -> str:
    source = WORKFLOW.read_text(encoding="utf-8")
    return source.split("\n  plasma-openocd-engine:\n", 1)[1].split("\n  z2-ps-kit:\n", 1)[0]


def step(job_text: str, name: str) -> str:
    marker = "      - name: " + name + "\n"
    after = job_text.split(marker, 1)[1]
    return after.split("\n      - name:", 1)[0].split("\n      - uses:", 1)[0]


def test_generic_engine_is_no_longer_built_or_shipped_by_the_kit_workflow() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")
    assert "\n  openocd-runtime:\n" not in workflow
    assert "build-openocd-runtime.sh" not in workflow
    assert "release/openocd-artifacts.json" not in workflow
    assert "openocd-runtime.json" not in workflow
    assert "hardware_runtime_ready" not in workflow
    assert "needs: [z2-python-runtime, plasma-openocd-engine]" in workflow


def test_compile_identity_must_match_the_pin_before_anything_is_reused() -> None:
    identity = step(job(), "Engine identity (compile inputs and pinned artifact)")
    assert "engine-inputs" in identity and "release/plasma-openocd-engine.json" in identity
    assert PINS in identity
    assert '"$bi" != "$pinned_bi"' in identity and "exit 1" in identity


def test_reuse_order_is_artifact_then_sealed_compile_then_compile() -> None:
    body = job()
    order = [body.index(name) for name in (
        "Restore the pinned engine artifact",
        "Restore the sealed compile for repackaging",
        "Compile only when no sealed compile exists",
        "Package the sealed compile in the pinned image",
        "Verify the engine and require the exact pin",
        "Save the sealed compile",
        "Save the pinned engine artifact",
        "Upload the Kit-pinned Unified engine",
    )]
    assert order == sorted(order)
    assert "key: " + ARTIFACT_KEY in step(body, "Restore the pinned engine artifact")
    compile_restore = step(body, "Restore the sealed compile for repackaging")
    assert "if: steps.artifact-cache.outputs.cache-hit != 'true'" in compile_restore
    assert "key: " + COMPILE_KEY in compile_restore
    assert ("restore-keys: |\n            plasma-openocd-compile-v1-armv7l-"
            "${{ steps.key.outputs.build_inputs_sha256 }}-") in compile_restore
    compile_step = step(body, "Compile only when no sealed compile exists")
    assert "steps.artifact-cache.outputs.cache-hit != 'true'" in compile_step
    assert "steps.compile-cache.outputs.cache-matched-key == ''" in compile_step
    assert 'bash scripts/build-plasma-openocd.sh "$RUNNER_TEMP/compile" "$ARCH"' in compile_step
    package = step(body, "Package the sealed compile in the pinned image")
    assert "if: steps.artifact-cache.outputs.cache-hit != 'true'" in package
    assert "bash scripts/package-plasma-openocd.sh" in package


def test_every_reuse_path_is_verified_and_must_equal_the_pin() -> None:
    verify = step(job(), "Verify the engine and require the exact pin")
    assert "if:" not in verify.split("run:", 1)[0]
    assert 'test "${#artifacts[@]}" -eq 1' in verify
    assert 'python scripts/openocd-runtime.py verify "$artifact" --sidecar "$artifact.sha256"' in verify
    assert "check-pin" in verify and PINS in verify


def test_only_main_push_or_manual_main_writes_the_caches() -> None:
    body = job()
    for name, key in (("Save the sealed compile", COMPILE_KEY),
                      ("Save the pinned engine artifact", ARTIFACT_KEY)):
        save = body.split("      - name: " + name + "\n", 1)[1].split("\n      - name:", 1)[0]
        assert "uses: actions/cache/save@v4" in save
        assert "github.event_name == 'push'" in save
        assert "github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main'" in save
        assert "key: " + key in save


def test_kit_ships_exactly_the_pinned_unified_engine() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")
    kit = workflow.split("\n  z2-ps-kit:\n", 1)[1]
    assert "pattern: plasma-openocd-*-linux-armv7l-${{ github.sha }}" in kit
    assert 'test "${#openocd_archives[@]}" -eq 1' in kit
    assert "check-pin" in kit and PINS in kit
    assert ("name: plasma-openocd-${{ steps.engine.outputs.engine_id }}-linux-armv7l-"
            "${{ github.sha }}") in job()
