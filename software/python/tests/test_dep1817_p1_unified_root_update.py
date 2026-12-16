"""#1817 P1: one deployment authority for all PPU software, Root code included.

The protected Root FPGA code closure is part of the Bootstrap control plane
(/opt/plasma/bootstrap). It is replaced, verified and rolled back by the same
Coordinator transaction as the Runtime, under the Root lock and the PPU reload
fence, and pinned by a manifest written last. Host-only: no PL, no Z2.
"""
from __future__ import annotations

import ast
import fcntl
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

from .ppu_control_plane_fixture import staged_control_plane, verify_real_control_plane
from .test_ppu_bootstrap_deployment import _paths, _request, deployment
from .test_ppu_full_copy_deployment import FullCopyInstaller, _coordinator, _seed_device, _tree

ROOT = Path(__file__).resolve().parents[3]
MANIFEST = ".plasma-privileged-code.json"

_spec = importlib.util.spec_from_file_location(
    "dep1817_privileged_source", staged_control_plane() / "ppu_privileged_source.py")
verifier = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(verifier)


def _verify(install_root: Path, monkeypatch) -> dict:
    # Host confinement only: the real check also requires a root-owned chain to /.
    monkeypatch.setattr(verifier, "_parent_chain",
                        lambda path, uid: verifier._trusted(path, uid=uid, directory=True))
    return verifier.verify_source(install_root, expected_uid=os.getuid())


# ----------------------------------------------------------- import closure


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
    pinned = {rel[:-3].replace("/", ".") for rel in verifier.CODE_FILES if rel.startswith("pl/")}
    for rel in sorted(r for r in verifier.CODE_FILES if r.startswith("pl/")):
        for name in _imports(ROOT / rel):
            top = name.split(".")[0]
            assert top in sys.stdlib_module_names or name in pinned, (rel, name)


def test_no_control_plane_top_level_name_shadows_stdlib_or_the_root_package():
    # The Root runs `python -B -m pl.hil.fpga_image_root` with the Bootstrap
    # tree first on sys.path: no other file there may stand in for a module.
    plane = verify_real_control_plane()
    tops = {Path(rel).parts[0] for rel in plane.files}
    for top in tops:
        stem = top[:-3] if top.endswith(".py") else top
        assert stem not in sys.stdlib_module_names, top
    assert {rel for rel in plane.files if rel.startswith("pl/")} == {
        rel for rel in verifier.CODE_FILES if rel.startswith("pl/")}
    assert {rel for rel in plane.files if rel.startswith("software/python/plasma_interfaces/")} == {
        rel for rel in verifier.CODE_FILES if rel.startswith("software/")}


def test_root_entry_runs_only_from_the_bootstrap_tree_without_bytecode():
    entry = (ROOT / "ps/root/z2/plasma-path2-root-entry").read_text()
    assert "root=/opt/plasma/bootstrap\n" in entry
    assert "/opt/plasma/privileged" not in entry and "/usr/local/libexec" not in entry
    assert 'PYTHONPATH="$root"' in entry and "PYTHONDONTWRITEBYTECODE=1" in entry
    assert '"$python" -B -m "$module"' in entry
    root = (ROOT / "pl/hil/fpga_image_root.py").read_text()
    trusted = root[root.index("def trusted_local("):]
    trusted = trusted[:trusted.index("\ndef ", 1)]
    assert "verify_code_closure()" in trusted


# ------------------------------------------------ one Coordinator transaction


def test_runtime_deploy_installs_a_verifiable_root_closure_and_entry(tmp_path, monkeypatch):
    state = _seed_device(tmp_path)
    before = {name: path.read_bytes() for name, path in state.items()}
    paths = _paths(tmp_path)
    stale = paths.bootstrap_install_root / "pl/hil/__pycache__/fpga_image_root.cpython-311.pyc"
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_bytes(b"left by an earlier import")
    result = _coordinator(tmp_path, FullCopyInstaller()).execute(_request(tmp_path))
    assert result["result"] == "PASS"
    install = paths.bootstrap_install_root
    assert not stale.parent.exists()
    assert _verify(install, monkeypatch)["status"] == "VERIFIED_NOT_EXECUTED"
    plane = verify_real_control_plane()
    pinned = json.loads((install / MANIFEST).read_text())["files"]
    assert set(pinned) == verifier.CODE_FILES
    assert all(plane.files[name] == digest for name, digest in pinned.items())
    entry = install / "z2/plasma-path2-root-entry"
    assert entry.read_bytes() == (plane.root / "z2/plasma-path2-root-entry").read_bytes()
    assert entry.stat().st_mode & 0o022 == 0
    # Never the FPGA journal, the Active Set, seals or identities.
    assert {name: path.read_bytes() for name, path in state.items()} == before



def _site_admission(install: Path, monkeypatch):
    """The Site admission shipped inside the pinned engine, run on the host:
    the installing user stands in for uid 0 and directories above the
    install root for the root-owned parent chain (host confinement only)."""
    spec = importlib.util.spec_from_file_location(
        "dep1817_site_admission", ROOT / "scripts/z2/plasma_swd_site_admission.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    real_stat, uid = os.stat, os.getuid()

    def host_as_root(path, st):
        inside = Path(path) == install or install in Path(path).parents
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


def test_site_admission_accepts_the_installed_root_closure(tmp_path, monkeypatch):
    import hashlib
    _seed_device(tmp_path)
    assert _coordinator(tmp_path, FullCopyInstaller()).execute(_request(tmp_path))["result"] == "PASS"
    install = _paths(tmp_path).bootstrap_install_root
    manifest = install / MANIFEST
    assert manifest.stat().st_mode & 0o777 == 0o600
    admission = _site_admission(install, monkeypatch)
    assert admission.PROTECTED_ROOT == Path("/opt/plasma/bootstrap")
    assert admission.verify_protected_tree(install) == hashlib.sha256(manifest.read_bytes()).hexdigest()
    manifest.chmod(0o644)
    with pytest.raises(Exception, match="FILE_NOT_ROOT_PRIVATE"):
        admission.verify_protected_tree(install)


@pytest.mark.parametrize("fence", ["root_lock", "reload_fence"])
def test_root_fence_busy_refuses_before_any_control_plane_change(tmp_path, fence):
    _seed_device(tmp_path)
    paths = _paths(tmp_path)
    held = paths.root_lock_dir / "supervisor.lock" if fence == "root_lock" else paths.reload_fence
    held.parent.mkdir(parents=True, exist_ok=True)
    old_tree = _tree(paths.bootstrap_install_root)
    installer = FullCopyInstaller()
    fd = os.open(held, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)  # a Root operation / Site admission in progress
        with pytest.raises(deployment.DeploymentError, match=f"ROOT_CODE_FENCE_BUSY:{held.name}"):
            _coordinator(tmp_path, installer).execute(_request(tmp_path))
    finally:
        os.close(fd)
    assert _tree(paths.bootstrap_install_root) == old_tree
    assert "activate" not in installer.calls
    journal = json.loads(paths.journal.read_text())
    assert journal["state"] == "verify_failed"


def test_root_code_is_replaced_only_while_both_fences_are_held(tmp_path, monkeypatch):
    _seed_device(tmp_path)
    paths = _paths(tmp_path)
    coordinator = _coordinator(tmp_path, FullCopyInstaller())
    real = coordinator._install_control_plane_fenced
    probes = []

    def probe(*args, **kwargs):
        for lock in (paths.root_lock_dir / "supervisor.lock", paths.reload_fence):
            fd = os.open(lock, os.O_RDWR)
            try:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                probes.append(lock.name)
            finally:
                os.close(fd)
        return real(*args, **kwargs)

    monkeypatch.setattr(coordinator, "_install_control_plane_fenced", probe)
    assert coordinator.execute(_request(tmp_path))["result"] == "PASS"
    assert probes == ["supervisor.lock", "plasma-mmio.lock"]


def test_rollback_restores_root_code_only_while_both_fences_are_held(tmp_path, monkeypatch):
    _seed_device(tmp_path)
    paths = _paths(tmp_path)
    coordinator = _coordinator(tmp_path, FullCopyInstaller(fail_install=True))
    real = coordinator._restore_control_plane_fenced
    probes = []

    def probe(snapshot):
        for lock in (paths.root_lock_dir / "supervisor.lock", paths.reload_fence):
            fd = os.open(lock, os.O_RDWR)
            try:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                probes.append(lock.name)
            finally:
                os.close(fd)
        return real(snapshot)

    monkeypatch.setattr(coordinator, "_restore_control_plane_fenced", probe)
    with pytest.raises(deployment.DeploymentError):
        coordinator.execute(_request(tmp_path))
    assert probes == ["supervisor.lock", "plasma-mmio.lock"]


def _seed_pinned_old_closure(tmp_path) -> Path:
    install = _paths(tmp_path).bootstrap_install_root
    for directory in (install, *(p for p in install.rglob("*") if p.is_dir())):
        directory.chmod(0o755)  # as a root-owned factory tree (test umask may be 002)
    (install / MANIFEST).write_bytes(verifier.manifest_bytes(install))
    (install / MANIFEST).chmod(0o600)
    return install


@pytest.mark.parametrize("failure", ["activation", "manifest_not_release"])
def test_failure_after_root_code_replacement_restores_the_old_pinned_closure(
        tmp_path, monkeypatch, failure):
    _seed_device(tmp_path)
    install = _seed_pinned_old_closure(tmp_path)
    old_tree = _tree(install)
    assert _verify(install, monkeypatch)["status"] == "VERIFIED_NOT_EXECUTED"
    installer = FullCopyInstaller(fail_install=failure == "activation")
    coordinator = _coordinator(tmp_path, installer)
    if failure == "manifest_not_release":
        # The copy finished and the manifest was written, but it does not pin
        # the release's bytes (e.g. a different verifier): never committed.
        real = coordinator._install_control_plane_fenced

        def tamper(*args, **kwargs):
            original = deployment.json.loads

            def lying(raw, *a, **k):
                data = original(raw, *a, **k)
                if isinstance(data, dict) and set(data) == {"schema", "files"}:
                    data["files"] = {name: "0" * 64 for name in data["files"]}
                return data
            monkeypatch.setattr(deployment.json, "loads", lying)
            try:
                return real(*args, **kwargs)
            finally:
                monkeypatch.setattr(deployment.json, "loads", original)
        monkeypatch.setattr(coordinator, "_install_control_plane_fenced", tamper)
    with pytest.raises(deployment.DeploymentError):
        coordinator.execute(_request(tmp_path))
    assert _tree(install) == old_tree  # closure, manifest and entry restored byte-exact
    assert _verify(install, monkeypatch)["status"] == "VERIFIED_NOT_EXECUTED"


def test_partial_root_code_copy_is_restored_and_never_verifies_mixed(tmp_path, monkeypatch):
    _seed_device(tmp_path)
    install = _seed_pinned_old_closure(tmp_path)
    old_tree = _tree(install)
    coordinator = _coordinator(tmp_path, FullCopyInstaller())
    seen = {}

    def half_install(plane, verified, transaction_id):
        with coordinator._root_code_fence(blocking=False):
            # New Root module written, manifest still the old one: a crash here
            # leaves a closure the Root refuses (mixed versions fail closed).
            target = install / "pl/hil/fpga_image_guard.py"
            target.write_bytes((plane.root / "pl/hil/fpga_image_guard.py").read_bytes() + b"\n# new\n")
            with pytest.raises(verifier.PrivilegedSourceDenied, match="HASH_MISMATCH"):
                _verify(install, monkeypatch)
            seen["mixed"] = True
            raise OSError("power lost during control-plane copy")

    monkeypatch.setattr(coordinator, "_install_control_plane", half_install)
    with pytest.raises(deployment.DeploymentError, match="control plane"):
        coordinator.execute(_request(tmp_path))
    assert seen == {"mixed": True}
    assert _tree(install) == old_tree
    assert _verify(install, monkeypatch)["status"] == "VERIFIED_NOT_EXECUTED"


# ------------------------------------------------------ retired second tree


def _seed_legacy(tmp_path) -> dict[str, Path]:
    paths = _paths(tmp_path)
    legacy = {
        "tree": paths.product_root / "privileged/fpga-root/pl/hil/fpga_image_root.py",
        "previous": paths.product_root / "privileged/fpga-root.previous/pl/hil/fpga_image_root.py",
        "transaction": paths.product_root / "privileged/fpga-root.transaction.json",
        "entry": paths.legacy_root_entry,
    }
    for path in legacy.values():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# retired\n")
    return legacy


def test_retired_root_tree_and_entry_are_removed_only_after_commit(tmp_path):
    state = _seed_device(tmp_path)
    legacy = _seed_legacy(tmp_path)
    fpga_journal = state["fpga"].read_bytes()
    with pytest.raises(deployment.DeploymentError):
        _coordinator(tmp_path, FullCopyInstaller(fail_install=True)).execute(_request(tmp_path))
    assert all(path.exists() for path in legacy.values())  # rolled back: untouched
    assert _coordinator(tmp_path, FullCopyInstaller()).execute(_request(tmp_path))["result"] == "PASS"
    assert not any(path.exists() for path in legacy.values())
    assert not (_paths(tmp_path).product_root / "privileged").exists()
    assert state["fpga"].read_bytes() == fpga_journal  # /var/lib/plasma-privileged kept


def test_legacy_cleanup_failure_never_fails_a_committed_release(tmp_path, monkeypatch):
    _seed_device(tmp_path)
    _seed_legacy(tmp_path)
    coordinator = _coordinator(tmp_path, FullCopyInstaller())
    real_rmtree = deployment.shutil.rmtree

    def refuse(path, *args, **kwargs):
        if "privileged" in str(path):
            raise PermissionError(path)
        return real_rmtree(path, *args, **kwargs)
    monkeypatch.setattr(deployment.shutil, "rmtree", refuse)
    result = coordinator.execute(_request(tmp_path))
    assert result["result"] == "PASS"
    assert json.loads(_paths(tmp_path).journal.read_text())["state"] == "runtime_active"


# --------------------------------------------- separate Root upgrade retired


def test_no_separate_root_upgrade_tool_or_second_install_path_remains():
    assert not (ROOT / "ps/root/ppu-privileged-source-install.py").exists()
    installer = (ROOT / "ps/bootstrap/ppu-bootstrap-installer.py").read_text()
    for retired in ("privileged/fpga-root", "/usr/local/libexec/plasma/z2-path2-root-entry",
                    "ppu-privileged-source-install"):
        assert retired not in installer, retired
    # (The Coordinator names the retired paths only to delete them after commit.)
    for path in ("scripts/z2/plasma_swd_site_admission.py",
                 "scripts/plasma_development_stage_transport.py", "pl/hil/fpga_image_root.py"):
        text = (ROOT / path).read_text()
        assert "/opt/plasma/privileged/fpga-root" not in text, path
        assert "/usr/local/libexec/plasma/z2-path2-root-entry" not in text, path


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
    install = _seed_pinned_old_closure(tmp_path)
    root = _root_module()
    _host_verifier(root, monkeypatch)
    assert root.verify_code_closure(install)["status"] == "VERIFIED_NOT_EXECUTED"
    (install / "pl/hil/fpga_image_admission.py").write_text("# newer, manifest not yet written\n")
    with pytest.raises(root.ImageDeploymentDenied,
                       match="ROOT_CODE_CLOSURE_UNVERIFIED:PRIVILEGED_CODE_HASH_MISMATCH"):
        root.verify_code_closure(install)
    (install / MANIFEST).unlink()
    with pytest.raises(root.ImageDeploymentDenied, match="MANIFEST_MISSING"):
        root.verify_code_closure(install)


def test_root_refuses_an_unprotected_verifier(tmp_path):
    root = _root_module()
    verifier_file = tmp_path / "ppu_privileged_source.py"
    verifier_file.write_text("raise SystemExit('must never run')\n")
    with pytest.raises(Exception, match="Unprotected"):
        root.verify_code_closure(tmp_path)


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
