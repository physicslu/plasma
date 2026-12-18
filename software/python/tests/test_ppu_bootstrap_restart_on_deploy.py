"""plasma-bootstrap restart after a Runtime deployment (Gate 1 #1582), Host-only.

A fake ``systemctl``/``systemd-run`` and a fake clock replace systemd; locks,
journal, control-plane identity, receipts and the Bootstrap HTTP service are
real. Nothing here touches Z2, FPGA or a DUT.
"""
from __future__ import annotations

import fcntl
import hashlib
import importlib.util
import json
import sys
import os
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from .test_ppu_bootstrap_deployment import deployment
from .test_ppu_bootstrap_upload_retention import service
from .test_ppu_bootstrap_request_auth import UPLOAD, _http, _signed, ppu  # noqa: F401
from .test_ppu_bootstrap_upload_retention import service

ROOT = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location("ppu_deploy_api_restart_retry",
                                               ROOT / "scripts" / "ppu_deploy_api.py")
deploy_api = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = deploy_api
_spec.loader.exec_module(deploy_api)

UNIT = deployment.BOOTSTRAP_SERVICE_UNIT
COORD = "tx-coordinator-0001"
API = "a" * 32
RELEASE = "0.2.1-abcdefabcdef"


class FakeSystemd:
    """systemctl/systemd-run double; a successful restart starts a new PID that
    records its running code, like the real service's startup."""

    def __init__(self, paths, *, pid: int = 100, restart_rc: int = 0, start_new_pid: bool = True,
                 record_running_code: bool = True, systemd_run_rc: int = 0):
        self.paths = paths
        self.pid = pid
        self.restart_rc = restart_rc
        self.start_new_pid = start_new_pid
        self.record_running_code = record_running_code
        self.systemd_run_rc = systemd_run_rc
        self.calls: list[list[str]] = []
        self.units: set[str] = set()

    def __call__(self, argv, **_kwargs):
        argv = list(argv)
        self.calls.append(argv)
        if argv[:1] == ["systemd-run"]:
            unit = argv[argv.index("--unit") + 1]
            rc = self.systemd_run_rc if unit not in self.units else 1
            self.units.add(unit)
            return SimpleNamespace(returncode=rc, stdout="", stderr="unit exists" if rc else "")
        if argv[1] == "show" and "--property=FragmentPath,NeedDaemonReload,ExecStart,Before,After" in argv:
            name = argv[2]
            path = self.paths.systemd_root / name
            command = next(line[10:] for line in path.read_text().splitlines() if line.startswith("ExecStart="))
            return SimpleNamespace(returncode=0, stderr="", stdout=(
                f"FragmentPath={path}\nNeedDaemonReload=no\nExecStart={{ argv[]={command} ; }}\n"
                "Before=plasma-bootstrap.service\nAfter=network-online.target\n"))
        if argv[1:3] == ["show", "-p"]:
            return SimpleNamespace(returncode=0, stdout=f"{self.pid}\n", stderr="")
        if argv[1] == "is-active":
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if argv[1] == "restart":
            if self.restart_rc == 0 and self.start_new_pid:
                self.pid += 1
                if self.record_running_code:
                    deployment.write_running_code(self.paths.bootstrap_state_root,
                                                  self.paths.bootstrap_install_root, pid=self.pid, systemd_root=self.paths.systemd_root)
            return SimpleNamespace(returncode=self.restart_rc, stdout="", stderr="")
        raise AssertionError(argv)

    def restarts(self) -> int:
        return sum(1 for argv in self.calls if argv[:2] == ["systemctl", "restart"])


class Clock:
    def __init__(self):
        self.t = 1000.0
        self.on_sleep = None

    def monotonic(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds
        if self.on_sleep is not None:
            self.on_sleep()


def _write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload))
    path.chmod(0o600)


def _device(tmp_path: Path, *, journal_state="runtime_active", api_state="succeeded"):
    paths = deployment.DeploymentPaths(
        bootstrap_state_root=tmp_path / "state", product_root=tmp_path / "opt",
        systemd_root=tmp_path / "systemd")
    install = paths.bootstrap_install_root
    install.mkdir(parents=True)
    for name in deployment.BOOTSTRAP_RESIDENT_FILES:
        (install / name).write_text(f"# new {name}\n")
    _write_json(install / "control-plane.json", {"transaction_id": COORD, "release_id": RELEASE})
    (paths.product_root / "releases" / RELEASE).mkdir(parents=True)
    (paths.product_root / "current").symlink_to(paths.product_root / "releases" / RELEASE)
    _write_json(paths.journal, {"transaction_id": COORD, "state": journal_state})
    _write_json(paths.bootstrap_state_root / "deployment-api.json",
                {"transaction_id": API, "state": api_state})
    paths.systemd_root.mkdir(parents=True)
    (paths.systemd_root / UNIT).write_text(
        "[Service]\nExecStart=/usr/bin/python3 /opt/plasma/bootstrap/ppu-bootstrap-service.py "
        "serve --host 192.168.2.99 --port 18081\n")
    return paths


def _restart(paths, systemd, clock=None, *, healthy=True):
    clock = clock or Clock()
    lines: list[str] = []
    return deployment.BootstrapRestart(
        paths, run=systemd, sleep=clock.sleep, monotonic=clock.monotonic, now=lambda: 5.0,
        http_get=lambda url: (200, {"service": "plasma-ppu-bootstrap"}) if healthy
        else (_ for _ in ()).throw(ConnectionRefusedError()),
        python="/usr/bin/python3", log=lines.append), lines


def _result(*, state="runtime_active", changed=("ppu-bootstrap-service.py",)):
    return {"result": "PASS",
            "transaction": {"transaction_id": COORD, "state": state},
            "control_plane": {"identity": {"transaction_id": COORD, "release_id": RELEASE,
                                           "control_plane_manifest_sha256": "f" * 64},
                              "changed_files": list(changed),
                              "bootstrap_service_restart_required": bool(changed)}}


def _receipt(paths) -> dict:
    return json.loads(paths.restart_receipt.read_text())


def _old_running_code(paths, pid=100):
    """The running service recorded OLDER resident code than now installed."""
    payload = deployment.write_running_code(paths.bootstrap_state_root,
                                            paths.bootstrap_install_root, pid=pid)
    payload["resident"]["ppu-bootstrap-service.py"] = "0" * 64
    _write_json(paths.running_code, payload)


def _completion_fixture(tmp_path, *, source="local", tx="b" * 32,
                        release_id="0.2.1-abcdefabcdef", api_record=None,
                        paths=None):
    """A real file-backed Coordinator/installed/Bootstrap completion snapshot."""
    paths = paths or service.ServicePaths(product_root=tmp_path / "opt", state_root=tmp_path / "state")
    product = paths.product_root
    release = product / "releases" / release_id
    bootstrap = product / "bootstrap"
    bootstrap.mkdir(parents=True, exist_ok=True)
    release.mkdir(parents=True, exist_ok=True)
    _write_json(release / "release.json", {"role": "ppu", "target": "linux-armv7l",
                                          "product_version": release_id.rsplit("-", 1)[0],
                                          "git_sha": "abcdefabcdef" + "0" * 28})
    current = product / "current"
    if current.is_symlink():
        current.unlink()
    current.symlink_to(release)
    artifact = "d" * 64
    for name in deployment.BOOTSTRAP_RESIDENT_FILES:
        (bootstrap / name).write_text(f"{name} installed\n")
    files = {"ppu-bootstrap-service.py": hashlib.sha256(
        (bootstrap / "ppu-bootstrap-service.py").read_bytes()).hexdigest()}
    manifest_path = release / "runtime/control-plane/control-plane-manifest.json"
    _write_json(manifest_path, {"files": files})
    manifest_sha = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    _write_json(bootstrap / "control-plane.json", {
        "schema": "plasma.ppu.control-plane-identity.v1", "transaction_id": tx,
        "release_id": release_id, "release_archive_sha256": artifact,
        "release_git_sha": "abcdefabcdef" + "0" * 28,
        "control_plane_manifest_sha256": manifest_sha})
    _write_json(product / "install/last-install.json", {
        "result": "PASS", "release_id": release_id, "release_root": str(release),
        "archive_sha256": artifact})
    api_tx = ("a" * 32 if tx == "b" * 32 else "c" * 32) if source == "api" else None
    _write_json(paths.coordinator_journal, {
        "schema_version": 1, "sequence": 1, "kind": "ppu-runtime",
        "state": "runtime_active", "transaction_id": tx,
        "release_id": release_id, "artifact_sha256": artifact,
        "api_transaction_id": api_tx})
    paths.coordinator_lock.touch(mode=0o600)
    paths.coordinator_lock.chmod(0o600)
    receipt = {"state": "not_required", "mode": "http" if api_tx else "local",
               "coordinator_transaction_id": tx, "api_transaction_id": api_tx,
               "release_id": release_id, "control_plane_manifest_sha256": manifest_sha}
    _write_json(paths.restart_receipt, receipt)
    _write_json(paths.state_root / "bootstrap-running-code.json", {
        "pid": os.getpid(), "resident": deployment.resident_code_identity(bootstrap)})
    if api_record is None and source == "api":
        api_record = {"schema_version": 1, "state": "succeeded",
                      "transaction_id": api_tx, "upload_id": "e" * 32,
                      "result": {"result": "PASS", "kit_release_id": release_id,
                                 "install_evidence": {"archive_sha256": artifact},
                                 "coordinator_receipt": {"api_transaction_id": api_tx,
                                                         "coordinator_transaction_id": tx}}}
    if api_record is not None:
        _write_json(paths.deployment_record, api_record)
    elif paths.deployment_record.is_file():
        api_record = json.loads(paths.deployment_record.read_text())
    return paths, {"state": "runtime_active", "release_id": release_id,
                   "git_sha": "abcdefabcdef" + "0" * 28}, api_record


def test_maced_status_reports_local_success_and_preserves_api_history(ppu, tmp_path):
    server, paths = ppu
    historical = {"schema_version": 1, "state": "succeeded", "transaction_id": "c" * 32,
                  "upload_id": "e" * 32, "result": {"result": "PASS"}}
    _completion_fixture(tmp_path, paths=paths, api_record=historical)
    status, raw, *_ = _signed(server.server_port, "GET", "/v1/status", None)
    assert status == 200, raw
    payload = json.loads(raw)
    assert payload["runtime"]["release_id"] == "0.2.1-abcdefabcdef"
    assert payload["bootstrap"]["installed_software_release_id"] == payload["runtime"]["release_id"]
    assert payload["bootstrap"]["running_software_release_id"] == payload["runtime"]["release_id"]
    assert payload["runtime_deployment"]["state"] == "succeeded"
    assert payload["deployment"]["source"] == "local"
    assert payload["api_deployment"] == historical
    status, raw, *_ = _signed(server.server_port, "GET", "/v1/deployment", None)
    assert status == 200, raw
    detail = json.loads(raw)
    assert detail["deployment"] == historical
    assert detail["runtime_deployment"]["source"] == "local"


@pytest.mark.parametrize("previous,current", [
    ("api", "api"), ("api", "local"), ("local", "api"), ("local", "local")])
def test_latest_verified_runtime_deployment_supersedes_only_terminal_history(tmp_path, previous, current):
    paths, old_runtime, old_record = _completion_fixture(
        tmp_path, source=previous, tx="d" * 32,
        release_id="0.2.0-abcdefabcdef")
    assert service._runtime_deployment_state(paths, old_runtime, old_record)["state"] == "succeeded"
    paths, runtime, record = _completion_fixture(
        tmp_path, paths=paths, source=current, tx="b" * 32,
        api_record=old_record if current == "local" else None)
    state = service._runtime_deployment_state(paths, runtime, record)
    assert state["state"] == "succeeded" and state["source"] == current
    assert state["coordinator_transaction_id"] == "b" * 32
    if previous == "api" and current == "local":
        assert record["transaction_id"] == "c" * 32  # historical bytes retained
    elif current == "api":
        assert record["transaction_id"] == "a" * 32
    else:
        assert record is None


@pytest.mark.parametrize("later", ["b2", "b3", "fpga", "foreign_runtime", "unresolved"])
def test_api_runtime_completion_survives_only_independent_terminal_operations(tmp_path, later):
    paths, runtime, record = _completion_fixture(tmp_path, source="api")
    if later == "b2":
        record = {"state": "admitted", "transaction_id": "c" * 32,
                  "result": {"stage": "package_admission_only"}}
    elif later in {"b3", "fpga"}:
        record = {"state": "succeeded", "transaction_id": "c" * 32}
        if later == "b3":
            record.update(mode="activate", fpga_load=False)
        else:
            record["kind"] = "fpga-resolve"
        _write_json(paths.coordinator_journal, {
            "schema_version": 1, "sequence": 2, "transaction_id": "d" * 32,
            "kind": "bundle" if later == "b3" else "fpga-resolve",
            "state": "asset_set_active" if later == "b3" else "fpga_loaded",
            "api_transaction_id": "c" * 32})
    else:
        record["transaction_id"] = "c" * 32
        if later == "unresolved":
            record["state"] = "recovery_required"
    state = service._runtime_deployment_state(paths, runtime, record)
    if later in {"b2", "b3", "fpga"}:
        assert state["state"] == "succeeded"
        assert state["api_transaction_id"] == "a" * 32
        assert state["coordinator_transaction_id"] == "b" * 32
    else:
        assert state["state"] != "succeeded"


@pytest.mark.parametrize("damage", [None, "digest", "artifact", "missing", "restart"])
def test_reconciled_api_runtime_requires_exact_existing_proof(tmp_path, damage):
    paths, runtime, record = _completion_fixture(tmp_path, source="api")
    api_tx = record["transaction_id"]
    tx = "b" * 32
    release_id = runtime["release_id"]
    original = {**record, "state": "recovery_required",
                "error_code": service.RECONCILE_ERROR_CODE, "result": None}
    journal = json.loads(paths.coordinator_journal.read_text())
    evidence = {"schema": service.RECONCILE_SCHEMA,
                "decision": "CONFIRMED_EXECUTED_VERIFIED",
                "api_transaction_id": api_tx, "original_api_record": original,
                "coordinator": journal}
    if damage == "artifact":
        evidence["coordinator"]["artifact_sha256"] = "0" * 64
    path = paths.reconciliation_root / f"{api_tx}.json"
    _write_json(path, evidence)
    record = {**original, "state": "reconciled", "reconciliation": {
        "schema": service.RECONCILE_SCHEMA, "decision": evidence["decision"],
        "coordinator_transaction_id": tx, "release_id": release_id,
        "evidence_record": f"{paths.reconciliation_root.name}/{api_tx}.json",
        "evidence_record_sha256": hashlib.sha256(path.read_bytes()).hexdigest()}}
    if damage == "digest":
        record["reconciliation"]["evidence_record_sha256"] = "0" * 64
    elif damage == "missing":
        path.unlink()
    elif damage == "restart":
        receipt = json.loads(paths.restart_receipt.read_text())
        receipt["state"] = "failed"
        _write_json(paths.restart_receipt, receipt)
    state = service._runtime_deployment_state(paths, runtime, record)
    assert (state["state"] == "succeeded") == (damage is None)
    assert record["result"] is None


def test_status_reuses_resident_hashes_and_cached_helper(tmp_path, monkeypatch):
    paths, runtime, record = _completion_fixture(tmp_path)
    assert service._runtime_deployment_state(paths, runtime, record)["state"] == "succeeded"
    sha256 = service._sha256

    def manifest_only(path):
        assert path.name != "ppu-bootstrap-service.py"
        return sha256(path)

    def no_reload(*args, **kwargs):
        raise AssertionError("unchanged read-only helper reloaded")

    monkeypatch.setattr(service, "_sha256", manifest_only)
    monkeypatch.setattr(service, "_load_script", no_reload)
    assert service._runtime_deployment_state(paths, runtime, record)["state"] == "succeeded"
    (paths.product_root / "bootstrap/ppu-bootstrap-service.py").write_text("changed")
    assert service._runtime_deployment_state(paths, runtime, record)["state"] != "succeeded"


@pytest.mark.parametrize("source", ["api", "local"])
def test_same_version_update_uses_new_transaction_without_restarting_unchanged_code(tmp_path, source):
    paths, runtime, record = _completion_fixture(tmp_path, source=source, tx="d" * 32)
    assert service._runtime_deployment_state(paths, runtime, record)["state"] == "succeeded"
    paths, runtime, record = _completion_fixture(
        tmp_path, paths=paths, source=source, tx="b" * 32,
        api_record=record if source == "local" else None)
    state = service._runtime_deployment_state(paths, runtime, record)
    assert state["state"] == "succeeded"
    assert state["coordinator_transaction_id"] == "b" * 32
    assert state["bootstrap_restart"]["state"] == "not_required"


@pytest.mark.parametrize("damage", [
    "api_unresolved", "journal_tx", "journal_artifact", "install_artifact",
    "manifest", "receipt_tx", "receipt_release", "receipt_scheduled",
    "receipt_failed", "running_code", "running_digest", "runtime_release",
    "bootstrap_git_sha", "control_identity_tx", "missing_install", "missing_journal",
    "interrupted_journal"])
def test_runtime_completion_refuses_unverified_or_unresolved_evidence(tmp_path, damage):
    historical = {"schema_version": 1, "state": "succeeded", "transaction_id": "c" * 32,
                  "upload_id": "e" * 32, "result": {"result": "PASS"}}
    paths, runtime, record = _completion_fixture(tmp_path, api_record=historical)
    targets = {
        "journal_tx": (paths.coordinator_journal, "transaction_id", "z" * 32),
        "journal_artifact": (paths.coordinator_journal, "artifact_sha256", "0" * 64),
        "install_artifact": (paths.product_root / "install/last-install.json", "archive_sha256", "0" * 64),
        "receipt_tx": (paths.restart_receipt, "coordinator_transaction_id", "z" * 32),
        "receipt_release": (paths.restart_receipt, "release_id", "other"),
        "receipt_scheduled": (paths.restart_receipt, "state", "scheduled"),
        "receipt_failed": (paths.restart_receipt, "state", "failed"),
        "running_code": (paths.state_root / "bootstrap-running-code.json", "pid", -1),
        "bootstrap_git_sha": (paths.product_root / "bootstrap/control-plane.json",
                              "release_git_sha", "0" * 40),
        "control_identity_tx": (paths.product_root / "bootstrap/control-plane.json",
                                "transaction_id", "z" * 32),
        "interrupted_journal": (paths.coordinator_journal, "state", "staging"),
    }
    if damage in targets:
        path, key, value = targets[damage]
        payload = json.loads(path.read_text())
        payload[key] = value
        _write_json(path, payload)
    elif damage == "api_unresolved":
        record["state"] = "running"
    elif damage == "manifest":
        (paths.product_root / "releases" / runtime["release_id"] /
         "runtime/control-plane/control-plane-manifest.json").write_text("{}")
    elif damage == "runtime_release":
        runtime["release_id"] = "other"
    elif damage == "missing_install":
        (paths.product_root / "install/last-install.json").unlink()
    elif damage == "missing_journal":
        paths.coordinator_journal.unlink()
    elif damage == "running_digest":
        running = paths.state_root / "bootstrap-running-code.json"
        payload = json.loads(running.read_text())
        payload["resident"]["ppu-bootstrap-service.py"] = "0" * 64
        _write_json(running, payload)
    state = service._runtime_deployment_state(paths, runtime, record)
    assert state["state"] != "succeeded"


def test_active_local_coordinator_lock_blocks_completion(tmp_path):
    paths, runtime, record = _completion_fixture(tmp_path)
    with paths.coordinator_lock.open("rb") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            assert service._runtime_deployment_state(paths, runtime, record)["state"] == "running"
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def test_mock_runtime_without_physical_deployment_keeps_commissioning_available(tmp_path):
    paths = service.ServicePaths(product_root=tmp_path / "opt", state_root=tmp_path / "state",
                                 package_target_file=tmp_path / "ppu-package-target.json")
    runtime = {"state": "runtime_active", "release_id": "mock-runtime"}
    assert service._runtime_deployment_state(paths, runtime, None)["state"] == "outcome_unknown"
    _write_json(paths.package_target_file, {"platform": "mock", "board": "mock",
                                            "fpga_part": "mock"})
    assert service._runtime_deployment_state(paths, runtime, None) is None
    assert service._runtime_deployment_state(
        paths, runtime, {"state": "running", "transaction_id": "a" * 32})["state"] == "running"
    _write_json(paths.coordinator_journal, {"schema_version": 1, "sequence": 1,
                                            "kind": "bundle", "state": "asset_set_active",
                                            "transaction_id": "b" * 32})
    bundle = {"state": "succeeded", "transaction_id": "a" * 32}
    assert service._runtime_deployment_state(paths, runtime, bundle) is None
    journal = json.loads(paths.coordinator_journal.read_text())
    journal["state"] = "recovery_required"
    _write_json(paths.coordinator_journal, journal)
    assert service._runtime_deployment_state(paths, runtime, bundle)["state"] != "succeeded"


# 1 -------------------------------------------------------------------------------
def test_unchanged_running_code_is_not_restarted(tmp_path):
    paths = _device(tmp_path)
    deployment.write_running_code(paths.bootstrap_state_root, paths.bootstrap_install_root, pid=100, systemd_root=paths.systemd_root)
    systemd = FakeSystemd(paths)
    restarter, _ = _restart(paths, systemd)
    # Even with a change set, the running process already runs the installed bytes.
    receipt = restarter.after_deploy(_result(), api_transaction_id=None)
    assert receipt["state"] == "not_required" and receipt["basis"] == "running_code"
    assert systemd.restarts() == 0 and _receipt(paths)["state"] == "not_required"


def test_without_running_evidence_only_resident_changes_need_a_restart(tmp_path):
    paths = _device(tmp_path)
    systemd = FakeSystemd(paths)
    restarter, _ = _restart(paths, systemd)
    receipt = restarter.after_deploy(_result(changed=("ppu_site_worker.py",
                                                      "ppu-bootstrap-deployment.py")),
                                     api_transaction_id=None)
    assert receipt["state"] == "not_required" and receipt["basis"] == "changed_files"
    assert systemd.restarts() == 0


# 2 -------------------------------------------------------------------------------
def test_local_deploy_restarts_synchronously_with_pid_health_and_code_evidence(tmp_path):
    paths = _device(tmp_path)
    _old_running_code(paths)
    systemd = FakeSystemd(paths)
    restarter, _ = _restart(paths, systemd)
    receipt = restarter.after_deploy(_result(), api_transaction_id=None)
    assert receipt["state"] == "restarted" and receipt["mode"] == "local"
    assert receipt["before_pid"] == 100 and receipt["after_pid"] == 101
    assert receipt["health"]["url"] == "http://192.168.2.99:18081/v1/health"
    assert receipt["running_code"]["pid"] == 101
    assert receipt["running_code"]["resident"] == deployment.resident_code_identity(
        paths.bootstrap_install_root)
    assert receipt["release_id"] == RELEASE and receipt["coordinator_transaction_id"] == COORD
    assert systemd.restarts() == 1
    assert not any(argv[0] == "systemd-run" for argv in systemd.calls)


# 3 -------------------------------------------------------------------------------
def test_http_deploy_schedules_a_transient_timer_outside_the_service(tmp_path):
    paths = _device(tmp_path, api_state="running")   # worker has not written its record yet
    _old_running_code(paths)
    systemd = FakeSystemd(paths)
    restarter, _ = _restart(paths, systemd)
    receipt = restarter.after_deploy(_result(), api_transaction_id=API)
    assert receipt["state"] == "scheduled" and receipt["mode"] == "http"
    assert systemd.restarts() == 0          # scheduled is never restarted
    (argv,) = [a for a in systemd.calls if a[0] == "systemd-run"]
    assert "--on-active=15s" in argv and "--collect" in argv
    assert receipt["unit"] == argv[argv.index("--unit") + 1]
    # The timer runs the NEWLY installed tool with arguments its own parser accepts.
    script = argv.index(str(paths.bootstrap_install_root / "ppu-bootstrap-deployment.py"))
    args = deployment._parser().parse_args(argv[script + 1:])
    assert (args.command, args.coordinator_transaction_id, args.api_transaction_id,
            args.release_id) == ("restart-bootstrap", COORD, API, RELEASE)
    assert args.bootstrap_state_root == paths.bootstrap_state_root

    # Timer fires while the record is still running: wait without any lock held.
    clock = Clock()
    seen_locks: list[bool] = []

    def worker_finishes():
        seen_locks.append(_can_take(paths.restart_fence) and _can_take(paths.lock))
        _write_json(paths.bootstrap_state_root / "deployment-api.json",
                    {"transaction_id": API, "state": "succeeded"})

    clock.on_sleep = worker_finishes
    timer, _ = _restart(paths, systemd, clock)
    done = timer.guard(coordinator_transaction_id=COORD, api_transaction_id=API,
                       release_id=RELEASE, deadline_s=30)
    assert done["state"] == "restarted" and systemd.restarts() == 1
    assert seen_locks == [True]
    assert [h["state"] for h in _receipt(paths)["history"]] == ["scheduled", "restarted"]


def _can_take(path: Path) -> bool:
    with path.open("a+b") as stream:
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        return True


# 4 -------------------------------------------------------------------------------
def test_failed_deployment_never_reaches_the_restart(tmp_path, monkeypatch):
    paths = _device(tmp_path)

    def boom(self, request):
        raise deployment.DeploymentError("deployment failed: activation failed")

    monkeypatch.setattr(deployment, "_load_installer", lambda path: object())
    monkeypatch.setattr(deployment.DeploymentCoordinator, "execute", boom)
    monkeypatch.setattr(deployment, "BootstrapRestart",
                        lambda *a, **k: pytest.fail("restart must not run"))
    artifact = tmp_path / "release.tar.gz"
    artifact.write_bytes(b"x")
    rc = deployment.main([
        "--bootstrap-state-root", str(paths.bootstrap_state_root),
        "--product-root", str(paths.product_root), "--systemd-root", str(paths.systemd_root),
        "deploy", "--release-artifact", str(artifact), "--plasma-python", "/usr/bin/python3",
        "--gateway-host", "192.168.2.99", "--ppu-id", "z2", "--facility-id", "lab"])
    assert rc == 2 and not paths.restart_receipt.exists()


@pytest.mark.parametrize("state", ["failed", "rolled_back", "recovery_required", "verify_failed"])
def test_unsuccessful_result_is_refused_by_the_trigger(tmp_path, state):
    paths = _device(tmp_path)
    systemd = FakeSystemd(paths)
    restarter, _ = _restart(paths, systemd)
    with pytest.raises(deployment.DeploymentError, match="SUCCESSFUL"):
        restarter.after_deploy(_result(state=state), api_transaction_id=None)
    assert systemd.calls == []


# 5 -------------------------------------------------------------------------------
@pytest.mark.parametrize("journal_state,api_state,reason", [
    ("rolled_back", "succeeded", "NOT_SUCCESSFUL"),
    ("recovery_required", "succeeded", "NOT_SUCCESSFUL"),
    ("runtime_active", "failed", "NOT_SUCCESSFUL"),
    ("runtime_active", "recovery_required", "NOT_SUCCESSFUL"),
])
def test_terminal_but_unsuccessful_transaction_is_skipped(tmp_path, journal_state, api_state,
                                                          reason):
    paths = _device(tmp_path, journal_state=journal_state, api_state=api_state)
    systemd = FakeSystemd(paths)
    restarter, _ = _restart(paths, systemd)
    receipt = restarter.guard(coordinator_transaction_id=COORD, api_transaction_id=API,
                              release_id=RELEASE, deadline_s=5)
    assert (receipt["state"], receipt["reason"]) == ("skipped", reason)
    assert systemd.restarts() == 0 and _receipt(paths)["state"] == "skipped"


# 6 -------------------------------------------------------------------------------
@pytest.mark.parametrize("held,reason", [("lock", "DEPLOYMENT_LOCK_BUSY"),
                                         ("restart_fence", "RESTART_FENCE_BUSY")])
def test_busy_lock_is_retried_then_skipped_without_restart(tmp_path, held, reason):
    paths = _device(tmp_path)
    systemd = FakeSystemd(paths)
    clock = Clock()
    restarter, _ = _restart(paths, systemd, clock)
    path = getattr(paths, held)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX if held == "lock" else fcntl.LOCK_SH)
        receipt = restarter.guard(coordinator_transaction_id=COORD, api_transaction_id=API,
                                  release_id=RELEASE, deadline_s=5)
    assert (receipt["state"], receipt["reason"]) == ("skipped", reason)
    assert systemd.restarts() == 0 and clock.t >= 1005.0


# 7 -------------------------------------------------------------------------------
def test_restart_guard_and_http_admission_are_mutually_exclusive(ppu):  # noqa: F811
    server, paths = ppu
    paths.state_root.mkdir(parents=True, exist_ok=True)
    # Guard side holds the fence exclusive: a new mutation is refused before any effect.
    with paths.restart_fence.open("a+b") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        status, raw, _headers = _http(server.server_port, "POST", "/v1/uploads", body=UPLOAD)
        assert status == 503 and json.loads(raw)["error"] == "bootstrap_restart_in_progress"
        assert not paths.uploads_root.exists() or not any(paths.uploads_root.iterdir())
    status, raw, *_ = _signed(server.server_port, "POST", "/v1/uploads", UPLOAD)
    assert status == 201, raw


def test_deployment_worker_holds_the_fence_until_its_record_is_written(tmp_path):
    paths = service.ServicePaths(state_root=tmp_path / "state")
    release, started = threading.Event(), threading.Event()

    def worker():
        started.set()
        release.wait(5)

    ended = []
    owner = SimpleNamespace(bootstrap_paths=paths, deployment_thread=None,
                            operation_gate=SimpleNamespace(
                                transition=lambda state, **kw: ended.append((state, kw["owner_id"]))))
    service.BootstrapHTTPServer._start_worker(owner, worker, "owner-1", API)
    started.wait(5)
    assert not _can_take(paths.restart_fence)       # guard cannot slip in mid-transaction
    release.set()
    owner.deployment_thread.join(5)
    assert _can_take(paths.restart_fence)
    # DPS-01: a worker never leaves its own DEPLOYMENT held when it ends.
    assert ended == [("RECOVERY", "owner-1")]


@pytest.mark.parametrize("state, transaction, expected", [
    ("queued", API, "recovery_required"),
    ("running", API, "recovery_required"),
    ("succeeded", API, "succeeded"),
    ("queued", "b" * 32, "queued"),
])
def test_worker_exception_never_leaves_its_own_inflight_record(tmp_path, capsys,
                                                             state, transaction, expected):
    paths = service.ServicePaths(state_root=tmp_path / "state")
    service._atomic_json(paths.deployment_record, {
        "schema_version": 1, "transaction_id": transaction,
        "upload_id": "c" * 32, "state": state,
    })
    transitions = []
    owner = SimpleNamespace(bootstrap_paths=paths, deployment_thread=None,
                            operation_gate=SimpleNamespace(
                                transition=lambda state, **kw: transitions.append(state)))

    def worker():
        raise OSError("private fixture detail")

    service.BootstrapHTTPServer._start_worker(owner, worker, "owner-1", API)
    owner.deployment_thread.join(5)
    assert not owner.deployment_thread.is_alive()
    result = service._deployment_api_record(paths)
    assert result["state"] == expected
    assert result["transaction_id"] == transaction
    if expected == "recovery_required":
        assert result["error_code"] == "deployment_worker_unreconciled"
        assert result["result"] is None
    assert transitions[-1] == "RECOVERY"
    assert _can_take(paths.restart_fence)
    diagnostic = capsys.readouterr().err
    assert "deployment worker failed" in diagnostic and API in diagnostic
    assert "private fixture detail" not in diagnostic


def test_request_in_flight_makes_the_guard_wait_not_restart(tmp_path):
    paths = _device(tmp_path)
    fd = service._restart_fence_shared(service.ServicePaths(state_root=paths.bootstrap_state_root))
    systemd = FakeSystemd(paths)
    clock = Clock()
    clock.on_sleep = lambda: service._release_restart_fence(fd) if clock.t >= 1003 else None
    restarter, _ = _restart(paths, systemd, clock)
    _old_running_code(paths)
    receipt = restarter.guard(coordinator_transaction_id=COORD, api_transaction_id=API,
                              release_id=RELEASE, deadline_s=30)
    assert receipt["state"] == "restarted" and clock.t >= 1003


# 8 -------------------------------------------------------------------------------
def test_stale_timer_never_restarts_or_overwrites_the_newer_receipt(tmp_path):
    paths = _device(tmp_path)
    newer = {"schema": deployment.BOOTSTRAP_RESTART_RECEIPT_SCHEMA,
             "coordinator_transaction_id": COORD, "state": "not_required"}
    _write_json(paths.restart_receipt, newer)
    systemd = FakeSystemd(paths)
    restarter, lines = _restart(paths, systemd)
    receipt = restarter.guard(coordinator_transaction_id="tx-older", api_transaction_id=API,
                              release_id=RELEASE, deadline_s=5)
    assert (receipt["state"], receipt["reason"]) == ("skipped", "STALE_TRANSACTION")
    assert receipt["receipt_written"] is False and _receipt(paths) == newer
    assert systemd.restarts() == 0 and "receipt not owned" in lines[-1]


# 9 -------------------------------------------------------------------------------
def test_duplicate_trigger_and_timer_never_restart_twice(tmp_path):
    paths = _device(tmp_path)
    _old_running_code(paths)
    systemd = FakeSystemd(paths)
    restarter, _ = _restart(paths, systemd)
    first = restarter.after_deploy(_result(), api_transaction_id=API)
    again = restarter.after_deploy(_result(), api_transaction_id=API)
    assert first["state"] == again["state"] == "scheduled"
    assert sum(1 for a in systemd.calls if a[0] == "systemd-run") == 1
    done = restarter.guard(coordinator_transaction_id=COORD, api_transaction_id=API,
                           release_id=RELEASE, deadline_s=5)
    twice = restarter.guard(coordinator_transaction_id=COORD, api_transaction_id=API,
                            release_id=RELEASE, deadline_s=5)
    assert done["state"] == twice["state"] == "restarted" and systemd.restarts() == 1


def test_timer_scheduling_failure_is_a_failed_receipt(tmp_path):
    paths = _device(tmp_path)
    _old_running_code(paths)
    systemd = FakeSystemd(paths, systemd_run_rc=1)
    restarter, _ = _restart(paths, systemd)
    receipt = restarter.after_deploy(_result(), api_transaction_id=API)
    assert (receipt["state"], receipt["reason"]) == ("failed", "SCHEDULE_FAILED")
    assert _receipt(paths)["state"] == "failed"


# 10 / 11 ---------------------------------------------------------------------------
@pytest.mark.parametrize("kwargs,healthy,reason", [
    ({"restart_rc": 1}, True, "SYSTEMCTL_RESTART_FAILED"),
    ({"start_new_pid": False}, True, "SERVICE_NOT_ACTIVE_WITH_NEW_PID"),
    ({}, False, "HEALTH_FAILED"),
    ({"record_running_code": False}, True, "RUNNING_CODE_UNVERIFIED"),
])
def test_restart_failures_are_recorded_and_never_raise(tmp_path, kwargs, healthy, reason):
    paths = _device(tmp_path)
    _old_running_code(paths)
    systemd = FakeSystemd(paths, **kwargs)
    restarter, _ = _restart(paths, systemd, healthy=healthy)
    receipt = restarter.after_deploy(_result(), api_transaction_id=None)
    assert (receipt["state"], receipt["reason"]) == ("failed", reason)
    assert _receipt(paths)["reason"] == reason
    if reason == "HEALTH_FAILED":
        assert receipt["after_pid"] == 101    # the PID changed, the API did not answer


def test_cli_keeps_the_deployment_result_when_the_restart_fails(tmp_path, monkeypatch, capsys):
    paths = _device(tmp_path)

    class Failing:
        def __init__(self, *_a, **_k):
            pass

        def after_deploy(self, result, *, api_transaction_id):
            raise RuntimeError("systemd unavailable")

    monkeypatch.setattr(deployment, "_load_installer", lambda path: object())
    monkeypatch.setattr(deployment.DeploymentCoordinator, "execute",
                        lambda self, request: _result())
    monkeypatch.setattr(deployment, "BootstrapRestart", Failing)
    artifact = tmp_path / "release.tar.gz"
    artifact.write_bytes(b"x")
    rc = deployment.main([
        "--bootstrap-state-root", str(paths.bootstrap_state_root),
        "--product-root", str(paths.product_root), "--systemd-root", str(paths.systemd_root),
        "deploy", "--release-artifact", str(artifact), "--plasma-python", "/usr/bin/python3",
        "--gateway-host", "192.168.2.99", "--ppu-id", "z2", "--facility-id", "lab"])
    printed = json.loads(capsys.readouterr().out)
    assert rc == 0 and printed["result"] == "PASS"
    plane = printed["control_plane"]
    assert plane["bootstrap_service_restart_required"] is True        # unchanged field
    assert plane["bootstrap_service_restart"]["state"] == "failed"


# 12 ---------------------------------------------------------------------------------
def _client(responses):
    client = object.__new__(deploy_api.BootstrapAPIClient)
    calls: list[tuple[str, str]] = []

    def call(method, path, body):
        calls.append((method, path))
        item = responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    client._call = call
    return deploy_api, client, calls


def test_status_read_retries_a_transient_restart_window_with_get_only():
    record = {"deployment": {"transaction_id": API, "state": "succeeded",
                             "result": {"result": "PASS"}}}
    deploy_api, client, calls = _client([
        deploy_api_error("API_CHALLENGE_TRANSPORT_FAILED"),
        deploy_api_unknown("API_TRANSPORT_OUTCOME_UNKNOWN:ConnectionRefusedError"),
        deploy_api_error("API_HTTP_REJECTED:503"),
        record])
    clock = Clock()
    got = client.deployment_state(API, sleep=clock.sleep, monotonic=clock.monotonic)
    assert got["state"] == "succeeded"
    assert calls == [("GET", "/v1/deployment")] * 4 and clock.t == 1000.0 + 3 * 2.5


def test_status_retry_is_bounded_and_becomes_outcome_unknown():
    deploy_api, client, calls = _client(
        [deploy_api_unknown("API_TRANSPORT_OUTCOME_UNKNOWN:OSError")] * 20)
    clock = Clock()
    with pytest.raises(deploy_api.DeploymentOutcomeUnknown, match="AFTER_BOUNDED_RETRY:8"):
        client.deployment_state(API, sleep=clock.sleep, monotonic=clock.monotonic)
    assert len(calls) == deploy_api.STATUS_RETRY_ATTEMPTS
    assert all(method == "GET" for method, _ in calls)
    assert clock.t - 1000.0 <= deploy_api.STATUS_RETRY_BUDGET_S


# 13 ---------------------------------------------------------------------------------
def test_status_identity_mismatch_and_unproven_response_are_never_retried():
    deploy_api, client, calls = _client([{"deployment": {"transaction_id": "b" * 32,
                                                         "state": "succeeded"}}])
    with pytest.raises(deploy_api.DeploymentOutcomeUnknown, match="STATE_UNKNOWN"):
        client.deployment_state(API, sleep=lambda s: None)
    assert len(calls) == 1
    deploy_api, client, calls = _client([deploy_api_error("API_RESPONSE_UNAUTHENTICATED")])
    with pytest.raises(deploy_api.DeploymentAPIError, match="UNAUTHENTICATED"):
        client.deployment_state(API, sleep=lambda s: None)
    assert len(calls) == 1


@pytest.mark.parametrize("mutate", ["control_plane_tx", "control_plane_release", "current",
                                    "api_tx"])
def test_transaction_or_release_identity_mismatch_is_skipped(tmp_path, mutate):
    paths = _device(tmp_path)
    install = paths.bootstrap_install_root
    if mutate == "control_plane_tx":
        _write_json(install / "control-plane.json", {"transaction_id": "tx-other",
                                                     "release_id": RELEASE})
    elif mutate == "control_plane_release":
        _write_json(install / "control-plane.json", {"transaction_id": COORD,
                                                     "release_id": "0.2.1-000000000000"})
    elif mutate == "current":
        (paths.product_root / "current").unlink()
        (paths.product_root / "releases" / "older").mkdir()
        (paths.product_root / "current").symlink_to(paths.product_root / "releases" / "older")
    else:
        _write_json(paths.bootstrap_state_root / "deployment-api.json",
                    {"transaction_id": "c" * 32, "state": "succeeded"})
    systemd = FakeSystemd(paths)
    restarter, _ = _restart(paths, systemd)
    receipt = restarter.guard(coordinator_transaction_id=COORD, api_transaction_id=API,
                              release_id=RELEASE, deadline_s=5)
    expected = "STALE_TRANSACTION" if mutate == "api_tx" else "RELEASE_IDENTITY_MISMATCH"
    assert (receipt["state"], receipt["reason"]) == ("skipped", expected)
    assert systemd.restarts() == 0


# 14 ---------------------------------------------------------------------------------
def test_receipt_persists_and_is_served_by_status_and_deployment_reads(ppu):  # noqa: F811
    server, paths = ppu
    receipt = {"schema": deployment.BOOTSTRAP_RESTART_RECEIPT_SCHEMA, "state": "restarted",
               "coordinator_transaction_id": COORD, "release_id": RELEASE,
               "history": [{"state": "scheduled"}, {"state": "restarted"}]}
    _write_json(paths.restart_receipt, receipt)
    status, raw, *_ = _signed(server.server_port, "GET", "/v1/deployment", None)
    assert status == 200 and json.loads(raw)["bootstrap_restart"] == receipt
    status, raw, *_ = _signed(server.server_port, "GET", "/v1/status", None)
    assert status == 200 and json.loads(raw)["bootstrap_restart"] == receipt


def test_running_code_records_the_loaded_resident_modules(tmp_path):
    paths = _device(tmp_path)
    payload = deployment.write_running_code(paths.bootstrap_state_root,
                                            paths.bootstrap_install_root, pid=4321)
    assert payload["pid"] == 4321
    assert set(payload["resident"]) == set(deployment.BOOTSTRAP_RESIDENT_FILES)
    assert os.stat(paths.running_code).st_mode & 0o077 == 0


def deploy_api_error(code):
    return deploy_api.DeploymentAPIError(code)


def deploy_api_unknown(code):
    return deploy_api.DeploymentOutcomeUnknown(code)


@pytest.mark.parametrize("failure", ["preinstall", "rollback"])
def test_failed_update_preserves_only_the_verified_previous_runtime(tmp_path, failure):
    paths, runtime, old_record = _completion_fixture(tmp_path, source="api")
    previous = service._runtime_deployment_state(paths, runtime, old_record)
    assert previous["state"] == "succeeded"
    failed = {"state": "failed", "transaction_id": "c" * 32,
              "upload_id": "f" * 32, "previous_runtime": previous,
              "previous_coordinator_sha256": hashlib.sha256(paths.coordinator_journal.read_bytes()).hexdigest(),
              "error_code": "kit_preinstall_refused", "result": None}
    if failure == "rollback":
        _write_json(paths.coordinator_journal, {
            "schema_version": 1, "sequence": 2, "kind": "ppu-runtime",
            "transaction_id": "d" * 32, "api_transaction_id": "c" * 32,
            "state": "rolled_back", "error_code": "activation_failed_rolled_back"})
        terminal = service._coordinator_safe_failure(paths, "c" * 32, "b" * 32)
        failed.update(error_code=terminal["error_code"], result={"coordinator_receipt": terminal})
    assert service._runtime_deployment_state(paths, runtime, failed) == previous
    assert service._runtime_deployment_state(paths, runtime, {**failed, "state": "recovery_required"})["state"] == "recovery_required"
    assert service._runtime_deployment_state(paths, runtime, {**failed, "previous_runtime": None})["state"] != "succeeded"
    if failure == "rollback":
        assert service._runtime_deployment_state(paths, runtime, {**failed, "result": None})["state"] != "succeeded"
        # A second safe preflight refusal must not require a new Coordinator
        # transaction or erase the original successful runtime proof.
        again = {**failed, "transaction_id": "e" * 32, "error_code": "kit_preinstall_refused",
                 "result": None, "previous_coordinator_sha256": hashlib.sha256(
                     paths.coordinator_journal.read_bytes()).hexdigest()}
        assert service._runtime_deployment_state(paths, runtime, again) == previous
        assert service._runtime_deployment_state(paths, runtime, {**again, "previous_coordinator_sha256": "0" * 64})["state"] != "succeeded"
    (paths.product_root / "bootstrap/ppu-bootstrap-service.py").write_text("damaged")
    assert service._runtime_deployment_state(paths, runtime, failed)["state"] != "succeeded"


# DPS-02 D6 ------------------------------------------------------------------------
class StoppedBootstrapSystemd(FakeSystemd):
    """The Bootstrap unit is stopped (MainPID 0, is-active fails) until restarted."""

    def __init__(self, paths, **kwargs):
        super().__init__(paths, pid=0, **kwargs)

    def __call__(self, argv, **kwargs):
        argv = list(argv)
        if argv[1:2] == ["is-active"]:
            self.calls.append(argv)
            return SimpleNamespace(returncode=0 if self.pid else 3, stdout="", stderr="")
        return super().__call__(argv, **kwargs)


@pytest.mark.parametrize("changed", [(), ("ppu_site_worker.py",), ("ppu-bootstrap-service.py",)])
def test_dps02_ssh_rescue_starts_a_stopped_bootstrap_whatever_changed(tmp_path, changed):
    """Physical DPS-02 H07: all PLASMA services stopped, local rescue succeeded but
    left the Bootstrap stopped (basis changed_files -> not_required)."""
    paths = _device(tmp_path)
    systemd = StoppedBootstrapSystemd(paths)
    restarter, _ = _restart(paths, systemd)
    receipt = restarter.after_deploy(_result(changed=changed), api_transaction_id=None)
    assert receipt["basis"] == "not_running" and receipt["mode"] == "local"
    assert receipt["state"] == "restarted" and receipt["after_pid"] == 1
    assert receipt["running_code"]["resident"] == deployment.resident_code_identity(
        paths.bootstrap_install_root)
    assert systemd.restarts() == 1


def test_dps02_running_bootstrap_keeps_the_code_based_decision(tmp_path):
    paths = _device(tmp_path)
    systemd = FakeSystemd(paths)
    restarter, _ = _restart(paths, systemd)
    receipt = restarter.after_deploy(_result(changed=()), api_transaction_id=None)
    assert receipt["state"] == "not_required" and receipt["basis"] == "changed_files"
    assert systemd.restarts() == 0


def test_p2_unit_only_change_restarts_with_loaded_unit_evidence(tmp_path):
    paths = _device(tmp_path)
    deployment.write_running_code(paths.bootstrap_state_root, paths.bootstrap_install_root,
                                  pid=100, systemd_root=paths.systemd_root)
    unit = paths.systemd_root / UNIT
    unit.write_text(unit.read_text() + "RestartSec=7\n")
    systemd = FakeSystemd(paths)
    restarter, _ = _restart(paths, systemd)
    receipt = restarter.after_deploy(_result(changed=("systemd/" + UNIT,)), api_transaction_id=None)
    assert receipt["state"] == "restarted"
    assert receipt["unit_evidence"][UNIT]["sha256"] == hashlib.sha256(unit.read_bytes()).hexdigest()
    assert receipt["unit_evidence"][UNIT]["loaded"]["NeedDaemonReload"] == "no"


def test_p2_lost_timer_recovers_started_bootstrap_without_second_restart(tmp_path):
    paths = _device(tmp_path)
    _old_running_code(paths)
    systemd = FakeSystemd(paths)
    restarter, _ = _restart(paths, systemd)
    receipt = restarter.after_deploy(_result(), api_transaction_id=API)
    assert receipt["state"] == "scheduled"
    # New process after reboot/service-manager recovery; transient timer was lost.
    systemd.pid = 101
    deployment.write_running_code(paths.bootstrap_state_root, paths.bootstrap_install_root,
                                  pid=101, systemd_root=paths.systemd_root)
    recovered = restarter.reconcile_started()
    assert recovered["state"] == "restarted" and recovered["recovered"] is True
    assert systemd.restarts() == 0
    assert restarter.reconcile_started()["state"] == "restarted"


@pytest.mark.parametrize("fault", ["reload", "fragment", "command", "dependency"])
def test_p2_running_unit_mismatch_fails_existing_restart_receipt(tmp_path, fault):
    paths = _device(tmp_path)
    (paths.systemd_root / "plasma-enroll-boot.service").write_text(
        "[Service]\nExecStart=/usr/bin/python3 /opt/plasma/bootstrap/ppu-enroll.py boot-consume\n")
    _old_running_code(paths)
    systemd = FakeSystemd(paths)
    def bad(argv, **kwargs):
        result = systemd(argv, **kwargs)
        if argv[1] == "show" and argv[2] == "plasma-enroll-boot.service":
            before, after = {
                "reload": ("NeedDaemonReload=no", "NeedDaemonReload=yes"),
                "fragment": (f"FragmentPath={paths.systemd_root}", "FragmentPath=/wrong"),
                "command": ("argv[]=/usr/bin/python3", "argv[]=/wrong/python"),
                "dependency": ("Before=plasma-bootstrap.service", "Before=unrelated.service"),
            }[fault]
            result.stdout = result.stdout.replace(before, after)
        return result
    restarter, _ = _restart(paths, bad)
    receipt = restarter.after_deploy(_result(), api_transaction_id=None)
    assert receipt["state"] == "failed" and receipt["reason"] == "RUNNING_UNIT_UNVERIFIED"
