from __future__ import annotations

import importlib.util
import json
import sys

import pytest

from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
RUNTIME_SCRIPT = ROOT / "scripts" / "ppu-runtime.py"
RELEASE_SCRIPT = ROOT / "scripts" / "ppu-release.py"
PRODUCT_RELEASE_SCRIPT = ROOT / "scripts" / "product-release.py"
PRODUCT_VERSION = json.loads((ROOT / "release" / "product.json").read_text(encoding="utf-8"))["product_version"]


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


runtime = _load(RUNTIME_SCRIPT, "ppu_runtime_release_test")
release = _load(RELEASE_SCRIPT, "ppu_release_test")
product_release = _load(PRODUCT_RELEASE_SCRIPT, "product_release_ppu_test")


def test_ppu_release_builds_and_verifies_linux_armv7l_artifact(tmp_path: Path) -> None:
    runtime_dir = tmp_path / "runtime"
    runtime.build_runtime(repo_root=ROOT, output_dir=runtime_dir)
    git_sha = "a" * 40

    artifact = release.build_ppu_release(
        repo_root=ROOT,
        runtime_dir=runtime_dir,
        output_dir=tmp_path / "releases",
        git_sha=git_sha,
        build_timestamp="2026-08-30T00:00:00Z",
    )

    assert artifact.is_file()
    assert artifact.name == f"plasma-ppu-{PRODUCT_VERSION}-{git_sha[:12]}-linux-armv7l.tar.gz"
    assert Path(str(artifact) + ".sha256").is_file()

    manifest = product_release.verify_release(
        artifact,
        extract_to=tmp_path / "verified",
        expect_role="ppu",
        expect_platform="linux",
        expect_architecture="armv7l",
    )
    assert manifest["role"] == "ppu"
    assert manifest["git_sha"] == git_sha
    assert manifest["target"] == "linux-armv7l"
    assert manifest["contracts"] == {"plasma_protocol": "3.3", "web_rest_api": "3"}


    # Both CI network consumers must use the same actual bytes. No producer
    # subprocess may run on this path, including on missing or stale input.
    sidecar = Path(str(artifact) + ".sha256")
    for phase in (1, 2):
        consumer = _load(ROOT / f"tools/qualification/ppu-network-phase{phase}-acceptance.py", f"phase{phase}_reuse")
        work = tmp_path / f"phase{phase}"
        work.mkdir()
        original_run = consumer._run
        def no_build(command, **kwargs):
            assert "scripts/ppu-release.py" not in command
            assert not ("scripts/ppu-runtime.py" in command and "build" in command)
            return original_run(command, **kwargs)
        consumer._run = no_build
        supplied = dict(release_artifact=artifact, release_sidecar=sidecar,
                        release_sha256=manifest["artifact_sha256"])
        result = consumer._build_release(ROOT, work, Path(sys.executable), git_sha, PRODUCT_VERSION, **supplied)
        assert artifact in result
        with pytest.raises(consumer.AcceptanceError, match="SHA-256 mismatch"):
            consumer._build_release(ROOT, tmp_path / "bad-hash", Path(sys.executable),
                                    git_sha, PRODUCT_VERSION, **dict(supplied, release_sha256="0" * 64))
        with pytest.raises(consumer.AcceptanceError, match="identity mismatch"):
            consumer._build_release(ROOT, tmp_path / "stale-source", Path(sys.executable),
                                    "b" * 40, PRODUCT_VERSION, **supplied)
        # Same 12-char release ID, different full SHA: verify manifest, not just filename.
        with pytest.raises(consumer.AcceptanceError, match="manifest source/digest mismatch"):
            consumer._build_release(ROOT, tmp_path / f"full-sha-{phase}", Path(sys.executable),
                                    "a" * 12 + "b" * 28, PRODUCT_VERSION, **supplied)
        with pytest.raises(consumer.AcceptanceError, match="missing or unsafe"):
            consumer._build_release(ROOT, tmp_path / "missing", Path(sys.executable),
                                    git_sha, PRODUCT_VERSION,
                                    **dict(supplied, release_artifact=tmp_path / "missing.tar.gz"))
        with pytest.raises(consumer.AcceptanceError, match="requires archive"):
            consumer._build_release(ROOT, tmp_path / "incomplete", Path(sys.executable),
                                    git_sha, PRODUCT_VERSION, release_artifact=artifact)
