"""Native ARMv7 CI scope and no duplicate OpenOCD binary build.

Use real temporary Git histories and execute the workflow's scope shell.
No OpenOCD build, network, device or product ARMv7 cache access is needed.
"""
from __future__ import annotations

import json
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
    assert "uses: ./.github/workflows/plasma-openocd-engine.yml" in release
    assert 'bash scripts/build-plasma-openocd.sh "$RUNNER_TEMP/compile"' not in release


def test_product_workflow_reuses_exact_release_cache_and_never_compiles_x86() -> None:
    engine = (ROOT / ".github/workflows/plasma-openocd-engine.yml").read_text()
    assert engine.count("architecture: [armv7l]") == 3
    assert "architecture: [x86_64" not in engine
    order = [engine.index(name) for name in (
        "Restore the pinned ARMv7 engine artifact",
        "Restore qualified ARMv7 artifact by immutable pin",
        "Restore sealed ARMv7 compile by exact input identity",
        "Compile ARMv7 on cold miss or explicit reproducibility",
        "Verify candidate and record actual reuse mode",
    )]
    assert order == sorted(order)
    assert "plasma-openocd-engine-artifact-v1-armv7l-" in engine
    assert "plasma-openocd-compile-v1-armv7l-${{ steps.key.outputs.build_inputs_sha256 }}-" in engine
    assert "steps.qualified-artifact.outputs.restored != 'true'" in engine
    assert "steps.compile-cache.outputs.cache-matched-key == ''" in engine
    assert "steps.key.outputs.pin_matches == 'true'" in engine
    assert "PINNED_ARTIFACT_REUSED" in engine and "SEALED_COMPILE_REUSED" in engine
    assert 'test "$mode_a" = COLD_COMPILE' in engine
    assert 'test "$mode_b" = COLD_COMPILE' in engine
    assert 'test ! -e "$secondary"' in engine
    assert "replica: ${{ fromJSON(needs.scope.outputs.replicas) }}" in engine
    assert engine.count("needs.scope.outputs.force_repro != 'true'") == 3
    assert "no fresh independent reproducibility claim" in engine
    assert "needs: [scope, build, compare]" in engine
    for name in ("Save pin-verified sealed compile", "Save pinned ARMv7 artifact"):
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


ENGINE_WORKFLOW = (ROOT / ".github/workflows/plasma-openocd-engine.yml").read_text()
ENGINE_SPEC = "release/plasma-openocd-engine.json"
RECIPE = "scripts/build-plasma-openocd.sh"


def engine_step(name: str) -> str:
    section = ENGINE_WORKFLOW.split("      - name: " + name + "\n", 1)[1]
    run = section.split("        run: |\n", 1)[1]
    lines = []
    for line in run.splitlines():
        if line.strip() and not line.startswith(" " * 10):
            break
        lines.append(line)
    return textwrap.dedent("\n".join(lines)) + "\n"


def replica_policy(repo: Path, event: str, base: str, head: str, request: bool = False) -> dict:
    output = repo.parent / "replica-output"
    output.write_text("")
    subprocess.run(["bash", "-c", engine_step("Decide ARMv7 replica policy")],
                   cwd=repo, check=True,
                   env=dict(os.environ, EVENT_NAME=event, BASE_SHA=base, PR_HEAD_SHA=head,
                            REQUEST_REPRO=str(request).lower(), GITHUB_OUTPUT=str(output)))
    return dict(line.split("=", 1) for line in output.read_text().splitlines())


@pytest.fixture
def engine_history(history: tuple[Path, str]) -> tuple[Path, str, dict]:
    repo, _ = history
    spec = json.loads((ROOT / ENGINE_SPEC).read_text())
    commit(repo, ENGINE_SPEC, json.dumps(spec))
    base = commit(repo, RECIPE, "# baseline recipe\n")
    return repo, base, spec


@pytest.mark.parametrize("change,expected", [
    ("native", False), ("test", False), ("admission", False),
    ("packaging", False), ("qualification", False), ("x86-image", False),
    ("upstream", False), ("arm-image", False), ("apt", False),
    ("flags", False), ("recipe", False),
])
def test_replica_policy_on_actual_synthetic_merge(engine_history, change, expected) -> None:
    repo, base, spec = engine_history
    git(repo, "checkout", "-b", "candidate")
    if change in ("native", "test", "admission", "recipe"):
        path = {"native": "software/native/swd/probe.c",
                "test": "software/python/tests/probe.py",
                "admission": "scripts/z2/plasma_swd_site_admission.py",
                "recipe": RECIPE}[change]
        head = commit(repo, path, "changed\n")
    else:
        if change in ("packaging", "qualification"):
            spec[change]["probe"] = "delta"
        elif change == "upstream":
            spec["upstream"]["commit"] = "a" * 40
        elif change in ("x86-image", "arm-image"):
            arch = "x86_64" if change == "x86-image" else "armv7l"
            spec["compile"]["images"][arch] += "-changed"
        elif change == "apt":
            spec["compile"]["apt_packages"].append("probe")
        elif change == "flags":
            spec["compile"]["cflags"] += " -O3"
        head = commit(repo, ENGINE_SPEC, json.dumps(spec))
    git(repo, "checkout", "main")
    commit(repo, "docs/unrelated-main.md", "other merged work\n")
    git(repo, "merge", "--no-ff", "candidate", "-m", "synthetic merge")
    policy = replica_policy(repo, "pull_request", base, head)
    assert json.loads(policy["replicas"]) == (["a", "b"] if expected else ["a"])
    assert policy["force_repro"] == str(expected).lower()
    # PR/push never request a second replica, even on changed toolchain inputs.
    pushed = replica_policy(repo, "push", base, "")
    assert pushed["replicas"] == '["a"]' and pushed["force_repro"] == "false"
    if change in ("native", "admission", "recipe", "upstream", "arm-image", "apt", "flags"):
        assert policy["qualification"] == "true"


def test_replica_policy_explicit_dispatch_and_unknown_pr(engine_history) -> None:
    repo, base, _ = engine_history
    assert replica_policy(repo, "workflow_dispatch", "", "", True) == {
        "replicas": '["a","b"]', "force_repro": "true", "qualification": "true"}
    assert replica_policy(repo, "workflow_dispatch", "", "", False) == {
        "replicas": '["a"]', "force_repro": "false", "qualification": "true"}
    unknown = replica_policy(repo, "pull_request", base, "0" * 40)
    assert unknown == {"replicas": '["a"]', "force_repro": "false", "qualification": "true"}
    assert replica_policy(repo, "push", base, "", True)["replicas"] == '["a"]'
    assert replica_policy(repo, "pull_request", base, base, True)["replicas"] == '["a"]'


@pytest.mark.parametrize("force,mode_a,mode_b,same,ok", [
    (False, "PINNED_ARTIFACT_REUSED", None, True, True),
    (False, "QUALIFIED_ARTIFACT_REUSED", None, True, True),
    (True, "QUALIFIED_ARTIFACT_REUSED", "COLD_COMPILE", True, False),
    (False, "SEALED_COMPILE_REUSED", None, True, True),
    (False, "COLD_COMPILE", None, True, True),
    (False, "COLD_COMPILE", "COLD_COMPILE", True, False),
    (True, "COLD_COMPILE", "COLD_COMPILE", True, True),
    (True, "COLD_COMPILE", None, True, False),
    (True, "PINNED_ARTIFACT_REUSED", "COLD_COMPILE", True, False),
    (True, "COLD_COMPILE", "SEALED_COMPILE_REUSED", True, False),
    (True, "COLD_COMPILE", "COLD_COMPILE", False, False),
])
def test_compare_requires_independent_outputs_only_when_requested(
    tmp_path, force, mode_a, mode_b, same, ok,
) -> None:
    # Exercise the actual workflow shell policy with a stand-in verifier.
    # Real artifact verification/check-pin is independently tested in v3.
    fake = tmp_path / "bin"
    fake.mkdir()
    python = fake / "python"
    python.write_text("#!/bin/sh\nprintf '%s\\n' \"$2\" >> \"$VERIFY_TRACE\"\nexit 0\n")
    python.chmod(0o755)
    trace = tmp_path / "trace"
    out = tmp_path / "output"
    for replica, mode in (("a", mode_a), ("b", mode_b)):
        if mode is None:
            continue
        directory = tmp_path / "repro" / f"plasma-openocd-armv7l-{replica}"
        directory.mkdir(parents=True)
        artifact = directory / "plasma-openocd-test-linux-armv7l.tar.gz"
        artifact.write_bytes(b"same" if same or replica == "a" else b"different")
        Path(str(artifact) + ".sha256").write_text("stand-in\n")
        (directory / "build-mode.txt").write_text(mode + "\n")
    result = subprocess.run(
        ["bash", "-c", engine_step("Verify pinned primary and any required independent replica")],
        env=dict(os.environ, PATH=f"{fake}:{os.environ['PATH']}", ARCH="armv7l",
                 FORCE_REPRO=str(force).lower(), RUNNER_TEMP=str(tmp_path),
                 GITHUB_OUTPUT=str(out), VERIFY_TRACE=str(trace)),
        capture_output=True, text=True)
    assert (result.returncode == 0) is ok, result.stderr
    if ok:
        assert trace.read_text().splitlines() == ["verify", "check-pin"] * (2 if force else 1)
        assert ("cold=true" in out.read_text()) == (mode_a == "COLD_COMPILE")
        assert ("independent cold replicas identical" in result.stdout) is force


def _compile_identity(work: Path) -> dict:
    import sys
    output = work / "key-output"
    output.write_text("")
    bin_dir = work.parent / "bin"
    bin_dir.mkdir(exist_ok=True)
    if not (bin_dir / "python").exists():
        (bin_dir / "python").symlink_to(sys.executable)
    subprocess.run(["bash", "-c", engine_step("Compile identity (cache key, known before building)")],
                   cwd=work, check=True,
                   env=dict(os.environ, ARCH="armv7l", GITHUB_OUTPUT=str(output),
                            PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}"))
    return dict(line.split("=", 1) for line in output.read_text().splitlines())


def test_pinned_artifact_with_another_admission_is_never_reused(tmp_path) -> None:
    """#1817 P1: build_inputs exclude the packaged admission, so the pinned
    artifact may be reused only when the source admission is the pinned one.
    A changed admission repacks the reused compile (no recompile) and then
    fails the exact pin check instead of shipping the old admission."""
    work = tmp_path / "work"
    (work / "scripts/z2").mkdir(parents=True)
    (work / "release").mkdir()
    (work / "scripts/openocd-runtime.py").symlink_to(ROOT / "scripts/openocd-runtime.py")
    for rel in ("release/plasma-openocd-engine.json", "release/plasma-openocd-engine-artifacts.json",
                "scripts/z2/plasma_swd_site_admission.py"):
        (work / rel).write_bytes((ROOT / rel).read_bytes())
    assert _compile_identity(work)["pin_matches"] == "true"
    admission = work / "scripts/z2/plasma_swd_site_admission.py"
    admission.write_text(admission.read_text() + "# moved Root path\n")
    identity = _compile_identity(work)
    assert identity["pin_matches"] == "false"
    pins = json.loads((ROOT / "release/plasma-openocd-engine-artifacts.json").read_text())
    assert identity["build_inputs_sha256"] == pins["artifacts"]["armv7l"]["build_inputs_sha256"]
    for name in ("Restore the pinned ARMv7 engine artifact",
                 "Restore qualified ARMv7 artifact by immutable pin"):
        section = ENGINE_WORKFLOW.split("      - name: " + name, 1)[1].split("\n      - name:", 1)[0]
        assert "steps.key.outputs.pin_matches == 'true'" in section
    compile_restore = ENGINE_WORKFLOW.split(
        "      - name: Restore sealed ARMv7 compile by exact input identity", 1)[1].split("\n      - name:", 1)[0]
    assert "pin_matches" not in compile_restore and "build_inputs_sha256" in compile_restore
