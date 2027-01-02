"""Host-only privilege-source closure qualification; no root, Z2 or FPGA."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
from pathlib import Path

import pytest

from .test_ppu_bundle_v3_packages_contract import ROOT
from .ppu_control_plane_fixture import staged_control_plane

spec = importlib.util.spec_from_file_location(
    "ppu_privileged_source_test", staged_control_plane() / "ppu_privileged_source.py")
assert spec and spec.loader
source = importlib.util.module_from_spec(spec)
spec.loader.exec_module(source)


def fixture(tmp_path, monkeypatch):
    root = tmp_path / "trusted-fpga-code"
    root.mkdir(mode=0o700)
    checksums = {}
    for rel in sorted(source.CODE_FILES):
        src = ROOT / rel if rel in source.CODE_SOURCES else None
        target = root / rel
        directory = root
        for part in Path(rel).parts[:-1]:
            directory /= part
            directory.mkdir(mode=0o700, exist_ok=True)
        if src is None:
            target.write_bytes(b"release-built bytecode")
        else:
            shutil.copyfile(src, target)
        target.chmod(0o644)
        checksums[rel] = hashlib.sha256(target.read_bytes()).hexdigest()
    manifest = root / source.MANIFEST
    manifest.write_text(json.dumps({
        "schema": source.SCHEMA, "files": checksums,
    }, sort_keys=True), encoding="utf-8")
    manifest.chmod(0o600)
    # Test confinement: real CLI NEVER overrides the root ownership/ancestor
    # checks, and always requires euid=0; these fixtures are not privileged.
    monkeypatch.setattr(source, "_parent_chain",
                        lambda path, uid: source._trusted(path, uid=uid, directory=True))
    return root


def check(root):
    return source.verify_source(root, expected_uid=os.getuid())


def test_privileged_source_exact_closure_verifies_without_execute(tmp_path, monkeypatch):
    root = fixture(tmp_path, monkeypatch)
    evidence = check(root)
    assert evidence["status"] == "VERIFIED_NOT_EXECUTED"
    assert evidence["source_commit_pin"] == "RETIRED"
    assert evidence["code_files"] == len(source.CODE_FILES)
    assert evidence["fpga_loaded"] is False


@pytest.mark.parametrize("attack,code", [
    ("alter_file", "PRIVILEGED_CODE_HASH_MISMATCH"),
    ("replace_symlink", "PRIVILEGED_CODE_OWNERSHIP_DENIED"),
    ("unlisted_py", "PRIVILEGED_CODE_EXTRA_FILE_DENIED"),
    ("unlisted_pyc", "PRIVILEGED_CODE_EXTRA_FILE_DENIED"),
    ("world_writable", "PRIVILEGED_CODE_OWNERSHIP_DENIED"),
    ("manifest_missing", "PRIVILEGED_CODE_MANIFEST_MISSING"),
    ("manifest_extra", "PRIVILEGED_CODE_MANIFEST_INVALID"),
    ("symlink_subdir", "PRIVILEGED_CODE_OWNERSHIP_DENIED"),
])
def test_privileged_source_denies_mutation(tmp_path, monkeypatch, attack, code):
    root = fixture(tmp_path, monkeypatch)
    source_file = root / "pl/hil/fpga_image_root.py"
    if attack == "alter_file":
        source_file.write_bytes(b"modified")
    elif attack == "replace_symlink":
        source_file.unlink()
        source_file.symlink_to(ROOT / "pl/hil/fpga_image_root.py")
    elif attack == "unlisted_py":
        unexpected = root / "pl/hil/unreviewed.py"
        unexpected.write_text("print('attack')")
        unexpected.chmod(0o644)
    elif attack == "unlisted_pyc":
        unexpected = root / "pl/hil/__pycache__.pyc"
        unexpected.write_bytes(b"bytecode")
        unexpected.chmod(0o644)
    elif attack == "world_writable":
        source_file.chmod(0o666)
    elif attack == "manifest_missing":
        (root / source.MANIFEST).unlink()
    elif attack == "manifest_extra":
        file = root / source.MANIFEST
        data = json.loads(file.read_text())
        data["files"]["pl/hil/surprise.py"] = "b" * 64
        file.write_text(json.dumps(data))
    elif attack == "symlink_subdir":
        (root / "pl/hil").rename(root / "pl/hil-real")
        (root / "pl/hil").symlink_to(root / "pl/hil-real", target_is_directory=True)
    with pytest.raises((source.PrivilegedSourceDenied, OSError), match=code):
        check(root)


def test_privileged_source_cli_denies_parameters_and_unprivileged(monkeypatch, capsys):
    assert source.main(["/tmp/unsafe"]) == 2
    monkeypatch.setattr(source.os, "geteuid", lambda: 1000)
    assert source.main([]) == 2
    assert "PRIVILEGED_CODE_ROOT_REQUIRED" in capsys.readouterr().err


def test_manifest_bytes_pins_exactly_the_installed_closure(tmp_path, monkeypatch):
    root = fixture(tmp_path, monkeypatch)
    (root / source.MANIFEST).write_bytes(source.manifest_bytes(root))
    assert check(root)["status"] == "VERIFIED_NOT_EXECUTED"
    assert set(json.loads(source.manifest_bytes(root))["files"]) == source.CODE_FILES
    # A closure replaced after its manifest (mixed versions) never verifies.
    (root / "pl/hil/fpga_image_guard.py").write_text("# newer release\n")
    with pytest.raises(source.PrivilegedSourceDenied, match="HASH_MISMATCH"):
        check(root)


def test_verifier_default_root_is_the_one_protected_root_tree():
    # #1817 P1 option C: one active Root tree, installed by the Coordinator.
    assert source.CODE_ROOT == Path("/opt/plasma/privileged/fpga-root")


@pytest.mark.parametrize("version", ["3.12.13", "3.13.7"])
@pytest.mark.parametrize("attack", [None, "record_symlink", "tree_symlink", "digest", "pending", "escape"])
def test_p2_root_entry_uses_only_trusted_selected_python(tmp_path, monkeypatch, capsys, version, attack):
    """Execute only the selection expression, never the Root/hardware module."""
    entry = (ROOT / "ps/root/z2/plasma-path2-root-entry").read_text()
    assert "/opt/plasma/python/3.12.13" not in entry
    expression = entry.split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    product = tmp_path / "opt/plasma"
    expression = expression.replace("/opt/plasma", str(product))
    tree = product / "python" / version
    binary = tree / "bin/python3"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"verified interpreter fixture")
    tree.chmod(0o755)
    binary.chmod(0o755)
    sums = tree / "SHA256SUMS"
    sums.write_bytes(b"verified payload sums")
    sums.chmod(0o644)
    record = product / "install/python-runtime.json"
    record.parent.mkdir()
    evidence = {"python_version": version, "python_path": str(binary), "integrity": "VERIFIED",
                "tree_sha256sums": hashlib.sha256(sums.read_bytes()).hexdigest()}
    if attack == "digest":
        evidence["tree_sha256sums"] = "0" * 64
    elif attack == "pending":
        evidence["integrity"] = "REPLACE_DEFERRED"
    elif attack == "escape":
        evidence["python_version"] = "../outside"
    record.write_text(json.dumps(evidence))
    record.chmod(0o600)
    if attack == "record_symlink":
        real = record.with_suffix(".saved")
        record.rename(real)
        record.symlink_to(real)
    elif attack == "tree_symlink":
        real = tree.with_name("other-tree")
        tree.rename(real)
        tree.symlink_to(real, target_is_directory=True)
    # Confinement: model root ownership and safe ancestor DAC; retain real types
    # and symlink modes. No filesystem ownership/permission is changed.
    import stat
    old_lstat = Path.lstat
    def root_view(path):
        info = old_lstat(path)
        values = list(info)
        values[4] = 0
        if path not in (tree, record, binary, sums):
            values[0] &= ~0o022
        return os.stat_result(values)
    monkeypatch.setattr(Path, "lstat", root_view)
    if attack:
        with pytest.raises(SystemExit):
            exec(compile(expression, "root-interpreter-selection", "exec"), {})
    else:
        exec(compile(expression, "root-interpreter-selection", "exec"), {})
        assert capsys.readouterr().out.strip() == str(binary)
