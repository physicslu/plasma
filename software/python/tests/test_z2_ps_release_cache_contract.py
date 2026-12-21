from __future__ import annotations

from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "z2-ps-release.yml"
BUILD_RECIPE = REPO_ROOT / "scripts/build-z2-python-runtime.sh"


def workflow_text() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def recipe_text() -> str:
    return BUILD_RECIPE.read_text(encoding="utf-8")


def python_job() -> str:
    return workflow_text().split("\n  z2-python-runtime:\n", 1)[1].split("\n  plasma-openocd-engine:\n", 1)[0]


def env_pin(name: str) -> str:
    text = workflow_text()
    return text.split(f"\n  {name}: \"", 1)[1].split("\"", 1)[0]


def step(name: str) -> str:
    job = python_job()
    return job.split(f"      - name: {name}\n", 1)[1].split("\n      - ", 1)[0]


def test_formal_artifact_is_pinned_by_bytes_and_build_identity() -> None:
    """Build Once, Deploy Many (DSA-01 Q-02B-D): the Z2-installed artifact."""
    import hashlib
    import re

    assert env_pin("Z2_PYTHON_ARTIFACT_SHA256") == (
        "cc568c91572d26247b789d9579bda1f38e922e40dc21067b6ac843324a0ff7be")
    assert env_pin("Z2_PYTHON_TREE_SHA256SUMS") == (
        "0d6a5b6cde6b8038d32ce45d9c4105099e264640644b7022f48d5541840ef4b4")
    assert re.fullmatch(r"[1-9][0-9]+", env_pin("Z2_PYTHON_PRODUCER_RUN"))
    assert re.fullmatch(r"[0-9a-f]{40}", env_pin("Z2_PYTHON_PRODUCER_SHA"))
    assert env_pin("Z2_PYTHON_RELEASE_TAG").endswith(env_pin("Z2_PYTHON_ARTIFACT_SHA256")[:12])
    # A recipe edit without a re-pin fails here (and in the Python job right after
    # its reviewable candidate upload: test_unpinned_candidate_is_uploaded_then_refused).
    assert env_pin("Z2_PYTHON_BUILD_RECIPE_SHA256") == hashlib.sha256(BUILD_RECIPE.read_bytes()).hexdigest()


def test_unpinned_candidate_is_uploaded_then_refused() -> None:
    """DPS-03 R1: CI builds a reviewable candidate, then the job fails; never a Kit/cache/release input."""
    job = python_job()
    early = step("Prove clean-PYNQ bootstrap compatibility")
    assert early.count(" -k ") == 1 and "--deselect" not in early
    assert '-k "not test_formal_artifact_is_pinned_by_bytes_and_build_identity"' in early
    enforce = step("Enforce the pinned build identity")
    assert enforce.strip() == ("run: python -m pytest -q software/python/tests/test_z2_ps_release_cache_contract.py"
                               "::test_formal_artifact_is_pinned_by_bytes_and_build_identity")
    order = [job.index(f"      - name: {name}\n") for name in (
        "Verify Python artifact without executing ARM code on x86 host",
        "Verify and smoke Python artifact in isolated Ubuntu 22.04 ARMv7 userspace",
        "Upload qualified Plasma Python runtime candidate",
        "Enforce the pinned build identity",
        "Refuse an unpinned compile as a release input")]
    assert order == sorted(order)
    assert "continue-on-error" not in workflow_text()
    assert "if: always()" not in job
    kit = workflow_text().split("\n  z2-ps-kit:\n", 1)[1].split("\n    steps:\n", 1)[0]
    assert "z2-python-runtime" in kit.split("needs:", 1)[1].split("\n", 1)[0]


def test_identity_gate_rejects_unpinned_recipe_and_wrong_artifact_or_tree(tmp_path, monkeypatch) -> None:
    """Negative: a changed recipe, a wrong archive SHA-256 or a wrong tree identity fail the gate."""
    import pytest

    import hashlib

    module = __import__(__name__, fromlist=["_"])
    # A self-consistent baseline (recipe pin = recipe bytes) passes, whatever the live pin state.
    live = workflow_text()
    recipe_pin = env_pin("Z2_PYTHON_BUILD_RECIPE_SHA256")
    text = live.replace(f'Z2_PYTHON_BUILD_RECIPE_SHA256: "{recipe_pin}"',
                        f'Z2_PYTHON_BUILD_RECIPE_SHA256: "{hashlib.sha256(BUILD_RECIPE.read_bytes()).hexdigest()}"')
    monkeypatch.setattr(module, "workflow_text", lambda: text)
    test_formal_artifact_is_pinned_by_bytes_and_build_identity()
    for name in ("Z2_PYTHON_ARTIFACT_SHA256", "Z2_PYTHON_TREE_SHA256SUMS"):
        wrong = text.replace(f'{name}: "{env_pin(name)}"', f'{name}: "{"0" * 64}"')
        monkeypatch.setattr(module, "workflow_text", lambda wrong=wrong: wrong)
        with pytest.raises(AssertionError):
            test_formal_artifact_is_pinned_by_bytes_and_build_identity()
    monkeypatch.setattr(module, "workflow_text", lambda: text)
    edited = tmp_path / "recipe.sh"
    edited.write_bytes(BUILD_RECIPE.read_bytes() + b"# unpinned edit\n")
    monkeypatch.setattr(module, "BUILD_RECIPE", edited)
    with pytest.raises(AssertionError):
        test_formal_artifact_is_pinned_by_bytes_and_build_identity()


def test_only_build_inputs_select_a_compile() -> None:
    text = workflow_text()
    job = python_job()
    pin = step("Check the pinned build identity")
    assert "sha256sum scripts/build-z2-python-runtime.sh" in pin
    # Installer/package code is never a build input (#1703 recompiled for an installer-only edit).
    assert "z2-python-runtime.py" not in pin
    assert "hashFiles(" not in job
    assert "Z2_PYTHON_CACHE_SCHEMA" not in text
    assert "restore-keys:" not in job
    assert step("Build CPython against Ubuntu 22.04 ARMv7 userspace").startswith(
        "        if: steps.pin.outputs.pin_matches != 'true'\n")


def test_pinned_artifact_is_content_addressed_and_never_recompiled() -> None:
    key = "key: z2-python-artifact-v1-armv7l-${{ env.Z2_PYTHON_ARTIFACT_SHA256 }}"
    assert key in step("Restore the pinned ARMv7 Python artifact")
    assert key in step("Save the pinned ARMv7 Python artifact")
    fetch = step("Restore the pinned artifact by immutable producer or release")
    assert "steps.z2-python-cache.outputs.cache-hit != 'true'" in fetch
    assert '"push main $Z2_PYTHON_PRODUCER_SHA completed success"' in fetch
    assert 'gh run download "$Z2_PYTHON_PRODUCER_RUN"' in fetch
    assert 'gh release download "$Z2_PYTHON_RELEASE_TAG"' in fetch
    assert 'sha256sum --check --strict' in fetch
    assert "Z2_PYTHON_PINNED_ARTIFACT_UNAVAILABLE" in fetch and "exit 1" in fetch
    for forbidden in ("build-z2-python-runtime.sh", "gh release create", "gh release upload"):
        assert forbidden not in fetch


def test_pin_assertion_and_unpinned_compile_refusal() -> None:
    verify = step("Verify Python artifact without executing ARM code on x86 host")
    assert '"$archive" == "$Z2_PYTHON_ARTIFACT_SHA256"' in verify
    assert '"$tree" == "$Z2_PYTHON_TREE_SHA256SUMS"' in verify
    assert "Z2_PYTHON_PIN_MISMATCH" in verify
    save = step("Save the pinned ARMv7 Python artifact")
    assert "steps.pin.outputs.pin_matches == 'true'" in save
    refuse = step("Refuse an unpinned compile as a release input")
    assert refuse.startswith("        if: steps.pin.outputs.pin_matches != 'true'\n")
    assert "Z2_PYTHON_PIN_UPDATE_REQUIRED" in refuse and "exit 1" in refuse
    job = python_job()
    assert job.index("Upload qualified Plasma Python runtime candidate") < job.index(
        "Refuse an unpinned compile as a release input")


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


def test_recipe_ships_a_runtime_only_tree() -> None:
    """DPS-03 R1: the PPU runs this tree; build/test/GUI/pip members are not shipped."""
    recipe = recipe_text()
    assert "--with-ensurepip=no" in recipe and "--with-ensurepip=install" not in recipe
    for member in ('"$lib/test"', '"$lib/idlelib"', '"$lib/tkinter"', '"$lib/turtledemo"',
                   '"$lib/lib2to3"', '"$lib/ensurepip"', 'libpython${minor}.a', '_test*.so', '*.opt-[12].pyc'):
        assert member in recipe, member
    assert 'strip --strip-unneeded "$root/bin/python${minor}" "$lib"/lib-dynload/*.so' in recipe
    # lib-dynload extensions, headers and plain bytecode stay; pruning precedes the probe and the build.
    assert 'rm -rf "$lib/lib-dynload"' not in recipe and '"$root/include"' not in recipe
    assert recipe.index("strip --strip-unneeded") < recipe.index("import ssl,sqlite3,urllib.request")
    assert recipe.index("import ssl,sqlite3,urllib.request") < recipe.index("/repo/scripts/z2-python-runtime.py build")


def test_pull_requests_restore_but_cannot_publish_executable_cache() -> None:
    text = workflow_text()
    assert "uses: actions/cache/restore@v4" in text
    assert "uses: actions/cache/save@v4" in text
    assert "github.event_name == 'push'" in text
    assert "github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main'" in text
    assert "push:\n    branches:\n      - main" in text


def test_restore_skips_only_build_not_verification() -> None:
    text = workflow_text()
    order = [text.index(name) for name in (
        "Check the pinned build identity",
        "Restore the pinned ARMv7 Python artifact",
        "Restore the pinned artifact by immutable producer or release",
        "Build CPython against Ubuntu 22.04 ARMv7 userspace",
        "Verify Python artifact without executing ARM code on x86 host",
        "Verify and smoke Python artifact in isolated Ubuntu 22.04 ARMv7 userspace",
        "Save the pinned ARMv7 Python artifact",
        "Upload qualified Plasma Python runtime candidate",
    )]
    assert order == sorted(order)
    for name in ("Verify Python artifact without executing ARM code on x86 host",
                 "Verify and smoke Python artifact in isolated Ubuntu 22.04 ARMv7 userspace"):
        assert "        if:" not in step(name).split("\n", 2)[1]
    assert 'test -f "$artifact"' in text
    assert 'test -f "$artifact.sha256"' in text
    assert 'python scripts/z2-python-runtime.py verify "$artifact" --sidecar "$artifact.sha256"' in text
    assert '[verified["python_path"], "-I", "-B", "-c"' in text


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


def test_exact_kit_clean_install_is_an_artifact_publication_gate() -> None:
    text = workflow_text()
    step_name = "Clean ARMv7 installation acceptance of the exact Z2 kit (offline)"
    assert text.index("Assemble source-tree-independent Z2 PS kit") < text.index(step_name)
    assert text.index(step_name) < text.index("Upload complete Z2 PS release candidate kit")
    acceptance = text.split(f"      - name: {step_name}\n", 1)[1].split("\n      - ", 1)[0]
    assert "--network none" in acceptance
    assert "steps.kit.outputs.kit" in acceptance
    assert "z2_kit_clean_install.py" in acceptance
    assert "continue-on-error" not in acceptance
    assert [line.strip() for line in acceptance.splitlines() if line.strip().startswith("if:")] == [
        "if: inputs.candidate_build_sha == ''"]
    assert "inputs.candidate_build_sha == '' && github.ref == 'refs/heads/main'" in text
    assert text.count('- "software/python/tests/z2_kit_clean_install.py"') == 2
