"""PR-B Full-Copy Deployment: Runtime + Bootstrap + Site Worker v3 + Adapter.

Host-only. One Bootstrap deployment transaction (same coordinator, lock and
journal) verifies the Runtime release's same-commit control plane, installs it
into the Bootstrap tree with a durable snapshot, activates the Runtime through
the existing installer and restores both on failure. Nothing here touches
systemd, Z2, FPGA or a DUT.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import types
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace

import pytest

from .ppu_control_plane_fixture import (
    PROTOCOL, installed_control_plane, real_control_plane, verify_real_control_plane,
    write_control_plane,
)
from .test_ppu_bootstrap_deployment import FakeInstaller, _paths, _request, deployment
from .test_ppu_z2_installer import _fake_release, installer as z2_installer
from .ppu_control_plane_fixture import control_plane_or_script, staged_control_plane

ROOT = Path(__file__).resolve().parents[3]
CORE, _RUNTIME, _MANIFEST = real_control_plane()


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _tree(root: Path) -> dict[str, str]:
    return {p.relative_to(root).as_posix(): _sha(p)
            for p in sorted(root.rglob("*")) if p.is_file() and not p.is_symlink()}


@lru_cache(maxsize=1)
def _bootstrap_installer():
    import importlib.util
    import sys
    spec = importlib.util.spec_from_file_location(
        "ppu_full_copy_test_bootstrap_installer", staged_control_plane() / "ppu-bootstrap-installer.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


# --------------------------------------------------------------------------- fixtures


class FullCopyInstaller(FakeInstaller):
    """Fake activation; real control-plane verification on the repo's files."""

    def __init__(self, *, fail_install=None, tamper_snapshot=False, **kwargs):
        super().__init__(fail_install=fail_install, **kwargs)
        self.tamper_snapshot = tamper_snapshot
        self.seen_at_activation: dict[str, str] | None = None
        self.install_root: Path | None = None

    def install_release(self, verified, **kwargs):
        self.calls.append("activate")
        if self.install_root is not None:
            self.seen_at_activation = _tree(self.install_root)
        if self.fail_install:
            # Same contract as the real core: control plane restored first,
            # its failure is a rollback failure.
            if self.tamper_snapshot:
                for stored in self.snapshot_root.rglob("files/*"):
                    if stored.is_file():
                        stored.write_bytes(b"corrupted")
            try:
                kwargs["on_rollback"]()
            except Exception as exc:
                raise RuntimeError(f"activation failed; rollback also failed ({exc})") from exc
            raise RuntimeError("activation failed and previous configuration/release was restored")
        health = kwargs["health_check"](kwargs["gateway_host"])
        return {"result": "PASS", "release_id": verified.release_id, "gateway_readiness": health}


def _coordinator(tmp_path: Path, installer, quiesce=None):
    counter = iter([100.0 + i for i in range(60)])
    installer.install_root = _paths(tmp_path).bootstrap_install_root
    installer.snapshot_root = _paths(tmp_path).control_plane_snapshots
    installer.test_systemd_root = _paths(tmp_path).systemd_root
    return deployment.DeploymentCoordinator(
        paths=_paths(tmp_path), installer=installer,
        clock=lambda: next(counter), transaction_id_factory=lambda: "tx-full-copy",
        runtime_restart_quiesce=quiesce or (lambda: installer.calls.append("quiesce")),
    )


def _seed_device(tmp_path: Path) -> dict[str, Path]:
    """Previous Bootstrap tree plus device identity / recovery / Site state."""
    paths = _paths(tmp_path)
    old = paths.bootstrap_install_root
    shutil.copytree(_RUNTIME / "control-plane", old)
    (old / "control-plane-manifest.json").unlink()
    (old / "ppu_site_worker.py").write_text('PROTOCOL = "plasma.ppu.site-worker.v2"\n')
    (old / "ppu_asset_set.py").write_text("# previous asset helper without resource identity\n")
    (old / "ppu-bootstrap-installer.py").unlink()  # pre-Full-Copy factory lacked it
    state = {
        "controller": paths.bootstrap_state_root / "controller" / "controller.json",
        "enrollment": paths.bootstrap_state_root / "enrollment.json",
        "seal": tmp_path / "var" / "lib" / "plasma-site-worker" / "seals" / "site-2.json",
        "engine": paths.config_root / "site-worker-engine.json",
        "fpga": tmp_path / "var" / "lib" / "plasma-privileged" / "fpga-deployment-state.json",
        "active_set": paths.product_root / "assets" / "active.json",
    }
    for name, path in state.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        if name == "engine":
            path.write_text(json.dumps({"adapter_driver": "plasma_swd", "driver_abi": 5}))
        else:
            path.write_text(json.dumps({"state": name, "safe_off": "SAFE_OFF_MODE_OFF_VERIFIED"}))
    systemd = paths.systemd_root
    systemd.mkdir(parents=True, exist_ok=True)
    for unit in ("plasma-site-worker.service", "plasma-package-control.service"):
        (systemd / unit).write_text("[Service]\n")
    return state


# ------------------------------------------------------------- release-side contract


def test_real_control_plane_is_the_bootstrap_installer_file_set_and_one_protocol():
    plane = verify_real_control_plane()
    assert set(plane.files) == set(_bootstrap_installer().control_plane_files())
    assert "ppu-bootstrap-installer.py" in plane.files
    assert {"ppu_site_adapter_iic.py", "ppu_site_adapter_spi.py", "z2/plasma_iic_site_admission.py",
            "z2/plasma_swd_site_admission.py", "z2/plasma_spi_site_admission.py",
            "software/native/pin_router/plasma_pin_router.c",
            "software/native/pin_router/plasma_pin_router.h"} <= set(plane.files)
    from plasma_interfaces.site_worker_c3 import PROTOCOL as runtime_protocol
    assert plane.site_worker_protocol == runtime_protocol == "plasma.ppu.site-worker.v3"
    assert plane.manifest["site_adapter"] == {"module": "ppu_site_adapter_abi5.py",
                                              "driver_abi": {"plasma_swd": [5]}}
    for name, digest in plane.files.items():
        source = ROOT / name if name.startswith(("pl/", "software/")) else control_plane_or_script(name)
        assert _sha(source) == digest, name


def test_release_verifier_requires_the_bundled_control_plane(tmp_path: Path):
    good = z2_installer.verify_release(_fake_release(tmp_path / "good"),
                                       extract_to=tmp_path / "good-x")
    assert z2_installer.verify_control_plane(good).site_worker_protocol == PROTOCOL
    with pytest.raises(z2_installer.Z2InstallerError, match="RELEASE_CONTROL_PLANE_MISSING"):
        z2_installer.verify_release(_fake_release(tmp_path / "old", control_plane=False),
                                    extract_to=tmp_path / "old-x")


def _runtime(tmp_path: Path, **kwargs) -> tuple[Path, dict]:
    runtime = tmp_path / "runtime"
    return runtime, {"control_plane": write_control_plane(runtime, **kwargs)}


def _rewrite_manifest(runtime: Path, mutate) -> None:
    path = runtime / "control-plane" / "control-plane-manifest.json"
    manifest = json.loads(path.read_text())
    mutate(manifest)
    path.write_text(json.dumps(manifest))


@pytest.mark.parametrize("case,code", [
    ("runtime_v3_worker_v2", "RELEASE_SITE_WORKER_PROTOCOL_MISMATCH"),
    ("tampered_file", "SHA-256 mismatch"),
    ("unlisted_file", "file set mismatch"),
    ("missing_required", "RELEASE_CONTROL_PLANE_INCOMPLETE"),
    ("unsafe_path", "unsafe control-plane path"),
    ("bad_abi", "site_adapter ABI"),
    ("worker_source_disagrees", "bundled Worker source"),
    ("undeclared", "RELEASE_CONTROL_PLANE_MISSING"),
    ("bad_schema", "manifest schema"),
])
def test_control_plane_verifier_rejects(tmp_path: Path, case: str, code: str):
    runtime, manifest = _runtime(tmp_path, worker_protocol=(
        "plasma.ppu.site-worker.v2" if case == "runtime_v3_worker_v2" else None))
    root = runtime / "control-plane"
    if case == "tampered_file":
        (root / "ppu_site_adapter_abi5.py").write_text("# swapped adapter\n")
    elif case == "unlisted_file":
        (root / "ppu_extra.py").write_text("# not in manifest\n")
    elif case == "missing_required":
        _rewrite_manifest(runtime, lambda m: m["files"].pop("ppu_site_engine.py"))
        (root / "ppu_site_engine.py").unlink()
    elif case == "unsafe_path":
        _rewrite_manifest(runtime, lambda m: m["files"].update({"../escape.py": "0" * 64}))
    elif case == "bad_abi":
        _rewrite_manifest(runtime, lambda m: m["site_adapter"].update(driver_abi={"plasma_swd": ["5"]}))
    elif case == "worker_source_disagrees":
        (root / "ppu_site_worker.py").write_text('PROTOCOL = "plasma.ppu.site-worker.v2"\n')
        digest = _sha(root / "ppu_site_worker.py")
        _rewrite_manifest(runtime, lambda m: m["files"].update({"ppu_site_worker.py": digest}))
    elif case == "undeclared":
        manifest = {}
    elif case == "bad_schema":
        _rewrite_manifest(runtime, lambda m: m.update(schema="plasma.ppu.control-plane.v0"))
    with pytest.raises(CORE.Z2InstallerError, match=re.escape(code)):
        CORE.verify_control_plane_tree(runtime, manifest)


def test_factory_bundle_ci_ships_every_bootstrap_script():
    """The factory bundle (refresh path) and the Runtime release ship one set."""
    workflow = (ROOT / ".github" / "workflows" / "ppu-bootstrap.yml").read_text()
    module = _bootstrap_installer()
    for name in (*module.REQUIRED_SCRIPTS, *module.B3_FILES):
        source = module.control_plane_source(ROOT, name).relative_to(ROOT).as_posix()
        if name.endswith(".json"):
            assert f"cp {source}" in workflow, name
        else:
            assert f"{source} \\" in workflow, name


# --------------------------------------------------------------- coordinator: success


def test_full_copy_installs_runtime_and_same_commit_control_plane_in_one_transaction(tmp_path: Path):
    state = _seed_device(tmp_path)
    state_before = {name: path.read_bytes() for name, path in state.items()}
    installer = FullCopyInstaller()
    paths = _paths(tmp_path)
    seen_at_quiesce: dict[str, str] = {}

    def quiesce():
        installer.calls.append("quiesce")
        seen_at_quiesce.update(_tree(paths.bootstrap_install_root))

    old_tree = _tree(paths.bootstrap_install_root)
    result = _coordinator(tmp_path, installer, quiesce).execute(_request(tmp_path))

    assert result["result"] == "PASS"
    assert installer.calls == ["verify", "python", "baseline", "previous", "stage", "quiesce",
                               ("systemctl", "daemon-reload"),
                               ("systemctl", "enable", "--no-reload", "plasma-bootstrap.service", "plasma-enroll-boot.service"),
                               "activate", "health"]
    # Quiesce precedes any control-plane change; the Runtime restart sees the new set.
    assert seen_at_quiesce == old_tree
    wants = paths.systemd_root / "multi-user.target.wants"
    for name in ("plasma-bootstrap.service", "plasma-enroll-boot.service"):
        assert (wants / name).resolve(strict=True) == (paths.systemd_root / name).resolve(strict=True)
    plane = verify_real_control_plane()
    installed = _tree(paths.bootstrap_install_root)
    assert {k: v for k, v in installed.items() if k != "control-plane.json"} == dict(plane.files)
    # #1817 P1: the one Root code tree holds exactly the release's root-code,
    # pinned by a root-private manifest written last.
    code_root = paths.root_code_root
    released = _tree(real_control_plane()[1] / "root-code")
    root_manifest = json.loads((code_root / ".plasma-privileged-code.json").read_text())
    assert root_manifest["files"] == released
    assert {k: v for k, v in _tree(code_root).items()
            if k != ".plasma-privileged-code.json"} == released
    assert (code_root / ".plasma-privileged-code.json").stat().st_mode & 0o777 == 0o600
    assert installer.seen_at_activation == installed
    identity = json.loads((paths.bootstrap_install_root / "control-plane.json").read_text())
    assert identity["release_git_sha"] == "a" * 40
    assert identity["release_id"] == "1.2.3-aaaaaaaaaaaa"
    assert identity["site_worker_protocol"] == "plasma.ppu.site-worker.v3"
    assert identity["control_plane_manifest_sha256"] == plane.manifest_sha256
    assert result["control_plane"]["identity"] == identity
    assert {"ppu_site_worker.py", "ppu_asset_set.py", "ppu-bootstrap-installer.py"} <= set(
        result["control_plane"]["changed_files"])
    assert result["control_plane"]["bootstrap_service_restart_required"] is True
    plan = {item["component"]: item["action"] for item in result["component_plan"]}
    assert plan["bootstrap-control-plane"] == "update" and plan["services"] == "restart"
    journal = json.loads(paths.journal.read_text())
    assert journal["state"] == "runtime_active" and journal["source_commit"] == "a" * 40
    # Device identity, controller, enrollment, seals, engine pin, FPGA and Active Set untouched.
    assert {name: path.read_bytes() for name, path in state.items()} == state_before
    snapshot = Path(result["control_plane"]["snapshot"])
    assert snapshot.parent == paths.control_plane_snapshots
    assert snapshot.stat().st_mode & 0o077 == 0


def test_update_restores_missing_bootstrap_enablement_link_when_unit_bytes_match(tmp_path):
    paths = _paths(tmp_path)
    installer = FullCopyInstaller()
    coordinator = _coordinator(tmp_path, installer)
    request = _request(tmp_path)
    coordinator.execute(request)
    bootstrap = paths.systemd_root / "multi-user.target.wants" / "plasma-bootstrap.service"
    bootstrap.unlink()
    installer.calls.clear()
    coordinator = deployment.DeploymentCoordinator(paths=paths, installer=installer,
        transaction_id_factory=lambda: "tx-full-copy-enablement-repair",
        runtime_restart_quiesce=lambda: installer.calls.append("quiesce"))
    coordinator.execute(request)
    assert bootstrap.resolve(strict=True) == (paths.systemd_root / "plasma-bootstrap.service").resolve()
    assert ("systemctl", "enable", "--no-reload", "plasma-bootstrap.service",
            "plasma-enroll-boot.service") in installer.calls


@pytest.fixture
def repeat_deployment(tmp_path):
    # Model the root-owned device directory permissions regardless of the host umask.
    umask = os.umask(0o022)
    try:
        paths = _paths(tmp_path)
        _seed_device(tmp_path)
        request = _request(tmp_path)
        _coordinator(tmp_path, FullCopyInstaller()).execute(request)
        installer = FullCopyInstaller()
        coordinator = deployment.DeploymentCoordinator(
            paths=paths, installer=installer, clock=lambda: 500.0,
            transaction_id_factory=lambda: "tx-second", runtime_restart_quiesce=lambda: None)
        yield paths, request, coordinator
    finally:
        os.umask(umask)


def _file_versions(root):
    return {name: ((info := (root / name).stat()).st_ino, info.st_mtime_ns)
            for name in _tree(root) if name != deployment.CONTROL_PLANE_IDENTITY}


def test_redeploying_the_same_release_changes_nothing_and_needs_no_bootstrap_restart(repeat_deployment):
    paths, request, coordinator = repeat_deployment
    boot_before = _file_versions(paths.bootstrap_install_root)
    root_before = _file_versions(paths.root_code_root)
    again = coordinator.execute(request)
    assert again["control_plane"]["changed_files"] == []
    assert again["control_plane"]["bootstrap_service_restart_required"] is False
    plan = {item["component"]: item for item in again["component_plan"]}
    assert plan["bootstrap-control-plane"] == {"component": "bootstrap-control-plane",
                                               "action": "reuse", "changed_files": 0}
    assert _file_versions(paths.bootstrap_install_root) == boot_before
    assert _file_versions(paths.root_code_root) == root_before
    snapshot = Path(again["control_plane"]["snapshot"])
    assert set(_tree(snapshot)) == {"index.json", "files/control-plane.json", *(
        "systemd/" + name for name in ("plasma-bootstrap.service", "plasma-enroll-boot.service",
                                     "plasma-package-control.service", "plasma-site-worker.service"))}
    assert {p.name for p in paths.control_plane_snapshots.iterdir()} == {"tx-full-copy", "tx-second"}


@pytest.mark.parametrize("component", ["bootstrap", "root-code"])
@pytest.mark.parametrize("drift", ["digest", "mode", "hardlink"])
def test_drift_is_snapshotted_and_repaired_without_rewriting_other_component(
        repeat_deployment, component, drift):
    paths, request, coordinator = repeat_deployment
    if component == "bootstrap":
        target = paths.bootstrap_install_root / "ppu_site_worker.py"
        untouched = paths.root_code_root
        stored = "files/ppu_site_worker.py"
        reported = "ppu_site_worker.py"
    else:
        target = paths.root_code_root / deployment.ROOT_CODE_MANIFEST
        untouched = paths.bootstrap_install_root
        stored = reported = f"root-code/{deployment.ROOT_CODE_MANIFEST}"
    good, mode = target.read_bytes(), target.stat().st_mode & 0o777
    if drift == "digest":
        target.write_bytes(b"drifted")
    elif drift == "mode":
        target.chmod(mode | 0o020)
    else:
        os.link(target, paths.product_root / "extra-link")
    before, previous = _file_versions(untouched), target.read_bytes()
    result = coordinator.execute(request)
    assert reported in result["control_plane"]["changed_files"]
    assert (Path(result["control_plane"]["snapshot"]) / stored).read_bytes() == previous
    assert target.read_bytes() == good
    assert target.stat().st_mode & 0o777 == mode
    assert target.stat().st_nlink == 1
    assert _file_versions(untouched) == before


@pytest.mark.parametrize("fail", ["rollback", "interrupt", "retained-drift", "evidence-corrupt"])
def test_reuse_restoration_preserves_code_and_fails_closed_on_drift(repeat_deployment, monkeypatch, fail):
    paths, request, coordinator = repeat_deployment
    installer = coordinator.installer
    identity = paths.bootstrap_install_root / deployment.CONTROL_PLANE_IDENTITY
    old_identity = identity.read_bytes()
    before = (_file_versions(paths.bootstrap_install_root), _file_versions(paths.root_code_root))
    snapshot = paths.control_plane_snapshots / "tx-second"
    failure = fail in {"retained-drift", "evidence-corrupt"}

    def interrupted(verified, **kwargs):
        assert identity.read_bytes() != old_identity
        if fail == "retained-drift":
            (paths.root_code_root / deployment.ROOT_CODE_MANIFEST).chmod(0o644)
        elif fail == "evidence-corrupt":
            (snapshot / "files" / identity.name).write_bytes(b"corrupt snapshot")
        raise _P2PowerLoss()

    if fail == "rollback":
        installer.fail_install = True
        with pytest.raises(deployment.DeploymentError, match="restored"):
            coordinator.execute(request)
    else:
        monkeypatch.setattr(installer, "install_release", interrupted)
        with pytest.raises(_P2PowerLoss):
            coordinator.execute(request)
        fresh = deployment.DeploymentCoordinator(paths=paths, installer=installer,
            runtime_restart_quiesce=lambda: None)
        if failure:
            with pytest.raises(deployment.DeploymentError, match="ACTIVATION_RECOVERY_FAILED"):
                with fresh._deployment_lock():
                    pytest.fail("interrupted deployment was admitted")
        else:
            with fresh._deployment_lock():
                pass
    assert coordinator.journal.read().state == ("recovery_required" if failure else "rolled_back")
    if fail != "evidence-corrupt":
        assert identity.read_bytes() == old_identity
    assert (_file_versions(paths.bootstrap_install_root), _file_versions(paths.root_code_root)) == before


# ---------------------------------------------------------- coordinator: rollback


def test_runtime_activation_failure_restores_previous_control_plane_and_worker(tmp_path: Path):
    state = _seed_device(tmp_path)
    paths = _paths(tmp_path)
    old_tree = _tree(paths.bootstrap_install_root)
    installer = FullCopyInstaller(fail_install=True)
    with pytest.raises(deployment.DeploymentError, match="deployment failed"):
        _coordinator(tmp_path, installer).execute(_request(tmp_path))
    assert _tree(paths.bootstrap_install_root) == old_tree  # byte-exact, new files removed
    assert not (paths.bootstrap_install_root / "control-plane.json").exists()
    assert installer.calls[-2:] == [("systemctl", "restart", "plasma-package-control.service"),
                                    ("systemctl", "restart", "plasma-site-worker.service")]
    journal = json.loads(paths.journal.read_text())
    assert journal["state"] == "rolled_back"
    assert journal["error_code"] == "activation_failed_rolled_back"
    assert json.loads(state["seal"].read_text())["state"] == "seal"


def test_control_plane_rollback_failure_is_recovery_required_and_never_retried(tmp_path: Path):
    _seed_device(tmp_path)
    paths = _paths(tmp_path)
    installer = FullCopyInstaller(fail_install=True, tamper_snapshot=True)
    with pytest.raises(deployment.DeploymentError):
        _coordinator(tmp_path, installer).execute(_request(tmp_path))
    journal = json.loads(paths.journal.read_text())
    assert journal["state"] == "recovery_required"
    assert journal["error_code"] == "rollback_failed"
    snapshot = paths.control_plane_snapshots / "tx-full-copy"
    assert (snapshot / "index.json").is_file()  # preserved for guided recovery
    retry = FullCopyInstaller()
    with pytest.raises(deployment.DeploymentError, match="requires recovery"):
        _coordinator(tmp_path, retry).execute(_request(tmp_path))
    assert retry.calls == []  # fenced: nothing verified, staged or resent
    assert (snapshot / "index.json").is_file()


def test_control_plane_install_failure_restores_files_without_activation(tmp_path: Path, monkeypatch):
    _seed_device(tmp_path)
    paths = _paths(tmp_path)
    old_tree = _tree(paths.bootstrap_install_root)
    installer = FullCopyInstaller()
    coordinator = _coordinator(tmp_path, installer)

    def half_install(plane, verified, transaction_id, **changes):
        (paths.bootstrap_install_root / "ppu_site_worker.py").write_text("# half written\n")
        (paths.bootstrap_install_root / "ppu-bootstrap-installer.py").write_text("# new\n")
        raise OSError("disk full")
    monkeypatch.setattr(coordinator, "_install_control_plane", half_install)
    with pytest.raises(deployment.DeploymentError, match="previous restored"):
        coordinator.execute(_request(tmp_path))
    assert _tree(paths.bootstrap_install_root) == old_tree
    assert "activate" not in installer.calls
    assert "stop-python-consumers" in installer.calls
    assert ("systemctl", "daemon-reload") in installer.calls
    assert ("systemctl", "restart", "plasma-site-worker.service") in installer.calls
    journal = json.loads(paths.journal.read_text())
    assert (journal["state"], journal["error_code"]) == (
        "rolled_back", "control_plane_install_failed_rolled_back")


def test_post_copy_digest_mismatch_is_detected_and_rolled_back(tmp_path: Path, monkeypatch):
    _seed_device(tmp_path)
    paths = _paths(tmp_path)
    old_tree = _tree(paths.bootstrap_install_root)
    installer = FullCopyInstaller()
    coordinator = _coordinator(tmp_path, installer)
    real_plane = verify_real_control_plane()
    lying = SimpleNamespace(root=real_plane.root, manifest=real_plane.manifest,
                            manifest_sha256=real_plane.manifest_sha256,
                            site_worker_protocol=real_plane.site_worker_protocol,
                            files={**real_plane.files, "ppu_site_worker.py": "0" * 64})
    monkeypatch.setattr(installer, "verify_control_plane", lambda verified: lying)
    with pytest.raises(deployment.DeploymentError, match="CONTROL_PLANE_INSTALL_UNVERIFIED") as caught:
        coordinator.execute(_request(tmp_path))
    assert _tree(paths.bootstrap_install_root) == old_tree
    message = str(caught.value)
    assert "CONTROL_PLANE_INSTALL_UNVERIFIED:ppu_site_worker.py " in message
    assert f"install_root={paths.bootstrap_install_root}" in message
    assert f"mismatched=1/{len(lying.files)}" in message
    assert "reason=digest expected=" + "0" * 64 in message
    assert f"actual={real_plane.files['ppu_site_worker.py']}" in message
    assert f"size={(real_plane.root / 'ppu_site_worker.py').stat().st_size}" in message


@pytest.mark.parametrize("state, reason", [
    ("missing", "reason=missing"),
    ("symlink", "reason=symlink"),
    ("directory", "reason=not_file"),
    ("match", None),
])
def test_installed_file_mismatch_reports_observed_state(tmp_path: Path, state, reason):
    payload = b"control plane\n"
    digest = hashlib.sha256(payload).hexdigest()
    target = tmp_path / "ppu_site_worker.py"
    if state == "symlink":
        (tmp_path / "real.py").write_bytes(payload)
        target.symlink_to(tmp_path / "real.py")
    elif state == "directory":
        target.mkdir()
    elif state == "match":
        target.write_bytes(payload)
    observed = deployment._installed_file_mismatch(tmp_path, "ppu_site_worker.py", digest)
    if reason is None:
        assert observed is None
    else:
        assert observed == f"ppu_site_worker.py {reason} expected={digest}"


def test_snapshot_failure_is_terminal_before_any_mutation(tmp_path: Path):
    _seed_device(tmp_path)
    paths = _paths(tmp_path)
    paths.control_plane_snapshots.parent.mkdir(parents=True, exist_ok=True)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    paths.control_plane_snapshots.symlink_to(elsewhere)
    old_tree = _tree(paths.bootstrap_install_root)
    installer = FullCopyInstaller()
    with pytest.raises(deployment.DeploymentError, match="snapshot failed"):
        _coordinator(tmp_path, installer).execute(_request(tmp_path))
    assert _tree(paths.bootstrap_install_root) == old_tree
    assert "activate" not in installer.calls
    journal = json.loads(paths.journal.read_text())
    assert (journal["state"], journal["error_code"]) == ("verify_failed", "control_plane_snapshot_failed")


# --------------------------------------------------------- coordinator: pre-flight


@pytest.mark.parametrize("selection,ok", [
    ({"adapter_driver": "plasma_swd", "driver_abi": 5}, True),
    ({"adapter_driver": "plasma_swd", "driver_abi": 4}, False),
    ({"adapter_driver": "other_swd", "driver_abi": 5}, False),
    ("not json", False),
    (None, True),  # no engine selected: the Worker already refuses Sessions
])
def test_adapter_abi_is_checked_against_the_selected_engine_before_mutation(tmp_path, selection, ok):
    _seed_device(tmp_path)
    paths = _paths(tmp_path)
    engine = paths.config_root / "site-worker-engine.json"
    if selection is None:
        engine.unlink()
    else:
        engine.write_text(selection if isinstance(selection, str) else json.dumps(selection))
    old_tree = _tree(paths.bootstrap_install_root)
    installer = FullCopyInstaller()
    if ok:
        assert _coordinator(tmp_path, installer).execute(_request(tmp_path))["result"] == "PASS"
        return
    with pytest.raises(deployment.DeploymentError, match="verification failed"):
        _coordinator(tmp_path, installer).execute(_request(tmp_path))
    assert installer.calls == ["verify", "python"]
    assert _tree(paths.bootstrap_install_root) == old_tree
    assert not paths.control_plane_snapshots.exists()
    assert json.loads(paths.journal.read_text())["state"] == "verify_failed"


class PreFullCopyInstaller(FullCopyInstaller):
    verify_control_plane = None


def test_installer_without_control_plane_support_is_refused(tmp_path: Path):
    _seed_device(tmp_path)
    paths = _paths(tmp_path)
    old_tree = _tree(paths.bootstrap_install_root)
    with pytest.raises(deployment.DeploymentError, match="RELEASE_CONTROL_PLANE_UNSUPPORTED_INSTALLER"):
        _coordinator(tmp_path, PreFullCopyInstaller()).execute(_request(tmp_path))
    assert _tree(paths.bootstrap_install_root) == old_tree


def test_interrupted_control_plane_install_is_fenced_not_resumed(tmp_path: Path):
    _seed_device(tmp_path)
    paths = _paths(tmp_path)
    paths.journal.parent.mkdir(parents=True, exist_ok=True)
    paths.journal.write_text(json.dumps({
        "schema_version": 1, "transaction_id": "tx-crashed", "state": "control_plane_installing",
        "sequence": 5, "started_at_epoch_s": 1.0, "updated_at_epoch_s": 2.0,
        "release_artifact": "/x.tar.gz"}))
    paths.journal.chmod(0o600)
    installer = FullCopyInstaller()
    with pytest.raises(deployment.DeploymentError, match="interrupted in state control_plane_installing"):
        _coordinator(tmp_path, installer).execute(_request(tmp_path))
    assert installer.calls == []
    assert json.loads(paths.journal.read_text())["state"] == "recovery_required"


# -------------------------------------------- real installer core: rollback ordering


def _core_install(tmp_path: Path, monkeypatch, *, on_rollback):
    artifact = _fake_release(tmp_path / "rel")
    verified = z2_installer.verify_release(artifact, extract_to=tmp_path / "verified")
    paths = z2_installer.InstallPaths(
        product_root=tmp_path / "opt" / "plasma", config_root=tmp_path / "etc" / "plasma",
        state_root=tmp_path / "var" / "lib" / "plasma", log_root=tmp_path / "var" / "log" / "plasma",
        systemd_root=tmp_path / "etc" / "systemd" / "system")
    previous = paths.releases_root / "0.0.9-previous"
    previous.mkdir(parents=True)
    paths.current.symlink_to(previous)
    monkeypatch.setattr(z2_installer, "_chown_tree", lambda *args: None)
    monkeypatch.setattr(z2_installer.os, "chown", lambda *args: None)
    monkeypatch.setattr(z2_installer.pwd, "getpwnam", lambda n: types.SimpleNamespace(pw_uid=1, pw_gid=1))
    monkeypatch.setattr(z2_installer.grp, "getgrnam", lambda n: types.SimpleNamespace(gr_gid=1))
    calls: list = []

    def failed_health(host):
        raise z2_installer.Z2InstallerError("synthetic readiness failure")
    with pytest.raises(z2_installer.Z2InstallerError) as raised:
        z2_installer.install_release(
            verified, python_runtime=z2_installer.PythonRuntime(
                paths.product_root / "python" / "3.12.13" / "bin" / "python3", "3.12.13", "armv7l"),
            gateway_host="192.168.2.99", paths=paths, ppu_id="z2", facility_id="lab",
            display_name="Z2", systemctl=lambda *a: calls.append(a), health_check=failed_health,
            ensure_service_account=lambda: None,
            on_rollback=lambda: on_rollback(calls))
    return str(raised.value), calls, paths, previous


def test_real_core_restores_control_plane_before_restarting_previous_runtime(tmp_path, monkeypatch):
    message, calls, paths, previous = _core_install(
        tmp_path, monkeypatch, on_rollback=lambda calls: calls.append(("control-plane-restored",)))
    assert "previous configuration/release was restored" in message
    marker = calls.index(("control-plane-restored",))
    assert calls.index(("restart", "plasma-server.service"), marker) > marker
    assert paths.current.resolve() == previous.resolve()


def test_real_core_reports_control_plane_restore_failure_as_rollback_failure(tmp_path, monkeypatch):
    def broken(calls):
        raise RuntimeError("CONTROL_PLANE_RESTORE_FAILED: snapshot copy digest mismatch")
    message, calls, paths, previous = _core_install(tmp_path, monkeypatch, on_rollback=broken)
    assert "rollback also failed" in message and "CONTROL_PLANE_RESTORE_FAILED" in message
    # The Runtime rollback still ran (previous release restored and restarted).
    assert paths.current.resolve() == previous.resolve()
    assert ("restart", "plasma-server.service") in calls


# ------------------------------------------------ Runtime binding (new Runtime x old Worker)


def test_runtime_accepts_only_its_own_release_control_plane(tmp_path: Path):
    from plasma_server.package_actions import require_control_plane_release
    plane, product = installed_control_plane(tmp_path / "ok")
    assert require_control_plane_release(plane, product)["release_git_sha"] == "a" * 40
    plane, product = installed_control_plane(tmp_path / "old", identity_sha="b" * 40)
    with pytest.raises(RuntimeError, match="CONTROL_PLANE_RELEASE_MISMATCH"):
        require_control_plane_release(plane, product)
    plane, product = installed_control_plane(tmp_path / "proto", protocol="plasma.ppu.site-worker.v2")
    with pytest.raises(RuntimeError, match="SITE_WORKER_PROTOCOL_MISMATCH"):
        require_control_plane_release(plane, product)
    plane, product = installed_control_plane(tmp_path / "unbound")
    (plane / "control-plane.json").unlink()  # separately refreshed / pre-Full-Copy tree
    with pytest.raises(RuntimeError, match="CONTROL_PLANE_RELEASE_UNBOUND"):
        require_control_plane_release(plane, product)


def _package_actions_config(tmp_path: Path, plane: Path, product: Path) -> Path:
    import os
    import pwd
    cfg = {"schema": "plasma.ppu.package-actions-config.v1", "control_plane": str(plane),
           "product_root": str(product), "state_root": str(tmp_path / "state"),
           "python": "/usr/bin/python3", "package_user": pwd.getpwuid(os.getuid()).pw_name,
           "helper_socket": str(tmp_path / "helper.sock"),
           "site_worker_control_socket": str(tmp_path / "w.sock")}
    path = tmp_path / "pa.json"
    path.write_text(json.dumps(cfg))
    return path


def test_runtime_refuses_to_start_with_an_old_worker_module(tmp_path: Path):
    from plasma_server.package_actions import from_config
    plane, product = installed_control_plane(tmp_path)
    worker = plane / "ppu_site_worker.py"
    worker.write_text(worker.read_text().replace(
        'PROTOCOL = "plasma.ppu.site-worker.v3"', 'PROTOCOL = "plasma.ppu.site-worker.v2"'))
    with pytest.raises(RuntimeError, match="SITE_WORKER_PROTOCOL_MISMATCH"):
        from_config(object(), _package_actions_config(tmp_path, plane, product))


def test_runtime_refuses_to_start_on_another_releases_control_plane(tmp_path: Path):
    """New Runtime x Bootstrap tree of another commit: refused before any
    control-plane module is loaded, so a deployment health check rolls back."""
    from plasma_server.package_actions import from_config
    plane, product = installed_control_plane(tmp_path, identity_sha="b" * 40)
    with pytest.raises(RuntimeError, match="CONTROL_PLANE_RELEASE_MISMATCH"):
        from_config(object(), _package_actions_config(tmp_path, plane, product))


# --------------------------------------- no second installer / separate Bootstrap refresh


@pytest.mark.parametrize("refresh_only", [True, False])
def test_bootstrap_installer_refuses_to_split_a_full_copy_tree(tmp_path: Path, refresh_only: bool):
    module = _bootstrap_installer()
    install_root = tmp_path / "opt" / "plasma" / "bootstrap"
    install_root.mkdir(parents=True)
    (install_root / "control-plane.json").write_text("{}")
    paths = module.InstallPaths(install_root, tmp_path / "state", tmp_path / "unit.service")
    with pytest.raises(module.BootstrapInstallError, match="BOOTSTRAP_MANAGED_BY_FULL_COPY_DEPLOYMENT"):
        module.install_bootstrap(source_root=_RUNTIME / "control-plane", host="192.168.2.99",
                                 port=18081, python_executable="/usr/bin/python3", paths=paths,
                                 refresh_only=refresh_only)
    assert sorted(p.name for p in install_root.iterdir()) == ["control-plane.json"]


def test_coordinator_reuses_the_bootstrap_installer_copy_routine():
    source = (ROOT / "ps/bootstrap/ppu-bootstrap-deployment.py").read_text()
    assert "bootstrap_installer._copy_scripts(plane.root, install_root)" in source
    assert "shutil.copytree" not in source


# ------------------------------------------------- DEP-B Platform Inventory (B02/B04-02)


def _record_install(paths, verified, release, action="installed"):
    """The evidence the installer writes after its full release-tree proof."""
    install = paths.product_root / "install"
    install.mkdir(parents=True, exist_ok=True)
    (install / "last-install.json").write_text(json.dumps({
        "result": "PASS", "release_id": verified.release_id, "release_root": str(release),
        "release_tree": {"action": action}}))


def _no_tree_walk(monkeypatch):
    """Status must never walk or re-hash a Runtime or CPython tree."""
    walks = []

    def refuse(*args, **_kwargs):
        walks.append(args[0] if args else None)
        raise AssertionError("status walked or re-hashed a tree")
    monkeypatch.setattr(deployment, "_verified_tree", refuse)
    monkeypatch.setattr(deployment, "_tree_fingerprint", refuse)
    monkeypatch.setattr(z2_installer, "_verify_internal_hashes", refuse)
    return walks


def _inventory_device(tmp_path: Path):
    """A real verified release made current, with its installed control plane."""
    paths = _paths(tmp_path)
    verified = z2_installer.verify_release(_fake_release(tmp_path / "rel"), extract_to=tmp_path / "rel-x")
    release = paths.product_root / "releases" / verified.release_id
    release.parent.mkdir(parents=True)
    z2_installer._copy_release(verified, release)
    (paths.product_root / "current").symlink_to(release)
    _record_install(paths, verified, release)
    plane = release / "runtime" / "control-plane"
    shutil.copytree(plane, paths.bootstrap_install_root,
                    ignore=shutil.ignore_patterns("control-plane-manifest.json"))
    manifest = json.loads((plane / "control-plane-manifest.json").read_text())
    (paths.bootstrap_install_root / "control-plane.json").write_text(json.dumps({
        "schema": "plasma.ppu.control-plane-identity.v1", "release_id": verified.release_id,
        "site_worker_protocol": manifest["site_worker_protocol"], "site_adapter": manifest["site_adapter"],
    }))
    paths.systemd_root.mkdir(parents=True)
    (paths.systemd_root / "plasma-server.service").write_text("[Service]\n")
    coordinator = deployment.DeploymentCoordinator(paths=paths, installer=z2_installer)
    return paths, verified, release, coordinator


TARGET = {"platform": "linux-armv7", "board": "pynq-z2", "fpga_part": "xc7z020clg400-1"}


def _inventory(coordinator, units=None):
    return coordinator.platform_inventory(
        target=TARGET, hardware_revision="rev-a",
        unit_states=lambda names: dict(units or {}))


def test_platform_inventory_reproves_installed_components_and_keeps_states_apart(tmp_path, monkeypatch):
    monkeypatch.setattr(deployment.platform, "machine", lambda: "armv7l")
    paths, verified, release, coordinator = _inventory_device(tmp_path)
    units = {"plasma-server.service": "active", "plasma-web.service": "inactive",
             "plasma-bootstrap.service": "active"}
    inventory = _inventory(coordinator, units)
    assert inventory["schema"] == "plasma.ppu.platform-inventory.v1"
    by_id = {item["id"]: item for item in inventory["components"]}
    runtime = by_id["runtime-release"]
    assert (runtime["version"], runtime["installed"], runtime["integrity"], runtime["active"]) == (
        verified.release_id, True, "VERIFIED", True)
    # Installed and verified is not Running (Gateway inactive) and never Qualified.
    assert runtime["running"] is False
    assert by_id["bootstrap-control-plane"]["integrity"] == "VERIFIED"
    assert by_id["bootstrap-control-plane"]["running"] is True
    assert by_id["plasma-python"]["installed"] is False
    assert by_id["openocd-engine"]["installed"] is False  # no selection: never guessed
    # Both Programmers are always named, so a Controller can tell "missing" from "old PPU".
    for name in ("openocd-engine", "native-programmer"):
        assert by_id[name]["installed"] is False and by_id[name]["programmer"] is None
        assert by_id[name]["detail"]
    assert by_id["active-asset-set"]["installed"] is False
    assert by_id["fpga-image"]["installed"] is False and by_id["fpga-image"]["loaded"] == "UNKNOWN"
    assert by_id["plasma-server.service"]["installed"] is True
    assert by_id["plasma-web.service"]["installed"] is False
    assert all(item["qualification"] == "NOT_VERIFIED" for item in inventory["components"])
    checks = {item["check"]: item["result"] for item in inventory["compatibility"]}
    assert checks == {"site_worker_protocol": "PASS", "runtime_release_target": "PASS"}
    hardware = inventory["hardware"]
    assert hardware["declared"]["target"] == TARGET and hardware["declared"]["hardware_revision"] == "rev-a"
    assert hardware["observed"]["cpu_architecture"] == "armv7l"
    # Design capacity is never reported as installed Sites.
    assert hardware["sites"] == {"design_capacity": 8, "physically_installed": "UNKNOWN",
                                 "interface_capability": "UNKNOWN"}


def test_platform_inventory_never_equates_runtime_and_admission_architecture(tmp_path, monkeypatch):
    monkeypatch.setattr(deployment.platform, "machine", lambda: "x86_64")
    *_ignored, coordinator = _inventory_device(tmp_path)
    checks = {item["check"]: item for item in _inventory(coordinator)["compatibility"]}
    assert checks["runtime_release_target"]["result"] == "FAIL"
    assert checks["runtime_release_target"]["detail"] == {"release": "linux-armv7l",
                                                          "observed_machine": "x86_64"}


def test_platform_inventory_reports_the_recorded_release_proof_without_rehashing(tmp_path, monkeypatch):
    """Status reports the last full proof a transaction recorded, labelled as
    such; it never re-hashes the tree, so a damaged byte is not claimed seen."""
    paths, verified, release, coordinator = _inventory_device(tmp_path)
    walks = _no_tree_walk(monkeypatch)
    app = release / "runtime" / "ppu" / "ppu.pyz"
    app.chmod(0o644)
    app.write_bytes(b"damaged")
    runtime = {i["id"]: i for i in _inventory(coordinator)["components"]}["runtime-release"]
    assert walks == []
    assert runtime["integrity"] == "VERIFIED"
    assert runtime["verification"]["basis"] == deployment.LAST_FULL_VERIFICATION
    assert runtime["verification"]["live_rehash"] == "NOT_RUN"
    assert runtime["verification"]["tree_action"] == "installed"
    assert isinstance(runtime["verification"]["recorded_at_epoch_s"], float)


def test_platform_inventory_never_claims_an_unrecorded_release_proof(tmp_path, monkeypatch):
    paths, verified, release, coordinator = _inventory_device(tmp_path)
    _no_tree_walk(monkeypatch)
    (paths.product_root / "install" / "last-install.json").unlink()
    by_id = {i["id"]: i for i in _inventory(coordinator)["components"]}
    assert by_id["runtime-release"]["integrity"] == "NOT_VERIFIED"
    # The control plane is judged only against a verified release.
    assert by_id["bootstrap-control-plane"]["integrity"] == "NOT_VERIFIED"
    # Evidence of another release is never borrowed.
    _record_install(paths, verified, release.with_name("other"))
    runtime = {i["id"]: i for i in _inventory(coordinator)["components"]}["runtime-release"]
    assert runtime["integrity"] == "NOT_VERIFIED"


def test_platform_inventory_reports_control_plane_drift(tmp_path):
    paths, *_ignored, coordinator = _inventory_device(tmp_path)
    worker = paths.bootstrap_install_root / "ppu_site_worker.py"
    worker.chmod(0o644)
    worker.write_text("tampered\n")
    plane = {i["id"]: i for i in _inventory(coordinator)["components"]}["bootstrap-control-plane"]
    assert plane["integrity"] == "FAILED"
    assert plane["detail"][0].startswith("ppu_site_worker.py reason=digest")


@pytest.mark.parametrize("journal,image_target,loaded,target_check", [
    ({"status": "IMAGE", "image_id": "img-a", "firmware_sha256": "b" * 64}, ("pynq-z2", "xc7z020clg400-1"), True, "PASS"),
    ({"status": "IMAGE", "image_id": "img-b", "firmware_sha256": "b" * 64}, ("pynq-z2", "xc7z020clg400-1"), False, "PASS"),
    ({"status": "RECOVERY", "image_id": None, "firmware_sha256": None}, ("other", "xc7z010"), False, "FAIL"),
    (None, ("pynq-z2", "xc7z020clg400-1"), "UNKNOWN", "PASS"),
])
def test_fpga_image_inventory_separates_installed_loaded_and_qualified(tmp_path, journal, image_target,
                                                                      loaded, target_check):
    image = {"package_id": "fpga", "package_version": "1", "image_id": "img-a", "bin_sha256": "b" * 64,
             "hwh_sha256": "c" * 64, "manifest_sha256": "d" * 64, "board_id": image_target[0],
             "fpga_part": image_target[1], "abi_version_claim": 5}
    helper = SimpleNamespace(bundle_has_fpga_image=lambda product, sha, **kwargs: True,
                             resolve_staged_fpga_handoff=lambda product, sha, **kwargs: {"fpga_image": image})
    state = tmp_path / "fpga-deployment-state.json"
    if journal is not None:
        state.write_text(json.dumps({**journal, "boot_id": "boot"}))
    result = deployment._fpga_inventory(helper, tmp_path, {"state": "ACTIVE", "asset_set_sha256": "a" * 64},
                                        TARGET, root_state=state)
    item = result["component"]
    assert (item["installed"], item["active"], item["integrity"]) == (True, True, "VERIFIED")
    assert item["loaded"] == loaded
    assert item["qualification"] == "NOT_VERIFIED"
    assert item["image"]["abi_version_claim"] == 5
    assert result["checks"] == [{"check": "fpga_image_target", "result": target_check,
                                 "detail": {"image": list(image_target)}}]


# --------------------------------------------- DEP-B B06-04: Plasma Python tree integrity


def _python_device(tmp_path: Path, monkeypatch, *, in_use: bool = False):
    """Request, then a real Plasma Python artifact installed by the real tool."""
    from .test_z2_python_runtime_artifact import MODULE as python_tool, _arm_probe, _fake_prefix
    request = _request(tmp_path)
    paths = _paths(tmp_path)
    shutil.rmtree(paths.product_root / "python")
    monkeypatch.setattr(python_tool, "_probe_python", lambda _path: _arm_probe())
    monkeypatch.setattr(python_tool, "_require_target", lambda: None)
    built = python_tool.build_artifact(python_root=_fake_prefix(tmp_path / "py"),
                                       output_dir=tmp_path / "py" / "dist", source_ref="cpython-v3.12.13")
    artifact, sidecar = Path(built["artifact"]), Path(built["sidecar"])

    initial = python_tool.install_artifact(artifact, sidecar=sidecar, product_root=paths.product_root)
    target = paths.product_root / "python" / "3.12.13"
    Path(initial["tree"]["staged"]).replace(target)  # seed a prior Coordinator commit
    initial["tree"] = {"action": "installed"}
    initial["integrity"] = "VERIFIED"
    initial["tree_proof"] = None
    evidence_path = paths.product_root / deployment.PYTHON_EVIDENCE
    evidence_path.parent.mkdir(parents=True, exist_ok=True)
    evidence_path.write_text(json.dumps(initial, indent=2, sort_keys=True) + "\n")

    def install():
        candidate = python_tool.install_artifact(artifact, sidecar=sidecar, product_root=paths.product_root)
        if not str(candidate["tree"]["action"]).endswith("_deferred"):
            evidence_path.write_text(json.dumps(candidate, indent=2, sort_keys=True) + "\n")
        return candidate
    from dataclasses import replace
    original_load = deployment._load_installer
    monkeypatch.setattr(deployment, "_load_installer", lambda path:
        python_tool if Path(path).name == "z2-python-runtime.py" else original_load(path))
    request = replace(request, python_artifact=artifact, python_sidecar=sidecar)
    return request, paths, target, install


def _python_coordinator(tmp_path, quiesce=None):
    installer = FullCopyInstaller()
    installer._verify_internal_hashes = z2_installer._verify_internal_hashes
    _seed_device(tmp_path)
    return installer, _coordinator(tmp_path, installer, quiesce)


def test_update_reports_and_reuses_a_python_tree_bound_to_its_verified_input(tmp_path, monkeypatch):
    request, paths, target, install = _python_device(tmp_path, monkeypatch)
    installer, coordinator = _python_coordinator(tmp_path)
    plan = {item["component"]: item for item in coordinator.execute(request)["component_plan"]}
    assert plan["plasma-python"] == {"component": "plasma-python", "action": "reuse", "integrity": "VERIFIED"}
    inode = (target / "lib/python3.12/os.py").stat().st_ino
    assert install()["tree"] == {"action": "reused"}
    again = deployment.DeploymentCoordinator(
        paths=paths, installer=installer, clock=lambda: 900.0, transaction_id_factory=lambda: "tx-py-2",
        runtime_restart_quiesce=lambda: None).execute(request)
    plan = {item["component"]: item for item in again["component_plan"]}
    assert plan["plasma-python"]["action"] == "reuse"
    assert (target / "lib/python3.12/os.py").stat().st_ino == inode


def test_in_use_python_repair_is_swapped_only_after_the_runtime_quiesce(tmp_path, monkeypatch):
    request, paths, target, install = _python_device(tmp_path, monkeypatch)
    (target / "lib/python3.12/os.py").write_text("# tampered\n")
    assert install()["tree"]["action"] == "repair_deferred"
    seen = {}

    def quiesce():
        installer.calls.append("quiesce")
        seen["at_quiesce"] = (target / "lib/python3.12/os.py").read_text()

    installer, coordinator = _python_coordinator(tmp_path, quiesce)
    result = coordinator.execute(request)
    # Damaged bytes stay in place until the Runtime is quiesced; the restart
    # that install_release performs is the first use of the repaired tree.
    assert seen["at_quiesce"] == "# tampered\n"
    assert installer.calls.index("quiesce") < installer.calls.index("activate")
    z2_installer._verify_internal_hashes(target)
    plan = {item["component"]: item for item in result["component_plan"]}
    assert plan["plasma-python"] == {"component": "plasma-python", "action": "repair", "integrity": "VERIFIED"}
    evidence = json.loads((paths.product_root / "install" / "python-runtime.json").read_text())
    assert evidence["integrity"] == "VERIFIED" and evidence["tree"]["action"] == "repaired"
    preserved = Path(evidence["tree"]["preserved_damaged_tree"])
    assert (preserved / "lib/python3.12/os.py").read_text() == "# tampered\n"
    assert not (paths.product_root / "python" / ".3.12.13.staging").exists()


def test_a_damaged_in_use_interpreter_is_repaired_not_probed(tmp_path, monkeypatch):
    """Review P1: verification probes the proven staged interpreter, never the damaged one."""
    request, paths, target, install = _python_device(tmp_path, monkeypatch)
    (target / "bin/python3").unlink()
    assert install()["tree"]["action"] == "repair_deferred"
    installer, coordinator = _python_coordinator(tmp_path, lambda: None)
    probed = []

    def validate(path, *, product_root):
        assert path.is_file(), path  # the real validator refuses a missing interpreter
        probed.append(path)
        return SimpleNamespace(path=path, version="3.12.13", architecture="armv7l", releaselevel="final")
    installer.validate_plasma_python = validate
    result = coordinator.execute(request)
    assert probed == [paths.product_root / "python" / ".3.12.13.staging" / "bin/python3"]
    plan = {item["component"]: item for item in result["component_plan"]}
    assert plan["plasma-python"] == {"component": "plasma-python", "action": "repair", "integrity": "VERIFIED"}
    assert (target / "bin/python3").is_file()


@pytest.mark.parametrize("damage", ["tree", "staged"])
def test_unbound_python_tree_is_refused_before_quiesce_as_verify_failed(tmp_path, monkeypatch, damage):
    request, paths, target, install = _python_device(tmp_path, monkeypatch)
    if damage == "tree":  # damaged after the tool ran: no staged repair exists
        (target / "lib/python3.12/os.py").write_text("# tampered\n")
    else:  # the staged repair itself no longer matches the verified input
        (target / "lib/python3.12/os.py").write_text("# tampered\n")
        staged = Path(install()["tree"]["staged"])
        (staged / "lib/python3.12/extra.py").write_text("x\n")
    installer, coordinator = _python_coordinator(tmp_path)
    from dataclasses import replace
    request = replace(request, python_artifact=None, python_sidecar=None)
    with pytest.raises(deployment.DeploymentError, match="Plasma Python runtime refused"):
        coordinator.execute(request)
    journal = json.loads(paths.journal.read_text())
    assert (journal["state"], journal["error_code"]) == ("verify_failed", "python_runtime_integrity_refused")
    assert "quiesce" not in installer.calls and "activate" not in installer.calls
    assert (target / "lib/python3.12/os.py").read_text() == "# tampered\n"


def test_failed_python_swap_preserves_damage_and_requires_recovery(tmp_path, monkeypatch):
    request, paths, target, install = _python_device(tmp_path, monkeypatch)
    (target / "lib/python3.12/os.py").write_text("# tampered\n")
    staged = Path(install()["tree"]["staged"])
    real_replace = deployment.os.replace

    def flaky(src, dst):
        if Path(src) == staged:
            raise OSError("injected swap failure")
        return real_replace(src, dst)

    monkeypatch.setattr(deployment.os, "replace", flaky)
    installer, coordinator = _python_coordinator(tmp_path)
    with pytest.raises(deployment.DeploymentError, match="PREVIOUS_PYTHON_DAMAGED_RECOVERY_REQUIRED"):
        coordinator.execute(request)
    journal = json.loads(paths.journal.read_text())
    assert (journal["state"], journal["error_code"]) == ("recovery_required", "rollback_failed")
    assert "quiesce" in installer.calls and "activate" not in installer.calls
    assert (target / "lib/python3.12/os.py").read_text() == "# tampered\n" and staged.is_dir()
    evidence = json.loads((paths.product_root / "install" / "python-runtime.json").read_text())
    assert evidence["tree"]["action"] == "installed"  # prior proof, never candidate activation


def _inventory_python_device(tmp_path, monkeypatch):
    from .test_z2_python_runtime_artifact import MODULE as python_tool, _arm_probe, _fake_prefix
    monkeypatch.setattr(python_tool, "_probe_python", lambda _path: _arm_probe())
    monkeypatch.setattr(python_tool, "_require_target", lambda: None)
    paths, _verified, _release, coordinator = _inventory_device(tmp_path)
    built = python_tool.build_artifact(python_root=_fake_prefix(tmp_path / "py"),
                                       output_dir=tmp_path / "py" / "dist", source_ref="cpython-v3.12.13")
    artifact = (Path(built["artifact"]), Path(built["sidecar"]))
    # Model the durable state after a Coordinator activation without invoking
    # a second installer from this read-only inventory fixture.
    candidate = python_tool.install_artifact(artifact[0], sidecar=artifact[1],
        product_root=paths.product_root)
    evidence = dict(candidate)
    version = evidence["python_version"]
    target = paths.product_root / "python" / version
    Path(str(candidate["tree"]["staged"])).replace(target)
    evidence["tree"] = {"action": "installed"}
    evidence["integrity"] = "VERIFIED"
    evidence["python_path"] = str(target / "bin" / "python3")
    evidence["tree_proof"] = None
    (paths.product_root / deployment.PYTHON_EVIDENCE).write_text(json.dumps(evidence))
    return python_tool, artifact, paths, coordinator


def _python_item(coordinator):
    return {item["id"]: item for item in _inventory(coordinator)["components"]}["plasma-python"]


def test_platform_inventory_reports_the_recorded_python_proof_without_rehashing(tmp_path, monkeypatch):
    _tool, _artifact, paths, coordinator = _inventory_python_device(tmp_path, monkeypatch)
    walks = _no_tree_walk(monkeypatch)
    (paths.product_root / "python" / "3.12.13" / "lib/python3.12/os.py").write_text("# tampered\n")
    item = _python_item(coordinator)
    assert walks == []
    assert (item["installed"], item["integrity"], item["version"]) == (True, "VERIFIED", "3.12.13")
    # The binding digest is never presented as a live proof of the tree.
    assert item["verification"]["basis"] == deployment.LAST_FULL_VERIFICATION
    assert item["verification"]["live_rehash"] == "NOT_RUN"
    assert (item["verification"]["result"], item["verification"]["tree_action"]) == ("VERIFIED", "installed")
    assert item["trees"] == {"active": str(paths.product_root / "python" / "3.12.13"),
                             "staging": None, "repair": None}
    assert item["qualification"] == "NOT_VERIFIED"


def test_platform_inventory_does_not_publish_an_unactivated_python_candidate(tmp_path, monkeypatch):
    tool, (artifact, sidecar), paths, coordinator = _inventory_python_device(tmp_path, monkeypatch)
    active = paths.product_root / "python" / "3.12.13"
    record = (paths.product_root / deployment.PYTHON_EVIDENCE).read_bytes()
    (active / "lib/python3.12/os.py").write_text("# tampered\n")
    candidate = tool.install_artifact(artifact, sidecar=sidecar, product_root=paths.product_root)
    assert candidate["tree"]["action"] == "repair_deferred"
    assert (paths.product_root / deployment.PYTHON_EVIDENCE).read_bytes() == record
    walks = _no_tree_walk(monkeypatch)
    item = _python_item(coordinator)
    assert walks == []
    assert item["verification"]["tree_action"] == "installed"  # historical active proof
    assert item["trees"] == {"active": str(active), "staging": None, "repair": None}


def test_platform_inventory_reports_an_unbound_python_tree_as_not_verified(tmp_path, monkeypatch):
    _tool, _artifact, paths, coordinator = _inventory_python_device(tmp_path, monkeypatch)
    evidence_path = paths.product_root / "install" / "python-runtime.json"
    evidence = json.loads(evidence_path.read_text())
    del evidence["tree_sha256sums"]  # pre-B06-04 evidence
    evidence_path.write_text(json.dumps(evidence))
    _no_tree_walk(monkeypatch)
    item = _python_item(coordinator)
    assert item["integrity"] == "NOT_VERIFIED" and item["trees"] is None


def test_full_tree_verification_stays_in_the_deployment_transaction():
    """Status lost the per-file proofs; the transaction phases keep them."""
    source = (ROOT / "ps/bootstrap/ppu-bootstrap-deployment.py").read_text()
    inventory = source[source.index("    def platform_inventory("):source.index("    def _site_engine(")]
    assert "_verified_tree(" not in inventory and "_python_tree_state(" not in inventory
    assert "_verify_internal_hashes" not in inventory
    transaction = source[source.index("    def _complete_python_repair("):]
    assert "_verified_tree(staging, self.installer._verify_internal_hashes)" in transaction
    assert transaction.count("_python_tree_state(") >= 2


@pytest.mark.parametrize("action,expected", [("installed", "install"), ("reused", "reuse"),
                                             ("repaired", "repair")])
def test_component_plan_reports_the_release_tree_decision(action, expected):
    plan = deployment._component_plan({"release_tree": {"action": action}}, [], None)
    assert plan[0] == {"component": "runtime-release", "action": expected}
    assert plan[2] == {"component": "openocd-engine", "action": "not_managed"}


def test_platform_inventory_lists_the_fpga_library_with_its_own_qualification(tmp_path, monkeypatch):
    """B04-01: Library Images are installed; verified only if hashed in this read
    (#2050); Active only if loaded; Qualified only by grant."""
    monkeypatch.setattr(deployment.platform, "machine", lambda: "armv7l")
    *_ignored, coordinator = _inventory_device(tmp_path)
    helper = coordinator._asset_helper()
    swd, uni = (entry for entry in helper.FPGA_LIBRARY)

    def library(_product, **kwargs):
        return [{"asset_set_sha256": e["asset_set_sha256"], "image_id": e["image_id"],
                 "bin_sha256": e["bin_sha256"], "board_id": "pynq-z2", "fpga_part": "xc7z020clg400-1",
                 "mmio_resources": ["swd-v5-site1"], "catalog": e, "verified": e is swd}
                for e in (swd, uni)]
    monkeypatch.setattr(helper, "fpga_library", library)
    coordinator._asset_helper = lambda: helper
    state = tmp_path / "fpga-state.json"
    state.write_text(json.dumps({"status": "IMAGE", "image_id": uni["image_id"],
                                 "firmware_sha256": uni["bin_sha256"], "boot_id": "b"}))
    monkeypatch.setattr(deployment, "FPGA_ROOT_STATE", state)
    monkeypatch.setattr(deployment._fpga_inventory, "__kwdefaults__", {"root_state": state, "_proofs": None})
    inventory = _inventory(coordinator)
    by_id = {item["id"]: item for item in inventory["components"]}
    s, u = by_id["fpga-library:" + swd["image_id"]], by_id["fpga-library:" + uni["image_id"]]
    assert (s["installed"], s["integrity"], s["active"], s["qualification"]) == (True, "VERIFIED", False, "QUALIFIED")
    assert s["detail"]["programming"] == {"protocol": "swd", "sites": [1, 2],
                                          "operations": ["erase", "program", "verify"]}
    # Loaded and approved, but not qualified for programming.
    assert (u["active"], u["qualification"], u["detail"]["approved_default"]) == (True, "NOT_VERIFIED", True)
    assert u["integrity"] == "NOT_VERIFIED"
    checks = {item["check"]: item["result"] for item in inventory["compatibility"]}
    assert checks["fpga_library_target:" + swd["image_id"]] == "PASS"


@pytest.mark.parametrize("invalidate", [None, "nonce", "artifact", "tree", "root", "changed"])
def test_python_full_proof_is_scoped_to_one_transaction_and_unchanged_input(tmp_path, monkeypatch, invalidate):
    monkeypatch.setenv("PLASMA_DEPLOYMENT_PROOF_ID", "a" * 64)
    request, paths, target, install = _python_device(tmp_path, monkeypatch)
    install()  # a full reuse proof, as performed by the same backend invocation
    evidence = paths.product_root / "install/python-runtime.json"
    data = json.loads(evidence.read_text())
    if invalidate == "nonce":
        monkeypatch.setenv("PLASMA_DEPLOYMENT_PROOF_ID", "b" * 64)
    elif invalidate in {"artifact", "tree", "root"}:
        key = {"artifact": "artifact_sha256", "tree": "tree_sha256sums", "root": "product_root"}[invalidate]
        data["tree_proof"][key] = "c" * 64
        evidence.write_text(json.dumps(data))
    elif invalidate == "changed":
        (target / "lib/python3.12/os.py").write_text("# corrupt after proof\n")
    deployment._TREE_PROOFS.clear()
    calls = []
    def verify(path):
        calls.append(path)
        z2_installer._verify_internal_hashes(path)
    state = deployment._python_tree_state(paths.product_root, verify)
    assert len(calls) == (0 if invalidate is None else 1)
    assert state["integrity"] == ("FAILED" if invalidate == "changed" else "VERIFIED")


def test_python_tree_state_walks_the_tree_once_per_call_and_still_rechecks(tmp_path, monkeypatch):
    """DPS-03 R2: one stat walk per proof (≈4.5 s each on a Z2), nonce proof and TOCTOU recheck kept."""
    monkeypatch.setenv("PLASMA_DEPLOYMENT_PROOF_ID", "a" * 64)
    request, paths, target, install = _python_device(tmp_path, monkeypatch)
    install()
    deployment._TREE_PROOFS.clear()
    walks, verified = [], []
    real_walk = deployment._tree_walk
    monkeypatch.setattr(deployment, "_tree_walk", lambda root: walks.append(root) or real_walk(root))
    def verify(path):
        verified.append(path)
        z2_installer._verify_internal_hashes(path)
    # Verifying phase: the nonce-bound proof is reused with a single walk.
    assert deployment._python_tree_state(paths.product_root, verify)["integrity"] == "VERIFIED"
    assert (len(walks), verified) == (1, [])
    # Staging recheck of the unchanged tree: one more walk, no re-hash.
    assert deployment._python_tree_state(paths.product_root, verify)["integrity"] == "VERIFIED"
    assert (len(walks), verified) == (2, [])
    # Any change after the proof is still caught by the recheck and fully verified.
    (target / "lib/python3.12/os.py").write_text("# corrupt after proof\n")
    state = deployment._python_tree_state(paths.product_root, verify)
    assert state["integrity"] == "FAILED" and len(verified) == 1


# #1817 P2: real artifact preparation, snapshot and rename/recovery; fake services.
def _replacement_device(tmp_path, monkeypatch):
    from dataclasses import replace
    from .test_z2_python_runtime_artifact import MODULE as tool, _built
    request, paths, target, _install = _python_device(tmp_path, monkeypatch)
    artifact, sidecar = _built(tmp_path, monkeypatch, "replacement", marker="# valid replacement\n")
    original_load = deployment._load_installer
    monkeypatch.setattr(deployment, "_load_installer", lambda path:
        tool if Path(path).name == "z2-python-runtime.py" else original_load(path))
    installer, coordinator = _python_coordinator(tmp_path)
    request = replace(request, python_artifact=artifact, python_sidecar=sidecar)
    return request, paths, target, installer, coordinator


def test_p2_replaces_valid_python_after_stopping_consumers_and_preserves_previous(tmp_path, monkeypatch):
    request, paths, target, installer, coordinator = _replacement_device(tmp_path, monkeypatch)
    previous = _tree(target)
    old_evidence = (paths.product_root / deployment.PYTHON_EVIDENCE).read_bytes()
    def stop(_paths):
        assert _tree(target) == previous
        assert (paths.product_root / deployment.PYTHON_EVIDENCE).read_bytes() == old_evidence
        assert json.loads(paths.journal.read_text())["activation_snapshot"] is True
        installer.calls.append("stop-python-consumers")
    installer.stop_python_consumers = stop
    result = coordinator.execute(request)
    evidence = json.loads((paths.product_root / deployment.PYTHON_EVIDENCE).read_text())
    assert evidence["tree"]["action"] == "replaced"
    assert _tree(Path(evidence["tree"]["preserved_damaged_tree"])) == previous
    assert (target / "lib/python3.12/os.py").read_text() == "# valid replacement\n"
    assert installer.calls.index("quiesce") < installer.calls.index("stop-python-consumers") < installer.calls.index("activate")
    assert next(row for row in result["component_plan"] if row["component"] == "plasma-python")["action"] == "replace"
    # An unchanged artifact is proved/reused; no second stop or directory swap.
    installer.calls.clear()
    again = deployment.DeploymentCoordinator(paths=paths, installer=installer,
        transaction_id_factory=lambda: "tx-reuse", runtime_restart_quiesce=lambda: None)
    plan = again.execute(request)["component_plan"]
    assert next(row for row in plan if row["component"] == "plasma-python")["action"] == "reuse"
    assert "stop-python-consumers" not in installer.calls


class _P2PowerLoss(BaseException):
    """Bypasses ordinary exception compensation, as process loss would."""


@pytest.mark.parametrize("point", ["old_tree", "new_tree", "selection", "units", "activation"])
def test_p2_interrupted_activation_recovers_from_same_durable_snapshot(tmp_path, monkeypatch, point):
    request, paths, target, installer, coordinator = _replacement_device(tmp_path, monkeypatch)
    old_tree = _tree(target)
    old_control = _tree(paths.bootstrap_install_root)
    old_record = (paths.product_root / deployment.PYTHON_EVIDENCE).read_bytes()
    old_units = _tree(paths.systemd_root)
    real_replace = deployment._replace
    def crash(src, dst):
        real_replace(src, dst)
        dst = Path(dst)
        if ((point == "old_tree" and dst.name.endswith(".previous-tx-full-copy"))
                or (point == "new_tree" and dst == target)
                or (point == "selection" and dst == paths.product_root / deployment.PYTHON_EVIDENCE)):
            raise _P2PowerLoss(point)
    if point in {"old_tree", "new_tree", "selection"}:
        monkeypatch.setattr(deployment, "_replace", crash)
    elif point == "units":
        real_install = coordinator._install_bootstrap_units
        def unit_crash(units):
            real_install(units)
            raise _P2PowerLoss(point)
        monkeypatch.setattr(coordinator, "_install_bootstrap_units", unit_crash)
    else:
        def activation_crash(verified, **kwargs):
            (paths.product_root / "current").symlink_to(paths.product_root / "releases" / verified.release_id)
            raise _P2PowerLoss(point)
        monkeypatch.setattr(installer, "install_release", activation_crash)
    with pytest.raises(_P2PowerLoss):
        coordinator.execute(request)
    record = json.loads(paths.journal.read_text())
    assert record["activation_snapshot"] and record["state"] in {"control_plane_installing", "activating"}
    monkeypatch.setattr(deployment, "_replace", real_replace)
    fresh = deployment.DeploymentCoordinator(paths=paths, installer=installer,
        runtime_restart_quiesce=lambda: None)
    with fresh._deployment_lock():
        pass  # Recover, never re-submit or execute the interrupted candidate.
    assert fresh.journal.read().state == "rolled_back"
    assert _tree(target) == old_tree
    assert (paths.product_root / deployment.PYTHON_EVIDENCE).read_bytes() == old_record
    assert _tree(paths.bootstrap_install_root) == old_control
    assert _tree(paths.systemd_root) == old_units
    assert not (paths.product_root / "current").exists()
    with fresh._deployment_lock():
        pass  # Idempotent: a terminal recovery is not replayed.


def test_p2_replacement_activation_failure_restores_python_and_binding(tmp_path, monkeypatch):
    request, paths, target, installer, coordinator = _replacement_device(tmp_path, monkeypatch)
    old_tree = _tree(target)
    old_record = (paths.product_root / deployment.PYTHON_EVIDENCE).read_bytes()
    installer.fail_install = True
    with pytest.raises(deployment.DeploymentError, match="restored"):
        coordinator.execute(request)
    assert coordinator.journal.read().state == "rolled_back"
    assert _tree(target) == old_tree
    assert (paths.product_root / deployment.PYTHON_EVIDENCE).read_bytes() == old_record


@pytest.mark.parametrize("failure", ["consumer", "fence", "artifact", "space"])
def test_p2_replacement_refusals_never_overwrite_running_python(tmp_path, monkeypatch, failure):
    request, paths, target, installer, coordinator = _replacement_device(tmp_path, monkeypatch)
    before = _tree(target)
    old_record = (paths.product_root / deployment.PYTHON_EVIDENCE).read_bytes()
    fd = None
    if failure == "consumer":
        def busy(_paths):
            raise RuntimeError("PYTHON_TREE_IN_USE:123")
        installer.stop_python_consumers = busy
    elif failure == "fence":
        import fcntl
        paths.root_lock_dir.mkdir(parents=True, exist_ok=True)
        fd = (paths.root_lock_dir / "supervisor.lock").open("w")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    elif failure == "artifact":
        request.python_artifact.write_bytes(b"bad integrity")
    else:
        def full(*_args, **_kwargs):
            raise OSError(28, "No space left on device")
        monkeypatch.setattr(coordinator, "_snapshot_control_plane", full)
    try:
        with pytest.raises(deployment.DeploymentError):
            coordinator.execute(request)
        assert _tree(target) == before
        assert (paths.product_root / deployment.PYTHON_EVIDENCE).read_bytes() == old_record
        assert "activate" not in installer.calls
    finally:
        if fd:
            fd.close()


def test_p2_units_are_normal_update_targets_and_rollback_restores_absence_and_bytes(tmp_path, monkeypatch):
    request, paths, target, installer, coordinator = _replacement_device(tmp_path, monkeypatch)
    bootstrap = paths.systemd_root / "plasma-bootstrap.service"
    bootstrap.write_text("[Service]\nExecStart=/usr/bin/python3 /opt/plasma/bootstrap/ppu-bootstrap-service.py serve --host 192.0.2.7 --port 19081\nRestartSec=99\n")
    bootstrap.chmod(0o640)
    original = bootstrap.read_bytes()
    installer.fail_install = True
    with pytest.raises(deployment.DeploymentError):
        coordinator.execute(request)
    assert bootstrap.read_bytes() == original and bootstrap.stat().st_mode & 0o777 == 0o640
    assert not (paths.systemd_root / "plasma-enroll-boot.service").exists()
    assert not any("boot-consume" in str(call) for call in installer.calls)


def test_p2_interrupted_enablement_restores_original_links(tmp_path, monkeypatch):
    request, paths, _target, installer, coordinator = _replacement_device(tmp_path, monkeypatch)
    wants = paths.systemd_root / "multi-user.target.wants"
    wants.mkdir()
    prior = wants / "plasma-bootstrap.service"
    prior.symlink_to("../plasma-bootstrap.service")
    def units_and_crash(units):
        for name in units:
            path = wants / name
            path.unlink(missing_ok=True)
            path.symlink_to(paths.systemd_root / name)
        raise _P2PowerLoss("enablement")
    monkeypatch.setattr(coordinator, "_install_bootstrap_units", units_and_crash)
    with pytest.raises(_P2PowerLoss):
        coordinator.execute(request)
    fresh = deployment.DeploymentCoordinator(paths=paths, installer=installer,
        runtime_restart_quiesce=lambda: None)
    with fresh._deployment_lock():
        pass
    import os
    assert os.readlink(prior) == "../plasma-bootstrap.service"
    assert not (wants / "plasma-enroll-boot.service").is_symlink()


def test_p2_interruption_during_recovery_is_idempotent(tmp_path, monkeypatch):
    request, paths, target, installer, coordinator = _replacement_device(tmp_path, monkeypatch)
    old = _tree(target)
    def activation_crash(*_args, **_kwargs):
        raise _P2PowerLoss("activation")
    monkeypatch.setattr(installer, "install_release", activation_crash)
    with pytest.raises(_P2PowerLoss):
        coordinator.execute(request)
    real_replace = deployment._replace
    def restore_crash(src, dst):
        real_replace(src, dst)
        if Path(dst) == target:
            raise _P2PowerLoss("recovery")
    monkeypatch.setattr(deployment, "_replace", restore_crash)
    fresh = deployment.DeploymentCoordinator(paths=paths, installer=installer,
        runtime_restart_quiesce=lambda: None)
    with pytest.raises(_P2PowerLoss):
        with fresh._deployment_lock():
            pass
    monkeypatch.setattr(deployment, "_replace", real_replace)
    with fresh._deployment_lock():
        pass
    assert fresh.journal.read().state == "rolled_back"
    assert _tree(target) == old


def test_p2_real_installer_first_activation_failure_uses_coordinator_rollback(tmp_path, monkeypatch):
    """Real release verification, C snapshot and installer activation/rollback.

    Only platform/account/systemd/readiness/Python probes are simulated. Every
    release, interpreter, unit, link and recovery write is confined to tmp_path.
    """
    from dataclasses import replace
    from .test_z2_python_runtime_artifact import MODULE as tool, _arm_probe, _built
    request = _request(tmp_path)
    paths = _paths(tmp_path)
    shutil.rmtree(paths.product_root / "python")  # no pre-existing interpreter on first install
    artifact, sidecar = _built(tmp_path, monkeypatch, "runtime-python")
    request = replace(request, release_artifact=_fake_release(tmp_path / "release"),
                      sidecar=None, python_artifact=artifact, python_sidecar=sidecar)
    # Use the actual release's complete control plane, not the minimal verifier fixture.
    import tarfile
    bundle = tmp_path / "release/bundle/plasma-release"
    shutil.rmtree(bundle / "runtime/control-plane")
    _core, runtime, _manifest = real_control_plane()
    shutil.copytree(runtime / "control-plane", bundle / "runtime/control-plane")
    shutil.copytree(runtime / "root-code", bundle / "runtime/root-code")
    sums = "".join(f"{_sha(path)}  {path.relative_to(bundle).as_posix()}\n"
                   for path in sorted(bundle.rglob("*")) if path.is_file() and path.name != "SHA256SUMS")
    (bundle / "SHA256SUMS").write_text(sums)
    with tarfile.open(request.release_artifact, "w:gz") as archive:
        archive.add(bundle, arcname="plasma-release")
    Path(str(request.release_artifact) + ".sha256").write_text(
        f"{_sha(request.release_artifact)}  {request.release_artifact.name}\n")
    calls = []
    real_install = z2_installer.install_release
    monkeypatch.setattr(z2_installer, "_require_target_baseline", lambda: None)
    monkeypatch.setattr(z2_installer, "_systemctl", lambda *args: calls.append(args))
    monkeypatch.setattr(z2_installer, "stop_python_consumers", lambda _paths: calls.append(("stop-python",)))
    monkeypatch.setattr(z2_installer, "validate_plasma_python", lambda path, **kwargs:
        z2_installer.PythonRuntime(path, "3.12.13", "armv7l"))
    monkeypatch.setattr(z2_installer.os, "chown", lambda *args: None)
    monkeypatch.setattr(z2_installer.pwd, "getpwnam", lambda n: types.SimpleNamespace(pw_uid=1, pw_gid=1))
    monkeypatch.setattr(z2_installer.grp, "getgrnam", lambda n: types.SimpleNamespace(gr_gid=1))
    def activate(verified, **kwargs):
        return real_install(verified, **kwargs, systemctl=lambda *args: calls.append(args),
                            ensure_service_account=lambda: None)
    monkeypatch.setattr(z2_installer, "install_release", activate)
    original_load = deployment._load_installer
    monkeypatch.setattr(deployment, "_load_installer", lambda path:
        tool if Path(path).name == "z2-python-runtime.py" else original_load(path))
    def fail_ready(_host):
        raise RuntimeError("synthetic readiness failure")
    monkeypatch.setattr(z2_installer, "_health_ready", fail_ready)
    coordinator = deployment.DeploymentCoordinator(paths=paths, installer=z2_installer,
        transaction_id_factory=lambda: "tx-real-installer")
    with pytest.raises(deployment.DeploymentError, match="restored"):
        coordinator.execute(request)
    assert coordinator.journal.read().state == "rolled_back"
    assert not paths.product_root.joinpath("current").exists()
    assert not (paths.product_root / deployment.PYTHON_EVIDENCE).exists()
    assert not (paths.product_root / "install").exists()
    assert not (paths.config_root / "ppu.yaml").exists()
    assert not (paths.systemd_root / "plasma-server.service").exists()
    assert not (paths.systemd_root / "plasma-bootstrap.service").exists()
    assert calls.count(("stop-python",)) == 2  # activation then rollback
