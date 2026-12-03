from __future__ import annotations

from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "z2-ps-release.yml"
BUILD_RECIPE = REPO_ROOT / "scripts" / "build-z2-python-runtime.sh"


def workflow_text() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def recipe_text() -> str:
    return BUILD_RECIPE.read_text(encoding="utf-8")


def test_cache_key_is_architecture_source_and_recipe_bound() -> None:
    text = workflow_text()
    assert 'Z2_PYTHON_CACHE_SCHEMA: "v1"' in text
    assert "armv7-ubuntu22.04" in text
    assert "env.Z2_PYTHON_VERSION" in text
    assert "env.Z2_PYTHON_SOURCE_SHA256" in text
    assert "hashFiles('scripts/build-z2-python-runtime.sh', 'scripts/z2-python-runtime.py')" in text
    assert "hashFiles('.github/workflows/z2-ps-release.yml'" not in text
    python_job = text.split("\n  z2-python-runtime:\n", 1)[1].split("\n  plasma-openocd-engine:\n", 1)[0]
    assert "restore-keys:" not in python_job


def test_build_recipe_is_an_explicit_cache_dependency() -> None:
    text = workflow_text()
    recipe = recipe_text()
    assert '- "scripts/build-z2-python-runtime.sh"' in text
    assert 'bash scripts/build-z2-python-runtime.sh "$RUNNER_TEMP/z2-python-artifact"' in text
    assert 'Z2_PYTHON_VERSION:?Z2_PYTHON_VERSION is required' in recipe
    assert 'Z2_PYTHON_SOURCE_SHA256:?Z2_PYTHON_SOURCE_SHA256 is required' in recipe
    assert '--env PYTHON_VERSION="$Z2_PYTHON_VERSION"' in recipe
    assert '--env PYTHON_SOURCE_SHA256="$Z2_PYTHON_SOURCE_SHA256"' in recipe
    assert "docker run --rm" in recipe
    assert "arm32v7/ubuntu:22.04" in recipe
    assert "./configure" in recipe
    assert "make -j2" in recipe
    assert "/repo/scripts/z2-python-runtime.py build" in recipe


def test_pull_requests_restore_but_cannot_publish_executable_cache() -> None:
    text = workflow_text()
    assert "uses: actions/cache/restore@v4" in text
    assert "uses: actions/cache/save@v4" in text
    assert "github.event_name == 'push'" in text
    assert "github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main'" in text
    assert "push:\n    branches:\n      - main" in text


def test_cache_hit_skips_only_build_not_verification() -> None:
    text = workflow_text()
    restore = text.index("Restore verified ARMv7 Python build cache")
    build = text.index("Build CPython against Ubuntu 22.04 ARMv7 userspace")
    verify = text.index("Verify Python artifact without executing ARM code on x86 host")
    fresh_install = text.index("Install Python artifact on fresh Ubuntu 22.04 ARMv7 userspace")
    save = text.index("Save verified ARMv7 Python build cache")
    upload = text.index("Upload qualified Plasma Python runtime candidate")

    assert restore < build < verify < fresh_install < save < upload
    assert "if: steps.z2-python-cache.outputs.cache-hit != 'true'" in text
    assert 'test -f "$artifact"' in text
    assert 'test -f "$artifact.sha256"' in text
    assert 'python scripts/z2-python-runtime.py verify "$artifact" --sidecar "$artifact.sha256"' in text
    assert '"/opt/plasma/python/${PYTHON_VERSION}/bin/python3" -c' in text


def test_cache_is_not_the_release_distribution_boundary() -> None:
    text = workflow_text()
    assert "actions/upload-artifact@v4" in text
    assert "plasma-z2-python-${{ env.Z2_PYTHON_VERSION }}-linux-armv7l-${{ github.sha }}" in text
    assert "actions/download-artifact@v4" in text
    assert "uses: ./.github/workflows/ppu-release.yml" in text
    assert "Verify and reuse canonical PPU release" in text
    assert "needs.ppu-release.outputs.archive_sha256" in text
    assert "python scripts/ppu-runtime.py build" not in text
    assert "python scripts/ppu-release.py" not in text
    producer = (REPO_ROOT / ".github/workflows/ppu-release.yml").read_text()
    assert producer.count("python scripts/ppu-runtime.py build") == 1
    assert producer.count("python scripts/ppu-release.py") == 1
    assert "  workflow_call:" in producer
    assert "  pull_request:" not in producer and "  push:" not in producer


def test_artifact_upload_paths_use_actions_expressions_not_shell_expansion() -> None:
    text = workflow_text()
    assert (
        "${{ runner.temp }}/z2-python-artifact/"
        "plasma-python-${{ env.Z2_PYTHON_VERSION }}-linux-armv7l.tar.gz"
    ) in text
    assert "plasma-python-$Z2_PYTHON_VERSION-linux-armv7l.tar.gz" not in text.split(
        "Upload qualified Plasma Python runtime candidate", 1
    )[1].split("z2-ps-kit:", 1)[0]


def test_formal_release_archives_complete_sets_on_swpc_from_trusted_main_only() -> None:
    """DEP-A06 (#1613): one SWPC job per existing release workflow, no new route.

    Text-only on purpose: this file also runs on a clean PYNQ-like Python."""
    import re

    bootstrap = REPO_ROOT / ".github" / "workflows" / "ppu-bootstrap.yml"
    expected = {WORKFLOW: ("z2-ps-kit", ["--member runtime", "plasma-z2-ps-kit-"]),
                bootstrap: ("factory-bundle", ["--member bootstrap", "--member diagnostic"])}
    for path, (producer, members) in expected.items():
        text = path.read_text(encoding="utf-8")
        assert text.count("runs-on: [self-hosted") == 1, path.name
        job = text.split("\n  swpc-release-archive:\n", 1)[1].split("\n\n  ", 1)[0]
        assert "    runs-on: [self-hosted, linux, x64, plasma-codex]\n" in job
        assert f"    needs: {producer}\n" in job
        producer_job = text.split(f"\n  {producer}:\n", 1)[1].split("\n    steps:\n", 1)[0]
        assert "    outputs:\n      identity: ${{ steps." in producer_job
        assert "github.ref == 'refs/heads/main' &&" in job
        assert "pull_request" not in job
        assert "    permissions:\n      contents: read\n" in job
        assert "persist-credentials: false" in job
        assert "upload-artifact" not in job
        assert "scripts/product-release.py archive" in job
        assert "--category releases" in job and "--target pynq-z2" in job
        assert '--source-commit "$GITHUB_SHA"' in job
        assert '--provenance run_id "$GITHUB_RUN_ID"' in job
        for member in members:
            assert member in job
        accepted = re.findall(r"--member (\w+) \S+ (\S+)", job)
        assert accepted and all(digest == "sidecar" for _kind, digest in accepted)
        # No privilege, custom root, deployment or deletion.
        for forbidden in ("sudo", "--root", "rm ", "plasmactl", "ssh ", "systemctl"):
            assert forbidden not in job
