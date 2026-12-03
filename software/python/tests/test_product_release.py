from __future__ import annotations

import importlib.util
import json
import os
import stat
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest


REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts" / "product-release.py"
spec = importlib.util.spec_from_file_location("product_release", SCRIPT)
assert spec is not None and spec.loader is not None
product_release = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = product_release
spec.loader.exec_module(product_release)

PRODUCT_VERSION = json.loads(
    (REPO_ROOT / "release" / "product.json").read_text(encoding="utf-8")
)["product_version"]
GIT_SHA = "0123456789abcdef0123456789abcdef01234567"
BUILD_TIMESTAMP = "2026-08-30T00:00:00Z"


def make_runtime(tmp_path: Path, *, name: str = "runtime") -> Path:
    runtime = tmp_path / name
    (runtime / "bin").mkdir(parents=True)
    (runtime / "bin" / "plasma-runtime.txt").write_text("runtime payload\n", encoding="utf-8")
    return runtime


def make_defaults(tmp_path: Path) -> Path:
    defaults = tmp_path / "defaults"
    defaults.mkdir()
    (defaults / "plasma-defaults.json").write_text('{"mode":"product"}\n', encoding="utf-8")
    return defaults


def test_source_product_descriptor_matches_embedded_release_contract() -> None:
    descriptor = product_release._load_product_descriptor(REPO_ROOT)

    assert descriptor["product"] == "plasma"
    assert descriptor["product_version"] == PRODUCT_VERSION
    assert descriptor["role_contracts"] == product_release.ROLE_CONTRACTS


def test_build_and_verify_linux_control_station_tar_gz_with_clean_extraction(
    tmp_path: Path,
) -> None:
    runtime = make_runtime(tmp_path)
    defaults = make_defaults(tmp_path)
    output = tmp_path / "out"

    artifact = product_release.build_release(
        repo_root=REPO_ROOT,
        runtime_dir=runtime,
        config_defaults_dir=defaults,
        output_dir=output,
        role="control-station",
        platform_name="linux",
        architecture="x86_64",
        git_sha=GIT_SHA,
        build_timestamp=BUILD_TIMESTAMP,
    )

    assert artifact.name == (
        f"plasma-control-station-{PRODUCT_VERSION}-{GIT_SHA[:12]}-linux-x86_64.tar.gz"
    )
    assert Path(str(artifact) + ".sha256").is_file()

    clean = tmp_path / "clean"
    result = product_release.verify_release(
        artifact,
        extract_to=clean,
        expect_role="control-station",
        expect_platform="linux",
        expect_architecture="x86_64",
        expect_version=PRODUCT_VERSION,
    )

    extracted = clean / "plasma-release"
    assert (extracted / "runtime" / "bin" / "plasma-runtime.txt").read_text(
        encoding="utf-8"
    ) == "runtime payload\n"
    assert (extracted / "config" / "defaults" / "plasma-defaults.json").is_file()
    manifest = json.loads((extracted / "release.json").read_text(encoding="utf-8"))
    assert manifest["archive_format"] == "tar.gz"
    assert manifest["components"] == product_release._component_versions(
        REPO_ROOT, "control-station"
    )
    assert manifest["contracts"] == {"web_rest_api": "3"}
    assert result["artifact_sha256"] == product_release._sha256_file(artifact)

    sums = (extracted / "SHA256SUMS").read_text(encoding="utf-8")
    assert "  release.json\n" in sums
    assert "  runtime/bin/plasma-runtime.txt\n" in sums


def test_windows_control_station_uses_zip_and_normalizes_amd64(tmp_path: Path) -> None:
    artifact = product_release.build_release(
        repo_root=REPO_ROOT,
        runtime_dir=make_runtime(tmp_path),
        output_dir=tmp_path / "out",
        role="control-station",
        platform_name="windows",
        architecture="AMD64",
        git_sha=GIT_SHA,
        build_timestamp=BUILD_TIMESTAMP,
    )

    assert artifact.name == (
        f"plasma-control-station-{PRODUCT_VERSION}-{GIT_SHA[:12]}-windows-x86_64.zip"
    )
    result = product_release.verify_release(
        artifact,
        expect_role="control-station",
        expect_platform="windows",
        expect_architecture="AMD64",
    )
    assert result["archive_format"] == "zip"
    assert result["target"] == "windows-x86_64"


def test_ppu_release_has_ppu_contracts_and_python_component_only(tmp_path: Path) -> None:
    artifact = product_release.build_release(
        repo_root=REPO_ROOT,
        runtime_dir=make_runtime(tmp_path),
        output_dir=tmp_path / "out",
        role="ppu",
        platform_name="linux",
        architecture="armv7l",
        git_sha=GIT_SHA,
        build_timestamp=BUILD_TIMESTAMP,
    )

    result = product_release.verify_release(artifact)
    assert result["components"] == product_release._component_versions(REPO_ROOT, "ppu")
    assert result["contracts"] == {
        "plasma_protocol": "3.3",
        "web_rest_api": "3",
    }


def test_same_version_different_source_sha_produce_distinct_artifact_names(tmp_path: Path) -> None:
    runtime = make_runtime(tmp_path)
    first_sha = "1" * 40
    second_sha = "2" * 40

    first = product_release.build_release(
        repo_root=REPO_ROOT,
        runtime_dir=runtime,
        output_dir=tmp_path / "out",
        role="ppu",
        platform_name="linux",
        architecture="armv7l",
        git_sha=first_sha,
        build_timestamp=BUILD_TIMESTAMP,
    )
    second = product_release.build_release(
        repo_root=REPO_ROOT,
        runtime_dir=runtime,
        output_dir=tmp_path / "out",
        role="ppu",
        platform_name="linux",
        architecture="armv7l",
        git_sha=second_sha,
        build_timestamp=BUILD_TIMESTAMP,
    )

    assert first.name != second.name
    assert f"-{first_sha[:12]}-" in first.name
    assert f"-{second_sha[:12]}-" in second.name


def test_unsupported_target_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(product_release.ReleaseError, match="unsupported release target"):
        product_release.build_release(
            repo_root=REPO_ROOT,
            runtime_dir=make_runtime(tmp_path),
            output_dir=tmp_path / "out",
            role="control-station",
            platform_name="windows",
            architecture="arm64",
            git_sha=GIT_SHA,
            build_timestamp=BUILD_TIMESTAMP,
        )


@pytest.mark.parametrize(
    "relative",
    [
        Path(".env"),
        Path("node_modules/pkg/index.js"),
        Path("tests/test_runtime.py"),
        Path("nested/.git/config"),
    ],
)
def test_build_rejects_non_product_payload_paths(tmp_path: Path, relative: Path) -> None:
    runtime = tmp_path / "runtime"
    path = runtime / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("should not ship\n", encoding="utf-8")

    with pytest.raises(product_release.ReleaseError):
        product_release.build_release(
            repo_root=REPO_ROOT,
            runtime_dir=runtime,
            output_dir=tmp_path / "out",
            role="ppu",
            platform_name="linux",
            architecture="armv7l",
            git_sha=GIT_SHA,
            build_timestamp=BUILD_TIMESTAMP,
        )


@pytest.mark.parametrize("relative", ["CON.txt", "bad:name.txt", "trailing."])
def test_canonical_path_rejects_windows_nonportable_names(relative: str) -> None:
    with pytest.raises(product_release.ReleaseError):
        product_release._validate_relative_posix_path(relative)


def test_build_rejects_casefold_path_collision(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    upper = runtime / "Alpha.txt"
    lower = runtime / "alpha.txt"
    upper.write_text("A\n", encoding="utf-8")
    lower.write_text("a\n", encoding="utf-8")

    if upper.samefile(lower):
        pytest.skip("filesystem is case-insensitive; distinct casefold collision cannot be constructed")

    with pytest.raises(product_release.ReleaseError, match="cross-platform path collision"):
        product_release.build_release(
            repo_root=REPO_ROOT,
            runtime_dir=runtime,
            output_dir=tmp_path / "out",
            role="ppu",
            platform_name="linux",
            architecture="armv7l",
            git_sha=GIT_SHA,
            build_timestamp=BUILD_TIMESTAMP,
        )


def test_build_refuses_to_overwrite_immutable_output(tmp_path: Path) -> None:
    runtime = make_runtime(tmp_path)
    kwargs = {
        "repo_root": REPO_ROOT,
        "runtime_dir": runtime,
        "output_dir": tmp_path / "out",
        "role": "ppu",
        "platform_name": "linux",
        "architecture": "armv7l",
        "git_sha": GIT_SHA,
        "build_timestamp": BUILD_TIMESTAMP,
    }
    product_release.build_release(**kwargs)

    with pytest.raises(product_release.ReleaseError, match="refusing to overwrite"):
        product_release.build_release(**kwargs)


def test_verify_detects_outer_archive_hash_mismatch(tmp_path: Path) -> None:
    artifact = product_release.build_release(
        repo_root=REPO_ROOT,
        runtime_dir=make_runtime(tmp_path),
        output_dir=tmp_path / "out",
        role="ppu",
        platform_name="linux",
        architecture="armv7l",
        git_sha=GIT_SHA,
        build_timestamp=BUILD_TIMESTAMP,
    )
    artifact.write_bytes(artifact.read_bytes() + b"tamper")

    with pytest.raises(product_release.ReleaseError, match="archive SHA-256 mismatch"):
        product_release.verify_release(artifact)


def test_verify_tree_detects_inner_payload_hash_mismatch(tmp_path: Path) -> None:
    artifact = product_release.build_release(
        repo_root=REPO_ROOT,
        runtime_dir=make_runtime(tmp_path),
        output_dir=tmp_path / "out",
        role="control-station",
        platform_name="linux",
        architecture="x86_64",
        git_sha=GIT_SHA,
        build_timestamp=BUILD_TIMESTAMP,
    )
    extracted = tmp_path / "manual-extract"
    product_release._extract_archive(artifact, extracted)
    root = extracted / "plasma-release"
    (root / "runtime" / "bin" / "plasma-runtime.txt").write_text(
        "tampered payload\n", encoding="utf-8"
    )

    with pytest.raises(product_release.ReleaseError, match="file SHA-256 mismatch"):
        product_release._verify_tree_hashes(root)


def test_verify_rejects_archive_path_traversal_before_extraction(tmp_path: Path) -> None:
    artifact = tmp_path / "malicious.zip"
    with zipfile.ZipFile(artifact, "w") as archive:
        archive.writestr("../escape.txt", "escape")
    product_release._write_archive_sidecar(artifact)

    with pytest.raises(product_release.ReleaseError, match="unsafe release path"):
        product_release.verify_release(artifact)


def test_verify_rejects_windows_drive_or_ads_style_member(tmp_path: Path) -> None:
    artifact = tmp_path / "malicious-windows.zip"
    with zipfile.ZipFile(artifact, "w") as archive:
        archive.writestr("plasma-release/C:/escape.txt", "escape")
    product_release._write_archive_sidecar(artifact)

    with pytest.raises(product_release.ReleaseError, match="not Windows-portable"):
        product_release.verify_release(artifact)


def test_verify_rejects_cross_platform_archive_case_collision(tmp_path: Path) -> None:
    artifact = tmp_path / "collision.zip"
    with zipfile.ZipFile(artifact, "w") as archive:
        archive.writestr("plasma-release/runtime/Alpha.txt", "A")
        archive.writestr("plasma-release/runtime/alpha.txt", "a")
    product_release._write_archive_sidecar(artifact)

    with pytest.raises(product_release.ReleaseError, match="cross-platform archive path collision"):
        product_release.verify_release(artifact)


@pytest.mark.skipif(os.name != "posix", reason="SWPC archive publication requires POSIX locking and file modes")
def test_swpc_archive_preserves_and_reuses_verified_bytes(tmp_path):
    src = tmp_path / "source"
    src.mkdir()
    a = src / "runtime.tar.gz"
    a.write_bytes(b"runtime one")
    product_release._write_archive_sidecar(a)
    b = src / "fpga.zip"
    b.write_bytes(b"fpga")
    digest = product_release._sha256_file(b)
    (tmp_path / "deploy").mkdir()
    kwargs = dict(root=tmp_path / "deploy", category="recovery",
                  release_id=f"{PRODUCT_VERSION}-{GIT_SHA[:12]}",
                  target="pynq-z2", source_commit=GIT_SHA,
                  members=[("runtime", a, "sidecar"), ("fpga", b, digest)])
    first = product_release.archive_artifacts(**kwargs)
    second = product_release.archive_artifacts(**kwargs)
    assert first == second
    manifest = Path(first["manifest"])
    assert manifest.is_file()
    assert product_release._sha256_file(manifest) == first["manifest_sha256"]
    directory = manifest.parent.parent
    for member in first["artifacts"]:
        stored = directory / member["path"]
        assert product_release._sha256_file(stored) == member["sha256"]
        assert product_release._verify_archive_sidecar(
            stored, Path(str(stored) + ".sha256")) == member["sha256"]
    assert a.read_bytes() == b"runtime one" and b.read_bytes() == b"fpga"
    a.write_bytes(b"runtime two")
    product_release._write_archive_sidecar(a)
    third = product_release.archive_artifacts(**kwargs)
    assert third["manifest"] != first["manifest"]
    assert manifest.is_file()
    assert len(list((directory / "fpga").glob("*/*.zip"))) == 1


def test_swpc_archive_rejects_missing_tampered_and_unsafe_input(tmp_path):
    a = tmp_path / "runtime.tar.gz"
    a.write_bytes(b"original")
    product_release._write_archive_sidecar(a)
    (tmp_path / "deploy").mkdir()
    kwargs = dict(root=tmp_path / "deploy", category="recovery",
                  release_id=f"{PRODUCT_VERSION}-{GIT_SHA[:12]}",
                  target="pynq-z2", source_commit=GIT_SHA,
                  members=[("runtime", a, "sidecar")])
    a.write_bytes(b"changed")
    with pytest.raises(product_release.ReleaseError, match="SHA-256 mismatch"):
        product_release.archive_artifacts(**kwargs)
    assert not any(kwargs["root"].iterdir())
    a.unlink()
    with pytest.raises(product_release.ReleaseError, match="invalid artifact"):
        product_release.archive_artifacts(**kwargs)
    a.write_bytes(b"original")
    with pytest.raises(product_release.ReleaseError, match="target"):
        product_release.archive_artifacts(**{**kwargs, "target": "../unsafe"})
    assert not any(kwargs["root"].iterdir())


@pytest.mark.skipif(os.name != "posix", reason="SWPC archive publication requires POSIX locking and file modes")
def test_swpc_archive_does_not_overwrite_corrupted_stored_bytes(tmp_path):
    a = tmp_path / "runtime.tar.gz"
    a.write_bytes(b"original")
    product_release._write_archive_sidecar(a)
    (tmp_path / "deploy").mkdir()
    kwargs = dict(root=tmp_path / "deploy", category="recovery",
                  release_id=f"{PRODUCT_VERSION}-{GIT_SHA[:12]}",
                  target="pynq-z2", source_commit=GIT_SHA,
                  members=[("runtime", a, "sidecar")])
    first = product_release.archive_artifacts(**kwargs)
    dest = Path(first["manifest"]).parent.parent / first["artifacts"][0]["path"]
    dest.chmod(0o644)
    dest.write_bytes(b"corrupt")
    with pytest.raises(product_release.ReleaseError, match="immutable archive collision"):
        product_release.archive_artifacts(**kwargs)
    assert dest.read_bytes() == b"corrupt"


def _archive_kwargs(tmp_path, **extra):
    a = tmp_path / "plasma-z2-ps-kit.tar.gz"
    a.write_bytes(b"kit bytes")
    product_release._write_archive_sidecar(a)
    return dict(root=tmp_path / "deploy", category="releases",
                release_id=f"{PRODUCT_VERSION}-{GIT_SHA[:12]}", target="pynq-z2",
                source_commit=GIT_SHA, members=[("runtime", a, "sidecar")], **extra)


def test_swpc_archive_never_provisions_the_canonical_root(tmp_path):
    kwargs = _archive_kwargs(tmp_path)
    with pytest.raises(product_release.ReleaseError, match="archive root not provisioned"):
        product_release.archive_artifacts(**kwargs)
    assert not kwargs["root"].exists()
    # The CLI reports the same closed failure (exit 2), not a traceback.
    member = kwargs["members"][0]
    assert product_release.main([
        "archive", "--root", str(kwargs["root"]), "--category", "releases",
        "--release-id", kwargs["release_id"], "--target", "pynq-z2",
        "--source-commit", GIT_SHA, "--member", member[0], str(member[1]), "sidecar",
    ]) == 2
    assert not kwargs["root"].exists()


def test_swpc_archive_reports_insufficient_space_before_copying(tmp_path, monkeypatch):
    kwargs = _archive_kwargs(tmp_path)
    kwargs["root"].mkdir()
    monkeypatch.setattr(product_release.shutil, "disk_usage",
                        lambda _p: SimpleNamespace(total=1, used=0, free=1024))
    with pytest.raises(product_release.ReleaseError, match="insufficient archive free space"):
        product_release.archive_artifacts(**kwargs)
    assert not any(kwargs["root"].iterdir())


@pytest.mark.skipif(os.name != "posix", reason="SWPC archive publication requires POSIX locking and file modes")
def test_swpc_archive_keeps_root_group_policy_and_records_provenance(tmp_path):
    kwargs = _archive_kwargs(tmp_path, provenance={
        "workflow": "Z2 PS release candidate", "run_id": "46925170634"})
    with pytest.raises(product_release.ReleaseError, match="provenance"):
        product_release.archive_artifacts(**kwargs)
    kwargs["provenance"] = {"workflow": "z2-ps-release.yml", "run_id": "46925170634",
                            "run_attempt": "1", "repository": "physicslu/plasma"}
    kwargs["root"].mkdir()
    os.chmod(kwargs["root"], 0o2775)
    old = os.umask(0o077)
    try:
        result = product_release.archive_artifacts(**kwargs)
    finally:
        os.umask(old)
    manifest = Path(result["manifest"])
    assert json.loads(manifest.read_text())["provenance"]["run_id"] == "46925170634"
    stored = manifest.parent.parent / result["artifacts"][0]["path"]
    for directory in (stored.parent, manifest.parent, kwargs["root"] / "releases"):
        assert stat.S_IMODE(directory.stat().st_mode) == 0o2775
    for published in (stored, Path(str(stored) + ".sha256"), manifest):
        assert stat.S_IMODE(published.stat().st_mode) == 0o444
    assert product_release.archive_artifacts(**kwargs) == result
