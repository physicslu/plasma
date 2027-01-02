"""#1817 P1: one deployment authority for all PPU software, Root code included.

The protected Root FPGA code closure has exactly one active tree,
/opt/plasma/privileged/fpga-root (option C). The Runtime release carries it
as runtime/root-code; the same Coordinator transaction that installs the
Runtime and the Bootstrap control plane replaces, verifies, snapshots and
rolls it back, under the Root lock and the PPU reload fence, with a
root-private manifest removed first and written last. The Root entry, the
pinned engine's Site admission and B2 qualification all import that one tree;
the Bootstrap tree carries no copy. Host-only: no PL, no Z2.
"""
from __future__ import annotations

import ast
import fcntl
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from .ppu_control_plane_fixture import (
    pin_root_tree, real_control_plane, root_owned_view, staged_control_plane, verify_real_control_plane,
)
from .test_ppu_bootstrap_deployment import _paths, _request, deployment
from .test_ppu_full_copy_deployment import FullCopyInstaller, _coordinator as _full_copy_coordinator, _seed_device, _tree

ROOT = Path(__file__).resolve().parents[3]
MANIFEST = ".plasma-privileged-code.json"
DEVICE_ROOT_TREE = Path("/opt/plasma/privileged/fpga-root")


def _coordinator(tmp_path, installer):
    coordinator = _full_copy_coordinator(tmp_path, installer)
    # Durable snapshots are retained for recovery; each simulated transaction
    # therefore needs the unique identity production generates.
    coordinator.transaction_id_factory = lambda: "p1-" + uuid.uuid4().hex
    return coordinator

_spec = importlib.util.spec_from_file_location(
    "dep1817_privileged_source", staged_control_plane() / "ppu_privileged_source.py")
verifier = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(verifier)


def _verify(code_root: Path, monkeypatch) -> dict:
    # Host confinement only: the real check also requires a root-owned chain to /.
    monkeypatch.setattr(verifier, "_parent_chain",
                        lambda path, uid: verifier._trusted(path, uid=uid, directory=True))
    return verifier.verify_source(code_root, expected_uid=os.getuid())


def _released_root_code() -> dict[str, str]:
    return _tree(real_control_plane()[1] / "root-code")


# ----------------------------------------------------------- one Root tree


def _imports(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            names |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            names |= {f"{base}.{alias.name}" if base == "pl.hil" else base for alias in node.names}
    return names


def test_root_modules_import_only_stdlib_and_their_pinned_closure():
    pinned = {rel[:-3].replace("/", ".") for rel in verifier.CODE_SOURCES if rel.startswith("pl/")}
    for rel in sorted(r for r in verifier.CODE_SOURCES if r.startswith("pl/")):
        for name in _imports(ROOT / rel):
            top = name.split(".")[0]
            assert top in sys.stdlib_module_names or name in pinned, (rel, name)


def test_release_ships_the_closure_once_outside_the_bootstrap_tree():
    plane = verify_real_control_plane()
    assert not any(rel.startswith(("pl/", "software/python/")) for rel in plane.files)
    assert MANIFEST not in plane.files
    assert set(_released_root_code()) == set(verifier.CODE_FILES)
    installer = (ROOT / "ps/bootstrap/ppu-bootstrap-installer.py").read_text()
    assert "_copy_root_parser" not in installer and "ROOT_PARSER_FILES" not in installer


def test_every_importer_names_the_one_root_tree():
    entry = (ROOT / "ps/root/z2/plasma-path2-root-entry").read_text()
    assert f"root={DEVICE_ROOT_TREE}\n" in entry
    assert "/usr/local/libexec" not in entry
    assert 'PYTHONPATH="$root"' in entry and "PYTHONDONTWRITEBYTECODE=1" in entry
    assert '"$python" -B -m "$module"' in entry
    spec = importlib.util.spec_from_file_location(
        "dep1817_admission_paths", ROOT / "scripts/z2/plasma_swd_site_admission.py")
    admission = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(admission)
    assert admission.PROTECTED_ROOT == DEVICE_ROOT_TREE
    assert verifier.CODE_ROOT == DEVICE_ROOT_TREE
    assert deployment.DeploymentPaths().root_code_root == DEVICE_ROOT_TREE
    # B2 derives it from its own installed location: /opt/plasma/bootstrap.
    qualification = (ROOT / "ps/bootstrap/ppu_fpga_qualification.py").read_text()
    assert 'parent.parent / "privileged" / "fpga-root"' in qualification
    assert deployment.DeploymentPaths().bootstrap_install_root.parent / "privileged" / "fpga-root" \
        == DEVICE_ROOT_TREE
    root = (ROOT / "pl/hil/fpga_image_root.py").read_text()
    trusted = root[root.index("def trusted_local("):]
    trusted = trusted[:trusted.index("\ndef ", 1)]
    assert "verify_code_closure()" in trusted
    assert 'CODE_VERIFIER = Path("/opt/plasma/bootstrap/ppu_privileged_source.py")' in root


# ------------------------------------------------ one Coordinator transaction


def test_runtime_deploy_installs_the_one_verifiable_root_tree(tmp_path, monkeypatch):
    state = _seed_device(tmp_path)
    before = {name: path.read_bytes() for name, path in state.items()}
    paths = _paths(tmp_path)
    code_root = paths.root_code_root
    stale = code_root / "pl/hil/__pycache__/fpga_image_root.cpython-311.pyc"
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_bytes(b"left by an earlier import")
    result = _coordinator(tmp_path, FullCopyInstaller()).execute(_request(tmp_path))
    assert result["result"] == "PASS"
    assert not stale.exists()
    assert _verify(code_root, monkeypatch)["status"] == "VERIFIED_NOT_EXECUTED"
    released = _released_root_code()
    assert json.loads((code_root / MANIFEST).read_text())["files"] == released
    assert {k: v for k, v in _tree(code_root).items() if k != MANIFEST} == released
    assert (code_root / MANIFEST).stat().st_mode & 0o777 == 0o600
    assert all(p.stat().st_mode & 0o022 == 0 for p in [code_root, *code_root.rglob("*")])
    install = paths.bootstrap_install_root
    assert not (install / "pl").exists() and not (install / MANIFEST).exists()
    plane = verify_real_control_plane()
    entry = install / "z2/plasma-path2-root-entry"
    assert entry.read_bytes() == (plane.root / "z2/plasma-path2-root-entry").read_bytes()
    assert entry.stat().st_mode & 0o022 == 0
    # Never the FPGA journal, the Active Set, seals or identities.
    assert {name: path.read_bytes() for name, path in state.items()} == before


def _site_admission(code_root: Path, monkeypatch):
    """The Site admission shipped inside the pinned engine, run on the host:
    the installing user stands in for uid 0 and directories above the tree
    for the root-owned parent chain (host confinement only)."""
    spec = importlib.util.spec_from_file_location(
        "dep1817_site_admission", ROOT / "scripts/z2/plasma_swd_site_admission.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    real_stat, uid = os.stat, os.getuid()

    def host_as_root(path, st):
        inside = Path(path) == code_root or code_root in Path(path).parents
        values = list(st[:10])
        if not inside:
            values[0] = (st.st_mode & ~0o7777) | 0o755
        values[4] = 0 if (st.st_uid == uid or not inside) else st.st_uid
        return os.stat_result(values)

    def fake_stat(path, *args, follow_symlinks=True, **kwargs):
        st = real_stat(path, *args, follow_symlinks=follow_symlinks, **kwargs)
        return st if follow_symlinks else host_as_root(path, st)

    monkeypatch.setattr(os, "stat", fake_stat)
    monkeypatch.setattr(os, "lstat", lambda path: fake_stat(path, follow_symlinks=False))
    return module


def test_unchanged_site_admission_accepts_the_installed_root_tree(tmp_path, monkeypatch):
    _seed_device(tmp_path)
    assert _coordinator(tmp_path, FullCopyInstaller()).execute(_request(tmp_path))["result"] == "PASS"
    code_root = _paths(tmp_path).root_code_root
    manifest = code_root / MANIFEST
    admission = _site_admission(code_root, monkeypatch)
    assert admission.verify_protected_tree(code_root) == hashlib.sha256(manifest.read_bytes()).hexdigest()
    manifest.chmod(0o644)
    with pytest.raises(Exception, match="FILE_NOT_ROOT_PRIVATE"):
        admission.verify_protected_tree(code_root)


def test_b2_imports_the_root_parser_only_from_the_root_tree_beside_it(tmp_path):
    bootstrap = tmp_path / "opt/plasma/bootstrap"
    bootstrap.mkdir(parents=True)
    shutil.copyfile(staged_control_plane() / "ppu_fpga_qualification.py",
                    bootstrap / "ppu_fpga_qualification.py")
    # A parser left in the Bootstrap tree is never used.
    (bootstrap / "pl/hil").mkdir(parents=True)
    (bootstrap / "pl/hil/fpga_image_root.py").write_text("raise SystemExit('stale copy')\n")
    spec = importlib.util.spec_from_file_location("dep1817_b2", bootstrap / "ppu_fpga_qualification.py")
    b2 = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(b2)
    assert b2.root_code_root() == tmp_path / "opt/plasma/privileged/fpga-root"
    with pytest.raises(b2.FpgaQualificationDenied, match="FPGA_ROOT_MANIFEST_PARSER_MISSING"):
        b2.load_root_manifest_parser()


@pytest.mark.parametrize("fence", ["root_lock", "reload_fence"])
def test_root_fence_busy_refuses_before_any_change(tmp_path, fence):
    _seed_device(tmp_path)
    paths = _paths(tmp_path)
    held = paths.root_lock_dir / "supervisor.lock" if fence == "root_lock" else paths.reload_fence
    held.parent.mkdir(parents=True, exist_ok=True)
    code_root = _seed_pinned_old_closure(tmp_path)
    old = (_tree(paths.bootstrap_install_root), _tree(code_root))
    installer = FullCopyInstaller()
    fd = os.open(held, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)  # a Root operation / Site admission in progress
        with pytest.raises(deployment.DeploymentError, match=f"ROOT_CODE_FENCE_BUSY:{held.name}"):
            _coordinator(tmp_path, installer).execute(_request(tmp_path))
    finally:
        os.close(fd)
    assert (_tree(paths.bootstrap_install_root), _tree(code_root)) == old
    assert "activate" not in installer.calls
    assert json.loads(paths.journal.read_text())["state"] == "verify_failed"


def _probe_fences(paths, probes):
    for lock in (paths.root_lock_dir / "supervisor.lock", paths.reload_fence):
        fd = os.open(lock, os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            probes.append(lock.name)
        finally:
            os.close(fd)


def test_root_tree_is_replaced_only_while_both_fences_are_held(tmp_path, monkeypatch):
    _seed_device(tmp_path)
    paths = _paths(tmp_path)
    coordinator = _coordinator(tmp_path, FullCopyInstaller())
    real = coordinator._install_root_code
    probes = []

    def probe(*args, **kwargs):
        _probe_fences(paths, probes)
        return real(*args, **kwargs)

    monkeypatch.setattr(coordinator, "_install_root_code", probe)
    assert coordinator.execute(_request(tmp_path))["result"] == "PASS"
    assert probes == ["supervisor.lock", "plasma-mmio.lock"]


def test_rollback_restores_the_root_tree_only_while_both_fences_are_held(tmp_path, monkeypatch):
    _seed_device(tmp_path)
    paths = _paths(tmp_path)
    coordinator = _coordinator(tmp_path, FullCopyInstaller(fail_install=True))
    real = coordinator._restore_control_plane_fenced
    probes = []

    def probe(snapshot):
        _probe_fences(paths, probes)
        return real(snapshot)

    monkeypatch.setattr(coordinator, "_restore_control_plane_fenced", probe)
    with pytest.raises(deployment.DeploymentError):
        coordinator.execute(_request(tmp_path))
    assert probes == ["supervisor.lock", "plasma-mmio.lock"]


def _seed_pinned_old_closure(tmp_path) -> Path:
    """The tree as a previous release (or main's provisioning) left it:
    every CODE_FILE, older bytes, pinned by a root-private manifest."""
    code_root = _paths(tmp_path).root_code_root
    for relative in sorted(verifier.CODE_FILES):
        target = code_root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((ROOT / relative).read_bytes() + b"\n# previous release\n"
                           if relative in verifier.CODE_SOURCES else b"previous bytecode")
        target.chmod(0o644)
    for directory in (code_root, *(p for p in code_root.rglob("*") if p.is_dir())):
        directory.chmod(0o755)  # as a root-owned tree (test umask may be 002)
    (code_root / MANIFEST).write_bytes(verifier.manifest_bytes(code_root))
    (code_root / MANIFEST).chmod(0o600)
    return code_root


@pytest.mark.parametrize("failure", ["activation", "manifest_not_release"])
def test_failure_after_root_tree_replacement_restores_the_old_pinned_tree(
        tmp_path, monkeypatch, failure):
    _seed_device(tmp_path)
    code_root = _seed_pinned_old_closure(tmp_path)
    install = _paths(tmp_path).bootstrap_install_root
    old = (_tree(code_root), _tree(install))
    modes = {p: p.stat().st_mode for p in code_root.rglob("*")}
    assert _verify(code_root, monkeypatch)["status"] == "VERIFIED_NOT_EXECUTED"
    coordinator = _coordinator(tmp_path, FullCopyInstaller(fail_install=failure == "activation"))
    if failure == "manifest_not_release":
        # The copy finished, but the written manifest does not pin the
        # release's bytes (e.g. a different verifier): never committed.
        monkeypatch.setattr(deployment, "_root_code_verifier", _lying_verifier(deployment))
    with pytest.raises(deployment.DeploymentError):
        coordinator.execute(_request(tmp_path))
    assert (_tree(code_root), _tree(install)) == old  # tree, manifest, entry: byte-exact
    assert {p: p.stat().st_mode for p in code_root.rglob("*")} == modes
    assert _verify(code_root, monkeypatch)["status"] == "VERIFIED_NOT_EXECUTED"


def _lying_verifier(module):
    real = module._root_code_verifier

    def load(plane):
        loaded = real(plane)
        honest = loaded.manifest_bytes
        loaded.manifest_bytes = lambda root: honest(root).replace(b'"files": {', b'"files": {"x": "0",', 1)
        return loaded
    return load


def test_partial_root_tree_copy_is_restored_and_never_verifies_mixed(tmp_path, monkeypatch):
    _seed_device(tmp_path)
    code_root = _seed_pinned_old_closure(tmp_path)
    old = _tree(code_root)
    coordinator = _coordinator(tmp_path, FullCopyInstaller())
    seen = {}
    real_write = deployment._write_private_atomic

    def power_lost(path, payload, mode):
        real_write(path, payload, mode)
        if path == code_root / "pl/hil/fpga_image_guard.py" and not seen:
            # New module in place, manifest already removed: a crash here
            # leaves a tree neither the Root nor a Site admission accepts.
            assert not (code_root / MANIFEST).exists()
            with pytest.raises(verifier.PrivilegedSourceDenied, match="MANIFEST_MISSING"):
                _verify(code_root, monkeypatch)
            seen["mixed"] = True
            raise OSError("power lost during Root code copy")

    monkeypatch.setattr(deployment, "_write_private_atomic", power_lost)
    with pytest.raises(deployment.DeploymentError, match="previous restored"):
        coordinator.execute(_request(tmp_path))
    monkeypatch.setattr(deployment, "_write_private_atomic", real_write)
    assert seen == {"mixed": True}
    assert json.loads(_paths(tmp_path).journal.read_text())["state"] == "rolled_back"
    assert _tree(code_root) == old
    assert _verify(code_root, monkeypatch)["status"] == "VERIFIED_NOT_EXECUTED"


def test_failed_root_tree_restore_stays_unpinned_and_fenced(tmp_path, monkeypatch):
    _seed_device(tmp_path)
    code_root = _seed_pinned_old_closure(tmp_path)
    real_write = deployment._write_private_atomic

    def disk_error(path, payload, mode):
        if path == code_root / "pl/hil/fpga_image_guard.py":
            raise OSError("disk error")
        real_write(path, payload, mode)

    monkeypatch.setattr(deployment, "_write_private_atomic", disk_error)
    with pytest.raises(deployment.DeploymentError, match="restore failed"):
        _coordinator(tmp_path, FullCopyInstaller()).execute(_request(tmp_path))
    monkeypatch.setattr(deployment, "_write_private_atomic", real_write)
    assert json.loads(_paths(tmp_path).journal.read_text())["state"] == "recovery_required"
    # A partly restored closure never gets its manifest back: refused.
    assert not (code_root / MANIFEST).exists()
    with pytest.raises(verifier.PrivilegedSourceDenied, match="MANIFEST_MISSING"):
        _verify(code_root, monkeypatch)
    with pytest.raises(deployment.DeploymentError, match="requires recovery"):
        _coordinator(tmp_path, FullCopyInstaller()).execute(_request(tmp_path))


@pytest.mark.parametrize("change", ["extra", "missing", "symlink"])
def test_release_root_code_must_be_exactly_the_pinned_closure(tmp_path, monkeypatch, change):
    _seed_device(tmp_path)
    code_root = _seed_pinned_old_closure(tmp_path)
    old = _tree(code_root)
    installer = FullCopyInstaller()
    real_verify = installer.verify_release

    def tampered(*args, **kwargs):
        verified = real_verify(*args, **kwargs)
        shipped = verified.root / "runtime/root-code"
        if change == "extra":
            (shipped / "pl/hil/sitecustomize.py").write_text("import os\n")
        elif change == "missing":
            (shipped / "pl/hil/fpga_image_guard.py").unlink()
        else:
            target = shipped / "pl/hil/fpga_image_guard.py"
            target.unlink()
            target.symlink_to(ROOT / "pl/hil/fpga_image_guard.py")
        return verified

    monkeypatch.setattr(installer, "verify_release", tampered)
    with pytest.raises(deployment.DeploymentError, match="ROOT_CODE_RELEASE_INVALID"):
        _coordinator(tmp_path, installer).execute(_request(tmp_path))
    assert _tree(code_root) == old
    assert "activate" not in installer.calls


def test_a_file_dropped_from_the_closure_is_removed_and_restored_on_rollback(tmp_path, monkeypatch):
    """A later release may drop a closure file: it never stays behind to lock
    the Root out (EXTRA_FILE_DENIED), and rollback puts it back exactly."""
    _seed_device(tmp_path)
    code_root = _seed_pinned_old_closure(tmp_path)
    dropped = code_root / "pl/hil/fpga_image_retired_helper.py"
    dropped.write_text("# only in the previous closure\n")
    dropped.chmod(0o644)
    (code_root / MANIFEST).write_bytes(
        json.dumps({"schema": verifier.SCHEMA, "files": {**json.loads(
            (code_root / MANIFEST).read_text())["files"], "pl/hil/fpga_image_retired_helper.py":
            hashlib.sha256(dropped.read_bytes()).hexdigest()}}).encode())
    old = _tree(code_root)
    with pytest.raises(deployment.DeploymentError):
        _coordinator(tmp_path, FullCopyInstaller(fail_install=True)).execute(_request(tmp_path))
    assert _tree(code_root) == old
    assert _coordinator(tmp_path, FullCopyInstaller()).execute(_request(tmp_path))["result"] == "PASS"
    assert not dropped.exists()
    assert _verify(code_root, monkeypatch)["status"] == "VERIFIED_NOT_EXECUTED"


# ---------------------------------------------- retired standalone upgrade


def _seed_legacy(tmp_path) -> dict[str, Path]:
    paths = _paths(tmp_path)
    install = paths.bootstrap_install_root
    legacy = {
        "previous": paths.root_code_root.parent / "fpga-root.previous/pl/hil/fpga_image_root.py",
        "next": paths.root_code_root.parent / "fpga-root.next/pl/hil/fpga_image_root.py",
        "transaction": paths.root_code_root.parent / "fpga-root.transaction.json",
        "entry": paths.legacy_root_entry,
        "bootstrap_parser": install / "pl/hil/fpga_image_root.py",
        "bootstrap_interfaces": install / "software/python/plasma_interfaces/linux_mmio.py",
        "bootstrap_manifest": install / MANIFEST,
        "upgrade_tool": install / "ppu-privileged-source-install.py",
    }
    for path in legacy.values():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# retired\n")
    return legacy


def test_retired_root_state_is_removed_only_after_commit_and_never_the_tree(tmp_path, monkeypatch):
    state = _seed_device(tmp_path)
    legacy = _seed_legacy(tmp_path)
    fpga_journal = state["fpga"].read_bytes()
    with pytest.raises(deployment.DeploymentError):
        _coordinator(tmp_path, FullCopyInstaller(fail_install=True)).execute(_request(tmp_path))
    assert all(path.exists() for path in legacy.values())  # rolled back: untouched
    assert _coordinator(tmp_path, FullCopyInstaller()).execute(_request(tmp_path))["result"] == "PASS"
    assert not any(path.exists() for path in legacy.values())
    install = _paths(tmp_path).bootstrap_install_root
    assert not (install / "pl").exists() and not (install / "software/python").exists()
    assert (install / "software/native/pin_router/plasma_pin_router.c").is_file()
    code_root = _paths(tmp_path).root_code_root
    assert _verify(code_root, monkeypatch)["status"] == "VERIFIED_NOT_EXECUTED"
    assert state["fpga"].read_bytes() == fpga_journal  # /var/lib/plasma-privileged kept


def test_legacy_cleanup_failure_never_fails_a_committed_release(tmp_path, monkeypatch):
    _seed_device(tmp_path)
    _seed_legacy(tmp_path)
    coordinator = _coordinator(tmp_path, FullCopyInstaller())
    real_rmtree = deployment.shutil.rmtree

    def refuse(path, *args, **kwargs):
        if "fpga-root." in str(path):
            raise PermissionError(path)
        return real_rmtree(path, *args, **kwargs)
    monkeypatch.setattr(deployment.shutil, "rmtree", refuse)
    result = coordinator.execute(_request(tmp_path))
    assert result["result"] == "PASS"
    assert json.loads(_paths(tmp_path).journal.read_text())["state"] == "runtime_active"


def test_no_standalone_root_upgrade_engine_remains():
    assert not (ROOT / "ps/root/ppu-privileged-source-install.py").exists()
    installer = (ROOT / "ps/bootstrap/ppu-bootstrap-installer.py").read_text()
    # The installer never writes the Root tree: no path literal for it.
    for retired in ('"/opt/plasma/privileged/fpga-root"', "/usr/local/libexec/plasma/z2-path2-root-entry",
                    "ppu-privileged-source-install", "_write_root_code_manifest"):
        assert retired not in installer, retired
    # (The Coordinator names the retired paths only to delete them after commit.)
    for path in ("scripts/z2/plasma_swd_site_admission.py",
                 "scripts/plasma_development_stage_transport.py", "pl/hil/fpga_image_root.py",
                 "ps/root/z2/plasma-path2-root-entry"):
        assert "/usr/local/libexec/plasma/z2-path2-root-entry" not in (ROOT / path).read_text(), path


# ------------------------------------------- the Root re-verifies its closure


def _root_module():
    sys.path.insert(0, str(ROOT))
    try:
        from pl.hil import fpga_image_root
    finally:
        sys.path.remove(str(ROOT))
    return fpga_image_root


def _host_verifier(root_module, monkeypatch):
    """Host-only: the real verifier, with the uid/ancestor check narrowed to the test user."""
    monkeypatch.setattr(root_module.guard, "protected", lambda path, **kw: None)
    narrowed = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(narrowed)
    narrowed._parent_chain = lambda path, uid: narrowed._trusted(path, uid=uid, directory=True)
    real = narrowed.verify_source
    narrowed.verify_source = lambda root: real(root, expected_uid=os.getuid())

    class Util:
        spec_from_file_location = staticmethod(lambda name, path: _spec)
        module_from_spec = staticmethod(lambda spec: narrowed)

    class Loader:
        exec_module = staticmethod(lambda module: None)
    monkeypatch.setattr(_spec, "loader", Loader)
    monkeypatch.setattr(root_module.importlib, "util", Util)


def test_root_refuses_a_mixed_or_unpinned_closure_before_any_operation(tmp_path, monkeypatch):
    _seed_device(tmp_path)
    code_root = _seed_pinned_old_closure(tmp_path)
    root = _root_module()
    _host_verifier(root, monkeypatch)
    assert root.verify_code_closure(code_root)["status"] == "VERIFIED_NOT_EXECUTED"
    (code_root / "pl/hil/fpga_image_admission.py").write_text("# newer, manifest not yet written\n")
    with pytest.raises(root.ImageDeploymentDenied,
                       match="ROOT_CODE_CLOSURE_UNVERIFIED:PRIVILEGED_CODE_HASH_MISMATCH"):
        root.verify_code_closure(code_root)
    (code_root / MANIFEST).unlink()
    with pytest.raises(root.ImageDeploymentDenied, match="MANIFEST_MISSING"):
        root.verify_code_closure(code_root)


def test_root_refuses_an_unprotected_verifier(tmp_path):
    root = _root_module()
    verifier_file = tmp_path / "ppu_privileged_source.py"
    verifier_file.write_text("raise SystemExit('must never run')\n")
    with pytest.raises(Exception, match="Unprotected"):
        root.verify_code_closure(tmp_path, verifier_file)


# ------------------------------------- G2-R02: Root parser trust, per consumer


def _device_b2(tmp_path, monkeypatch):
    """B2 as installed: <opt>/plasma/bootstrap/{ppu_fpga_qualification,
    ppu_privileged_source}.py beside <opt>/plasma/privileged/fpga-root."""
    bootstrap = tmp_path / "opt/plasma/bootstrap"
    bootstrap.mkdir(parents=True)
    for name in ("ppu_fpga_qualification.py", "ppu_privileged_source.py"):
        shutil.copyfile(staged_control_plane() / name, bootstrap / name)
    tree = tmp_path / "opt/plasma/privileged/fpga-root"
    shutil.copytree(real_control_plane()[1] / "root-code", tree)
    pin_root_tree(tree)
    root_owned_view(monkeypatch, tree)
    for name in ("pl", "pl.hil", "pl.hil.fpga_image_root", "pl.hil.fpga_image_guard",
                 "pl.hil.fpga_image_admission"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.setattr(sys, "path", list(sys.path))
    # As on a PPU: bytecode writing on in the service process; B2 must not write it.
    monkeypatch.setattr(sys, "dont_write_bytecode", False)
    spec = importlib.util.spec_from_file_location("dep1817_device_b2", bootstrap / "ppu_fpga_qualification.py")
    b2 = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(b2)
    return b2, tree


@pytest.mark.parametrize("case,code", [
    ("manifest_missing", "MANIFEST_MISSING"),
    ("hash_mismatch", "HASH_MISMATCH"),
    ("mixed_version", "HASH_MISMATCH"),
    ("extra_module", "EXTRA_FILE_DENIED"),
    ("stale_bytecode", "EXTRA_FILE_DENIED"),
])
def test_b2_parser_refuses_an_unverified_root_tree_before_import(tmp_path, monkeypatch, case, code):
    b2, tree = _device_b2(tmp_path, monkeypatch)
    guard = tree / "pl/hil/fpga_image_guard.py"
    if case == "manifest_missing":           # also: a failed restore leaves it unpinned
        (tree / MANIFEST).unlink()
    elif case == "hash_mismatch":
        guard.write_bytes(guard.read_bytes() + b"# edited\n")
    elif case == "mixed_version":            # one module from another release
        guard.write_bytes(guard.read_bytes().replace(b"from __future__", b"from  __future__", 1))
    elif case == "extra_module":
        (tree / "pl/hil/sitecustomize.py").write_text("import os\n")
        (tree / "pl/hil/sitecustomize.py").chmod(0o644)
    elif case == "stale_bytecode":
        (tree / "pl/hil/__pycache__/fpga_image_guard.cpython-310.pyc").write_bytes(b"stale")
        (tree / "pl/hil/__pycache__/fpga_image_guard.cpython-310.pyc").chmod(0o644)
    with pytest.raises(b2.FpgaQualificationDenied, match=f"FPGA_ROOT_CODE_UNVERIFIED:.*{code}"):
        b2.load_root_manifest_parser()
    assert "pl.hil.fpga_image_root" not in sys.modules


def test_b2_parser_is_never_a_cached_module_of_an_earlier_tree(tmp_path, monkeypatch):
    b2, tree = _device_b2(tmp_path, monkeypatch)
    first = b2.load_root_manifest_parser()
    assert not hasattr(sys.modules["pl.hil.fpga_image_admission"], "B2_RELEASE_MARK")
    # The next release replaces the tree (long-running Bootstrap, no restart).
    admission = tree / "pl/hil/fpga_image_admission.py"
    admission.write_bytes(admission.read_bytes() + b"\nB2_RELEASE_MARK = 2\n")
    pin_root_tree(tree)
    second = b2.load_root_manifest_parser()
    assert second is not first
    assert sys.modules["pl.hil.fpga_image_admission"].B2_RELEASE_MARK == 2
    assert Path(second.__file__) == tree / "pl/hil/fpga_image_root.py"
    assert set(_tree(tree)) == verifier.CODE_FILES | {MANIFEST}


def test_b2_parser_refuses_a_tree_replaced_while_it_was_imported(tmp_path, monkeypatch):
    b2, tree = _device_b2(tmp_path, monkeypatch)
    real = b2.importlib.import_module

    def concurrent_update(name, *args, **kwargs):
        module = real(name, *args, **kwargs)
        pin_root_tree(tree)  # a Coordinator transaction wrote the manifest again
        return module
    monkeypatch.setattr(b2.importlib, "import_module", concurrent_update)
    with pytest.raises(b2.FpgaQualificationDenied, match="FPGA_ROOT_CODE_CHANGED"):
        b2.load_root_manifest_parser()


def test_b2_parser_refuses_a_module_resolved_outside_the_root_tree(tmp_path, monkeypatch):
    b2, tree = _device_b2(tmp_path, monkeypatch)
    real = b2.importlib.import_module
    elsewhere = tmp_path / "elsewhere/pl/hil"
    elsewhere.mkdir(parents=True)
    shutil.copyfile(tree / "pl/hil/fpga_image_guard.py", elsewhere / "fpga_image_guard.py")

    def shadowed(name, *args, **kwargs):
        module = real(name, *args, **kwargs)
        spec = importlib.util.spec_from_file_location("pl.hil.fpga_image_guard",
                                                      elsewhere / "fpga_image_guard.py")
        stray = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(stray)
        sys.modules["pl.hil.fpga_image_guard"] = stray
        return module
    monkeypatch.setattr(b2.importlib, "import_module", shadowed)
    with pytest.raises(b2.FpgaQualificationDenied, match="FPGA_ROOT_MANIFEST_PARSER_UNTRUSTED"):
        b2.load_root_manifest_parser()


def test_root_and_admission_refuse_a_tree_left_unpinned_by_a_failed_restore(tmp_path, monkeypatch):
    _seed_device(tmp_path)
    code_root = _seed_pinned_old_closure(tmp_path)
    real_write = deployment._write_private_atomic

    def disk_error(path, payload, mode):
        if path == code_root / "pl/hil/fpga_image_guard.py":
            raise OSError("disk error")
        real_write(path, payload, mode)
    monkeypatch.setattr(deployment, "_write_private_atomic", disk_error)
    with pytest.raises(deployment.DeploymentError, match="restore failed"):
        _coordinator(tmp_path, FullCopyInstaller()).execute(_request(tmp_path))
    monkeypatch.setattr(deployment, "_write_private_atomic", real_write)
    root = _root_module()
    _host_verifier(root, monkeypatch)
    with pytest.raises(root.ImageDeploymentDenied, match="MANIFEST_MISSING"):
        root.verify_code_closure(code_root)
    admission = _site_admission(code_root, monkeypatch)
    with pytest.raises(Exception):
        admission.verify_protected_tree(code_root)


def test_site_admission_rechecks_the_closure_before_any_fence_or_record():
    """Site admission's own check is ownership + private manifest; the
    per-file SHA256 check is the Root's trusted_local() -> verify_code_closure,
    which runs before the reload fence, the Site lock or the record."""
    text = (ROOT / "scripts/z2/plasma_swd_site_admission.py").read_text()
    admit = text[text.index("def admit("):]
    order = [admit.index(token) for token in (
        "verify_protected_tree()", "from pl.hil import fpga_image_root", "root.trusted_local()",
        "port.exclusive(", "_write_private(")]
    assert order == sorted(order)
    root = (ROOT / "pl/hil/fpga_image_root.py").read_text()
    trusted = root[root.index("def trusted_local("):]
    assert trusted.index("verify_code_closure()") < trusted.index("\ndef ", 1)
    # Every consumer is a fresh process (no module cache): Root entry -B -m,
    # Site admission -I -B per admission.
    adapter = (ROOT / "ps/runtime/ppu_site_adapter_abi5.py").read_text()
    assert '[str(self.python), "-I", "-B", str(self.admission), "admit", str(site)]' in adapter
    assert '"$python" -B -m "$module"' in (ROOT / "ps/root/z2/plasma-path2-root-entry").read_text()


def test_root_refuses_stale_bytecode_in_its_tree(tmp_path, monkeypatch):
    _seed_device(tmp_path)
    code_root = _seed_pinned_old_closure(tmp_path)
    root = _root_module()
    _host_verifier(root, monkeypatch)
    (code_root / "pl/hil/__pycache__/fpga_image_guard.cpython-310.pyc").write_bytes(b"stale")
    (code_root / "pl/hil/__pycache__/fpga_image_guard.cpython-310.pyc").chmod(0o644)
    with pytest.raises(root.ImageDeploymentDenied, match="EXTRA_FILE_DENIED"):
        root.verify_code_closure(code_root)


# ------------------------------------------ #2096 P1: release-built bytecode


needs_python_312 = pytest.mark.skipif(sys.version_info[:2] != (3, 12), reason="the Root's Python")


def _root_import(tree: Path) -> str:
    """Import the Root modules as Site admission does; returns Python's own trace."""
    probe = ("import sys; sys.path.insert(0, sys.argv[1]); sys.path.insert(1, sys.argv[1] + '/software/python');"
             "from pl.hil import fpga_image_guard, fpga_image_root; import plasma_interfaces.linux_mmio")
    done = subprocess.run([sys.executable, "-I", "-B", "-v", "-c", probe, str(tree)],
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr[-500:]
    return done.stderr


@needs_python_312
def test_the_root_starts_from_the_pinned_bytecode_but_never_from_an_outdated_one(tmp_path, monkeypatch):
    tree = tmp_path / "fpga-root"
    shutil.copytree(real_control_plane()[1] / "root-code", tree)
    pin_root_tree(tree)
    before = _tree(tree)
    trace = _root_import(tree)
    for source in verifier.CODE_SOURCES:
        assert f"code object from '{tree / verifier.bytecode_path(source)}'" in trace, source
    assert _tree(tree) == before                       # -B: nothing is written
    guard = tree / "pl/hil/fpga_image_guard.py"
    times = guard.stat()
    guard.write_bytes(guard.read_bytes().replace(b"import", b"import ", 1))
    os.utime(guard, ns=(times.st_atime_ns, times.st_mtime_ns))
    trace = _root_import(tree)                         # the source decides, not a time
    assert f"code object from '{tree / verifier.bytecode_path('pl/hil/fpga_image_guard.py')}'" not in trace
    with pytest.raises(verifier.PrivilegedSourceDenied, match="HASH_MISMATCH"):
        _verify(tree, monkeypatch)


@pytest.mark.parametrize(("change", "code"), [
    ("changed", "HASH_MISMATCH"), ("missing", "INVENTORY_MISMATCH"), ("unpinned", "MANIFEST_INVALID")])
def test_root_bytecode_is_pinned_like_its_source(tmp_path, monkeypatch, change, code):
    tree = tmp_path / "fpga-root"
    shutil.copytree(real_control_plane()[1] / "root-code", tree)
    pin_root_tree(tree)
    assert _verify(tree, monkeypatch)["code_files"] == 2 * len(verifier.CODE_SOURCES)
    relative = verifier.bytecode_path("pl/hil/fpga_image_root.py")
    if change == "changed":
        (tree / relative).write_bytes((tree / relative).read_bytes()[:-1] + b"?")
    elif change == "missing":
        (tree / relative).unlink()
    else:
        manifest = json.loads((tree / MANIFEST).read_text())
        del manifest["files"][relative]
        (tree / MANIFEST).write_text(json.dumps(manifest))
    with pytest.raises(verifier.PrivilegedSourceDenied, match=code):
        _verify(tree, monkeypatch)


@pytest.mark.parametrize("fails", [True, False])
def test_an_older_release_without_bytecode_installs_and_rolls_back(tmp_path, monkeypatch, fails):
    """The release before #2096 P1 pins only sources. A failed downgrade must
    bring the pinned bytecode back, or the Root would refuse its own tree."""
    from . import test_ppu_bootstrap_deployment as release_fixture
    _seed_device(tmp_path)
    code_root = _seed_pinned_old_closure(tmp_path)
    before = _tree(code_root)
    shipped, load = release_fixture.release_with_root_code, deployment._root_code_verifier

    def without_bytecode(extract_to):
        root = shipped(extract_to)
        for cache in list((root / "runtime/root-code").rglob("__pycache__")):
            shutil.rmtree(cache)
        return root

    def older_verifier(plane):
        module = load(plane)
        module.CODE_FILES = module.CODE_SOURCES
        return module
    monkeypatch.setattr(release_fixture, "release_with_root_code", without_bytecode)
    monkeypatch.setattr(deployment, "_root_code_verifier", older_verifier)
    coordinator = _coordinator(tmp_path, FullCopyInstaller(fail_install=fails))
    if fails:
        with pytest.raises(deployment.DeploymentError, match="restored"):
            coordinator.execute(_request(tmp_path))
        assert _tree(code_root) == before
        assert _verify(code_root, monkeypatch)["status"] == "VERIFIED_NOT_EXECUTED"
    else:
        assert coordinator.execute(_request(tmp_path))["result"] == "PASS"
        assert set(_tree(code_root)) == verifier.CODE_SOURCES | {MANIFEST}


# ----------------------------- D-1: Root code changes reuse owner authorization


@pytest.mark.parametrize("case,code", [
    ("missing", "OWNER_AUTHORIZATION_REQUIRED"),
    ("bundle_action", "OWNER_AUTHORIZATION_ACTION_MISMATCH"),
    ("other_bytes", "OWNER_AUTHORIZATION_SUBJECT_MISMATCH"),
    ("other_upload", "OWNER_AUTHORIZATION_TRANSACTION_MISMATCH"),
    ("other_credential", "OWNER_AUTHORIZATION_INVALID"),
])
def test_runtime_update_without_the_exact_owner_operation_is_refused_before_queueing(
        tmp_path, case, code):
    from .ppu_owner_authorization_fixture import authorize, machine_id_file
    from .test_ppu_single_deployment_entry_gate1 import _host_only_server, _runtime_request, bootstrap

    paths = bootstrap.ServicePaths(state_root=tmp_path / "bootstrap",
                                   machine_id_path=machine_id_file(tmp_path))
    runs = []
    server = _host_only_server(paths, lambda *a, **k: runs.append(a))
    request = _runtime_request(paths)
    if case == "missing":
        request.pop("authorization")
    elif case == "bundle_action":
        request["authorization"] = authorize(paths, "bundle.install", "e" * 64, "a" * 32)
    elif case == "other_bytes":
        request["authorization"] = authorize(paths, "runtime.deploy", "f" * 64, "a" * 32)
    elif case == "other_upload":
        request["authorization"] = authorize(paths, "runtime.deploy", "e" * 64, "b" * 32)
    else:
        request["authorization"] = authorize(paths, "runtime.deploy", "e" * 64, "a" * 32,
                                             token="another-console-credential-" + "z" * 16)
    with pytest.raises(bootstrap.BootstrapServiceError, match=code):
        server.start_deployment(request)
    assert not paths.deployment_record.exists() and runs == []
    assert server.deployment_thread is None
