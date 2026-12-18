from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import tarfile
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts" / "z2-python-runtime.py"
SPEC = importlib.util.spec_from_file_location("z2_python_runtime", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def _arm_probe(version: tuple[int, int, int] = (3, 12, 13)) -> dict[str, object]:
    return {
        "version": list(version),
        "releaselevel": "final",
        "machine": "armv7l",
        "executable": "/opt/plasma/python/3.12.13/bin/python3",
        "openssl": "OpenSSL test",
        "sqlite": "3.test",
    }


def _fake_prefix(tmp_path: Path) -> Path:
    root = tmp_path / "prefix"
    binary = root / "bin" / "python3"
    binary.parent.mkdir(parents=True)
    binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    binary.chmod(0o755)
    (root / "lib" / "python3.12").mkdir(parents=True)
    (root / "lib" / "python3.12" / "os.py").write_text("# runtime fixture\n", encoding="utf-8")
    return root


def test_probe_contract_requires_final_armv7_python_311_or_newer() -> None:
    version, machine = MODULE._validated_probe(_arm_probe())
    assert version == "3.12.13"
    assert machine == "armv7l"

    with pytest.raises(MODULE.PythonRuntimeArtifactError, match="not ARMv7"):
        payload = _arm_probe()
        payload["machine"] = "x86_64"
        MODULE._validated_probe(payload)

    with pytest.raises(MODULE.PythonRuntimeArtifactError, match="older than required"):
        MODULE._validated_probe(_arm_probe((3, 10, 14)))

    with pytest.raises(MODULE.PythonRuntimeArtifactError, match="final release"):
        payload = _arm_probe()
        payload["releaselevel"] = "candidate"
        MODULE._validated_probe(payload)


def test_python_runtime_cli_has_no_independent_install_entrypoint() -> None:
    with pytest.raises(SystemExit) as error:
        MODULE.main(["install", "runtime.tar.gz"])
    assert error.value.code == 2


def test_build_verify_and_prepare_candidate_is_source_tree_independent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = _fake_prefix(tmp_path)
    output = tmp_path / "out"
    monkeypatch.setattr(MODULE, "_probe_python", lambda _path: _arm_probe())

    built = MODULE.build_artifact(
        python_root=prefix,
        output_dir=output,
        source_ref="cpython-v3.12.13",
    )
    artifact = Path(str(built["artifact"]))
    sidecar = Path(str(built["sidecar"]))
    assert artifact.is_file()
    assert sidecar.is_file()
    assert "linux-armv7l" in artifact.name

    verified = MODULE.verify_artifact(
        artifact,
        sidecar=sidecar,
        extract_to=tmp_path / "verify",
    )
    manifest = verified["manifest"]
    assert manifest["python_version"] == "3.12.13"
    assert manifest["architecture"] == "armv7l"
    assert manifest["ownership_boundary"] == {
        "replaces_pynq_python": False,
        "replaces_system_python": False,
    }

    monkeypatch.setattr(MODULE, "_require_target", lambda: None)
    product_root = tmp_path / "product"
    candidate = MODULE.install_artifact(
        artifact,
        sidecar=sidecar,
        product_root=product_root,
    )
    assert candidate["result"] == "PASS"
    assert candidate["architecture"] == "armv7l"
    assert candidate["tree"]["action"] == "install_deferred"
    assert Path(str(candidate["tree"]["staged"])).is_dir()
    assert not (product_root / "python" / "3.12.13").exists()
    assert not (product_root / "install" / "python-runtime.json").exists()


def test_detached_hash_detects_artifact_tampering(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prefix = _fake_prefix(tmp_path)
    monkeypatch.setattr(MODULE, "_probe_python", lambda _path: _arm_probe())
    built = MODULE.build_artifact(
        python_root=prefix,
        output_dir=tmp_path / "out",
        source_ref="cpython-v3.12.13",
    )
    artifact = Path(str(built["artifact"]))
    sidecar = Path(str(built["sidecar"]))
    artifact.write_bytes(artifact.read_bytes() + b"tampered")
    with pytest.raises(MODULE.PythonRuntimeArtifactError, match="SHA-256 mismatch"):
        MODULE.verify_artifact(
            artifact,
            sidecar=sidecar,
            extract_to=tmp_path / "verify",
        )


def test_archive_rejects_symlink_members(tmp_path: Path) -> None:
    artifact = tmp_path / "bad.tar.gz"
    with tarfile.open(artifact, "w:gz") as archive:
        root = tarfile.TarInfo("plasma-python")
        root.type = tarfile.DIRTYPE
        root.mode = 0o755
        archive.addfile(root)
        link = tarfile.TarInfo("plasma-python/python/bin/python3")
        link.type = tarfile.SYMTYPE
        link.linkname = "/usr/bin/python3"
        link.mode = 0o755
        archive.addfile(link)
    digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    sidecar = Path(str(artifact) + ".sha256")
    sidecar.write_text(f"{digest}  {artifact.name}\n", encoding="utf-8")

    with pytest.raises(MODULE.PythonRuntimeArtifactError, match="non-regular archive member"):
        MODULE.verify_artifact(
            artifact,
            sidecar=sidecar,
            extract_to=tmp_path / "verify",
        )


# --- DEP-B B06-04: installed tree integrity, reuse and same-version repair -------------

def _built(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str = "out",
           marker: str = "") -> tuple[Path, Path]:
    prefix = _fake_prefix(tmp_path / name)
    if marker:
        (prefix / "lib" / "python3.12" / "os.py").write_text(marker, encoding="utf-8")
    monkeypatch.setattr(MODULE, "_probe_python", lambda _path: _arm_probe())
    monkeypatch.setattr(MODULE, "_require_target", lambda: None)
    built = MODULE.build_artifact(python_root=prefix, output_dir=tmp_path / name / "dist",
                                  source_ref="cpython-v3.12.13")
    return Path(str(built["artifact"])), Path(str(built["sidecar"]))


def _install(artifact: Path, sidecar: Path, product: Path, **kwargs) -> dict:
    evidence = MODULE.install_artifact(artifact, sidecar=sidecar, product_root=product)
    staged = evidence.get("tree", {}).get("staged")
    target = product / "python" / str(evidence["python_version"])
    if staged and not target.exists() and not (product / "install/python-runtime.json").exists():
        Path(staged).replace(target)  # represent a previously committed Coordinator transaction
        evidence["tree"] = {"action": "installed"}
        evidence["integrity"] = "VERIFIED"
        evidence["tree_proof"] = None
        path = product / "install/python-runtime.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n")
    return evidence


def test_installed_tree_is_bound_to_the_verified_input_and_reused_unchanged(tmp_path, monkeypatch):
    artifact, sidecar = _built(tmp_path, monkeypatch)
    product = tmp_path / "product"
    first = _install(artifact, sidecar, product)
    target = product / "python" / "3.12.13"
    assert (first["tree"], first["integrity"]) == ({"action": "installed"}, "VERIFIED")
    sums = (target / "SHA256SUMS").read_bytes()
    assert hashlib.sha256(sums).hexdigest() == first["tree_sha256sums"]
    assert b"  lib/python3.12/os.py\n" in sums and b"runtime.json" not in sums
    MODULE._verify_hashes(target)
    inode = (target / "lib/python3.12/os.py").stat().st_ino
    again = _install(artifact, sidecar, product)
    assert again["tree"] == {"action": "reused"}
    assert (target / "lib/python3.12/os.py").stat().st_ino == inode
    assert not list(product.glob("python/*.damaged-*"))


@pytest.mark.parametrize("path", ["installed", "repaired"])
def test_installed_stdlib_bytecode_stays_valid_for_its_source(tmp_path, monkeypatch, path):
    """DPS-04 P1: member mtimes survive extraction, so a timestamp .pyc built with
    the artifact still validates on the read-only installed tree."""
    import py_compile
    import struct

    prefix = _fake_prefix(tmp_path / "out")
    source = prefix / "lib" / "python3.12" / "os.py"
    os.utime(source, (1_700_000_000, 1_700_000_000))
    py_compile.compile(str(source), cfile=importlib.util.cache_from_source(str(source)),
                       invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP, doraise=True)
    monkeypatch.setattr(MODULE, "_probe_python", lambda _path: _arm_probe())
    monkeypatch.setattr(MODULE, "_require_target", lambda: None)
    built = MODULE.build_artifact(python_root=prefix, output_dir=tmp_path / "dist",
                                  source_ref="cpython-v3.12.13")
    artifact, sidecar = Path(str(built["artifact"])), Path(str(built["sidecar"]))
    product = tmp_path / "product"
    _install(artifact, sidecar, product)
    target = product / "python" / "3.12.13"
    if path == "repaired":
        _damage(target, "extra")
        candidate = _install(artifact, sidecar, product)
        assert candidate["tree"]["action"] == "repair_deferred"
        target = Path(candidate["tree"]["staged"])
    installed = target / "lib" / "python3.12" / "os.py"
    header = Path(importlib.util.cache_from_source(str(installed))).read_bytes()[:16]
    flags, mtime, size = struct.unpack("<III", header[4:16])
    assert flags == 0 and (mtime, size) == (int(installed.stat().st_mtime), installed.stat().st_size)
    assert mtime == 1_700_000_000


def _damage(target: Path, kind: str) -> None:
    lib = target / "lib/python3.12"
    if kind == "missing":
        (lib / "os.py").unlink()
    elif kind == "corrupt":
        (lib / "os.py").write_text("# tampered\n", encoding="utf-8")
    elif kind == "extra":
        (lib / "sitecustomize.py").write_text("import evil\n", encoding="utf-8")
    elif kind == "symlink":
        (lib / "os.py").unlink()
        (lib / "os.py").symlink_to("/usr/lib/python3/os.py")
    elif kind == "sums":
        (target / "SHA256SUMS").unlink()


@pytest.mark.parametrize("kind", ["missing", "corrupt", "extra", "symlink", "sums"])
def test_damaged_same_version_tree_is_repaired_and_the_damage_preserved(tmp_path, monkeypatch, kind):
    artifact, sidecar = _built(tmp_path, monkeypatch)
    product = tmp_path / "product"
    _install(artifact, sidecar, product)
    target = product / "python" / "3.12.13"
    _damage(target, kind)
    result = _install(artifact, sidecar, product)
    assert result["tree"]["action"] == "repair_deferred"
    staged = Path(result["tree"]["staged"])
    MODULE._verify_hashes(staged)
    assert staged != target and target.is_dir()
    assert not list(product.glob("python/*.damaged-*"))


def test_damaged_tree_in_use_is_only_staged_and_never_reported_verified(tmp_path, monkeypatch):
    artifact, sidecar = _built(tmp_path, monkeypatch)
    product = tmp_path / "product"
    _install(artifact, sidecar, product)
    target = product / "python" / "3.12.13"
    # The active Runtime owns activation; the artifact tool only stages a candidate.
    (product / "install" / "last-install.json").write_text(json.dumps(
        {"plasma_python": {"path": str(target / "bin" / "python3")}}), encoding="utf-8")
    _damage(target, "corrupt")
    result = _install(artifact, sidecar, product)
    assert result["tree"]["action"] == "repair_deferred"
    assert result["integrity"] == "REPAIR_DEFERRED"
    assert (target / "lib/python3.12/os.py").read_text() == "# tampered\n"  # untouched in place
    staged = Path(result["tree"]["staged"])
    assert staged == product / "python" / ".3.12.13.staging"
    MODULE._verify_hashes(staged)
    retained = json.loads((product / "install" / "python-runtime.json").read_text())
    assert retained["integrity"] == "VERIFIED"  # prior proof, not candidate activation
    assert retained["tree"]["action"] == "installed"
    assert retained["python_path"] == str(target / "bin" / "python3")


def test_valid_different_payload_is_prepared_without_changing_active_selection(tmp_path, monkeypatch):
    first, first_sidecar = _built(tmp_path, monkeypatch, "a")
    other, other_sidecar = _built(tmp_path, monkeypatch, "b", marker="# another build\n")
    product = tmp_path / "product"
    _install(first, first_sidecar, product)
    target = product / "python" / "3.12.13"
    before = (target / "SHA256SUMS").read_bytes()
    record = (product / "install/python-runtime.json").read_bytes()
    candidate = _install(other, other_sidecar, product)
    assert candidate["tree"]["action"] == "replace_deferred"
    assert (target / "SHA256SUMS").read_bytes() == before
    assert (product / "install/python-runtime.json").read_bytes() == record
    staged = Path(candidate["tree"]["staged"])
    MODULE._verify_hashes(staged)
    assert (staged / "SHA256SUMS").read_bytes() != before


def test_symlinked_python_target_is_refused(tmp_path, monkeypatch):
    artifact, sidecar = _built(tmp_path, monkeypatch)
    product = tmp_path / "product"
    (product / "python").mkdir(parents=True)
    (tmp_path / "elsewhere").mkdir()
    (product / "python" / "3.12.13").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(MODULE.PythonRuntimeArtifactError, match="not a regular directory"):
        _install(artifact, sidecar, product)


def test_verify_reports_the_same_tree_identity_the_device_records(tmp_path, monkeypatch):
    """Build Once (DSA-01 Q-02B-D): CI pins exactly what install evidence binds."""
    artifact, sidecar = _built(tmp_path, monkeypatch)
    verified = MODULE.verify_artifact(artifact, sidecar=sidecar, extract_to=tmp_path / "verified")
    evidence = _install(artifact, sidecar, tmp_path / "product")
    assert verified["tree_sha256sums"] == evidence["tree_sha256sums"]
    assert verified["archive_sha256"] == evidence["artifact_sha256"]
    other, other_sidecar = _built(tmp_path, monkeypatch, name="other", marker="# other payload\n")
    assert MODULE.verify_artifact(other, sidecar=other_sidecar, extract_to=tmp_path / "v2")[
        "tree_sha256sums"] != verified["tree_sha256sums"]


def test_identical_artifact_reuse_never_extracts_and_hashes_installed_tree_once(tmp_path, monkeypatch):
    artifact, sidecar = _built(tmp_path, monkeypatch)
    product = tmp_path / "product"
    _install(artifact, sidecar, product)
    target = product / "python/3.12.13"
    verified = []
    real = MODULE._verify_hashes
    def verify(path):
        verified.append(path)
        return real(path)
    def no_extract(*args):
        pytest.fail("same artifact was unnecessarily extracted")
    monkeypatch.setattr(MODULE, "_verify_hashes", verify)
    monkeypatch.setattr(MODULE, "_extract_safe", no_extract)
    monkeypatch.setenv("PLASMA_DEPLOYMENT_PROOF_ID", "a" * 64)
    result = _install(artifact, sidecar, product)
    assert result["tree"] == {"action": "reused"}
    assert verified == [target]
    assert result["tree_proof"]["artifact_extracted"] is False
    assert result["tree_proof"]["transaction_id"] == "a" * 64
    artifact.write_bytes(artifact.read_bytes() + b"tampered")
    with pytest.raises(MODULE.PythonRuntimeArtifactError, match="SHA-256 mismatch"):
        _install(artifact, sidecar, product)
