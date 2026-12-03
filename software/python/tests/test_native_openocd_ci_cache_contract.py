"""Native ARMv7 CI scope and no duplicate OpenOCD binary build.

Use real temporary Git histories and execute the workflow's scope shell.
No OpenOCD build, network, device or product ARMv7 cache access is needed.
"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import textwrap

import pytest

ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = ".github/workflows/python-tests.yml"
NATIVE_TEST = "software/python/tests/test_swd_native_c_compilation.py"
SOURCE = (ROOT / WORKFLOW).read_text(encoding="utf-8")
JOB = SOURCE.split("\n  swd-openocd-native:\n", 1)[1]


def step(name: str) -> str:
    return JOB.split("      - name: " + name + "\n", 1)[1].split(
        "\n      - name:", 1
    )[0]


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(repo), *args], text=True, stderr=subprocess.PIPE
    ).strip()


def commit(repo: Path, path: str, content: str) -> str:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    git(repo, "add", path)
    git(repo, "commit", "-m", path)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def history(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.email", "ci@example.invalid")
    git(repo, "config", "user.name", "CI Scope Test")
    base = commit(repo, WORKFLOW, SOURCE)
    return repo, base


def scope(repo: Path, base: str, head: str, event: str) -> str:
    output = repo.parent / "output"
    summary = repo.parent / "summary"
    output.write_text("")
    summary.write_text("")
    script = textwrap.dedent(
        step("Scope ARMv7 native ABI checks").split("        run: |\n", 1)[1]
    )
    subprocess.run(
        ["bash", "-c", script], cwd=repo, check=True,
        env=dict(os.environ, BASE_SHA=base, PR_HEAD_SHA=head, EVENT_NAME=event,
                 GITHUB_OUTPUT=str(output), GITHUB_STEP_SUMMARY=str(summary)),
    )
    return output.read_text().strip()


@pytest.mark.parametrize("candidate_path,expected", [
    ("docs/unrelated.md", "false"),
    ("software/native/swd/probe.c", "true"),
    ("software/native/pin_router/probe.c", "true"),
    ("scripts/ci/inject-plasma-openocd5088-native.py", "true"),
    (NATIVE_TEST, "true"),
])
def test_synthetic_merge_ignores_unrelated_main_drift(
    history: tuple[Path, str], candidate_path: str, expected: str,
) -> None:
    repo, base = history
    git(repo, "checkout", "-b", "candidate")
    head = commit(repo, candidate_path, "candidate change\n")
    git(repo, "checkout", "main")
    commit(repo, "software/native/swd/main-only.c", "other PR\n")
    git(repo, "merge", "--no-ff", "candidate", "-m", "synthetic merge")
    assert scope(repo, base, head, "pull_request") == "required=" + expected


def test_push_and_unknown_base_fail_closed(history: tuple[Path, str]) -> None:
    repo, base = history
    head = commit(repo, "docs/unrelated.md", "doc\n")
    assert scope(repo, base, "", "push") == "required=false"
    assert scope(repo, "0" * 40, "", "push") == "required=true"
    assert scope(repo, base, "0" * 40, "pull_request") == "required=true"
    assert scope(repo, base, head, "pull_request") == "required=false"


def test_recipe_change_triggers_but_python_job_change_does_not(
    history: tuple[Path, str],
) -> None:
    repo, base = history
    unrelated = commit(repo, WORKFLOW, SOURCE.replace(
        "name: Python PS source tests", "name: Python PS source tests (updated)", 1))
    assert scope(repo, base, unrelated, "pull_request") == "required=false"
    native = commit(repo, WORKFLOW, SOURCE.replace(
        "timeout-minutes: 15", "timeout-minutes: 16", 1))
    assert scope(repo, unrelated, native, "pull_request") == "required=true"


def test_python_ci_never_builds_or_caches_openocd_executable() -> None:
    for forbidden in ("openocd-pinned", "./configure", "make -j",
                      "actions/cache/restore", "actions/cache/save",
                      "inject-plasma-openocd5088-native.py --openocd",
                      "src/openocd", "PLASMA_TEST_OPENOCD"):
        assert forbidden not in JOB
    compiler = step("Install ARMv7 cross compiler only")
    assert "gcc-arm-linux-gnueabihf" in compiler
    assert "autoconf" not in compiler
    arm = step("ARMv7 native v5 MMIO word width and DMB inspection")
    for required in ("arm-linux-gnueabihf-gcc", "arm-linux-gnueabihf-objdump",
                     "dmb", "ldr", "str", "plasma_swd_ps_mapping.c",
                     "current PL/AXI facts: UNPROVEN", "HIL: NOT_RUN"):
        assert required in arm
    assert "steps.scope.outputs.required == 'true'" in arm
    engine = (ROOT / ".github/workflows/plasma-openocd-engine.yml").read_text()
    assert "scripts/build-plasma-openocd.sh" in engine
    assert "scripts/openocd-runtime.py qualify" in engine
    release = (ROOT / ".github/workflows/z2-ps-release.yml").read_text()
    assert "Restore the pinned engine artifact" in release
    assert "Restore the sealed compile for repackaging" in release


def test_product_workflow_reuses_exact_release_cache_and_never_compiles_x86() -> None:
    engine = (ROOT / ".github/workflows/plasma-openocd-engine.yml").read_text()
    assert engine.count("architecture: [armv7l]") == 3
    assert "architecture: [x86_64" not in engine
    order = [engine.index(name) for name in (
        "Restore the pinned ARMv7 engine artifact",
        "Restore sealed ARMv7 compile by exact input identity",
        "Compile without cache (independent cold replica)",
        "Verify candidate and record actual reuse mode",
    )]
    assert order == sorted(order)
    assert "plasma-openocd-engine-artifact-v1-armv7l-" in engine
    assert "plasma-openocd-compile-v1-armv7l-${{ steps.key.outputs.build_inputs_sha256 }}-" in engine
    assert "steps.artifact-cache.outputs.cache-hit != 'true' && steps.compile-cache.outputs.cache-matched-key == ''" in engine
    assert "steps.key.outputs.pin_matches == 'true'" in engine
    assert "PINNED_ARTIFACT_REUSED" in engine and "SEALED_COMPILE_REUSED" in engine
    assert 'if [ "$mode_a" = COLD_COMPILE ] && [ "$mode_b" = COLD_COMPILE ]' in engine
    assert "no fresh independent reproducibility claim" in engine
    assert "needs: [build, compare]" in engine
    for name in ("Save independently verified sealed compile", "Save pinned ARMv7 artifact"):
        section = engine.split("      - name: " + name, 1)[1].split("\n      - name:", 1)[0]
        assert "github.ref == 'refs/heads/main'" in section
        assert "actions/cache/save@v4" in section


def test_fixed_x86_rpc_tool_is_independent_of_product_pins() -> None:
    rpc = SOURCE.split("      - name: Test real Tcl RPC using pinned Ubuntu x86 OpenOCD\n", 1)[1]
    rpc = rpc.split("\n      - name:", 1)[0]
    assert "version=0.12.0-1build2" in rpc
    assert "expected=a4af4cfc6f280c508d3053141f2cb5fdf05e0f06e3158fade4e1612bf260c317" in rpc
    assert "sha256sum --strict -c -" in rpc
    assert 'apt-get download "openocd:amd64=$version"' in rpc
    assert "grep -w dummy" in rpc
    assert "test_openocd_rpc_worker_real.py" in rpc
    assert "build-plasma-openocd.sh" not in rpc
    assert "plasma-openocd-engine-artifacts.json" not in rpc
