"""Native OpenOCD CI scope and exact host-cache contracts.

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
        step("Scope native OpenOCD source build").split("        run: |\n", 1)[1]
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
        "timeout-minutes: 45", "timeout-minutes: 46", 1))
    assert scope(repo, unrelated, native, "pull_request") == "required=true"


def test_cache_is_exact_host_source_and_recipe_bound() -> None:
    key = step("Resolve exact native host binary cache identity")
    for value in ("OPENOCD_SHA", "RUNNER_OS", "RUNNER_ARCH", "ImageVersion",
                  "git ls-tree HEAD software/native/swd software/native/pin_router",
                  "scripts/ci/inject-plasma-openocd5088-native.py",
                  "swd-openocd-native:", "gcc --version", "dpkg-query", "sha256sum"):
        assert value in key
    restore = step("Restore exact native host binary cache")
    assert "actions/cache/restore@v4" in restore
    assert "native-openocd-host-v1-" in restore
    assert "restore-keys:" not in restore
    assert "steps.native-key.outputs.digest" in restore
    assert "armv7l" not in restore


def test_hit_skips_build_not_verification_and_only_main_saves() -> None:
    build = step("Configure and build exact-source native OpenOCD")
    assert "steps.native-cache.outputs.cache-hit != 'true'" in build
    assert "readelf -h src/openocd" in build
    verify = step("Verify and select exact native host binary")
    assert "sha256sum --strict -c" in verify and "readelf -h" in verify
    for name in ("ARMv7 native v5 MMIO word width and DMB inspection",
                 "Verify selectable SWD adapter but no unowned device admission"):
        assert "steps.scope.outputs.required == 'true'" in step(name)
        assert "native-cache.outputs.cache-hit" not in step(name)
    save = step("Save validated native host binary cache")
    assert "success()" in save and "cache-hit != 'true'" in save
    assert "github.event_name == 'push'" in save
    assert "github.ref == 'refs/heads/main'" in save
    assert "actions/cache/save@v4" in save
    assert "steps.native-key.outputs.digest" in save
