from __future__ import annotations

import importlib.util
import json
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from .ppu_control_plane_fixture import release_with_root_code, verify_real_control_plane
from .ppu_control_plane_fixture import staged_control_plane

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = staged_control_plane() / "ppu-bootstrap-deployment.py"
SPEC = importlib.util.spec_from_file_location("ppu_bootstrap_deployment", SCRIPT)
assert SPEC and SPEC.loader
deployment = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = deployment
SPEC.loader.exec_module(deployment)


class FakeInstallPaths:
    def __init__(self, *, product_root, config_root, state_root, log_root, systemd_root):
        self.product_root = Path(product_root)
        self.config_root = Path(config_root)
        self.state_root = Path(state_root)
        self.log_root = Path(log_root)
        self.systemd_root = Path(systemd_root)

    @property
    def releases_root(self):
        return self.product_root / "releases"

    @property
    def current(self):
        return self.product_root / "current"


class FakeInstaller:
    InstallPaths = FakeInstallPaths

    def __init__(self, *, fail_verify=False, fail_install=None):
        self.fail_verify = fail_verify
        self.fail_install = fail_install
        self.calls = []

    def verify_release(self, artifact, *, sidecar, extract_to):
        self.calls.append("verify")
        if self.fail_verify:
            raise RuntimeError("bad digest")
        Path(extract_to).mkdir(parents=True)
        return SimpleNamespace(release_id="1.2.3-aaaaaaaaaaaa", archive_sha256="d" * 64,
                               git_sha="a" * 40, root=release_with_root_code(extract_to))

    def verify_control_plane(self, verified):
        return verify_real_control_plane(verified)

    def stop_python_consumers(self, paths):
        self.calls.append("stop-python-consumers")

    def _systemctl(self, *args):
        self.calls.append(("systemctl", *args))
        if args[:2] == ("enable", "--no-reload") and hasattr(self, "test_systemd_root"):
            wants = self.test_systemd_root / "multi-user.target.wants"
            wants.mkdir(exist_ok=True)
            for name in args[2:]:
                link = wants / name
                link.unlink(missing_ok=True)
                link.symlink_to("../" + name)

    def validate_plasma_python(self, path, *, product_root):
        self.calls.append("python")
        return SimpleNamespace(path=path, version="3.12.13", architecture="armv7l", releaselevel="final")

    def _require_target_baseline(self):
        self.calls.append("baseline")

    def _previous_current(self, current):
        self.calls.append("previous")
        return Path("/opt/plasma/releases/1.2.2-bbbbbbbbbbbb")

    def _copy_release(self, verified, target, *, in_use=False, proofs=None):
        self.calls.append("stage")
        Path(target).mkdir(parents=True, exist_ok=True)

    def _health_ready(self, host):
        self.calls.append("health")
        return {"ok": True, "gateway": "alive", "execution": "ready"}

    def install_release(self, verified, **kwargs):
        self.calls.append("activate")
        if self.fail_install:
            if "restored" in self.fail_install:
                kwargs["on_rollback"]()
            raise RuntimeError(self.fail_install)
        health = kwargs["health_check"](kwargs["gateway_host"])
        return {"result": "PASS", "release_id": verified.release_id, "gateway_readiness": health}


def _paths(tmp_path: Path):
    return deployment.DeploymentPaths(
        bootstrap_state_root=tmp_path / "bootstrap",
        product_root=tmp_path / "opt" / "plasma",
        config_root=tmp_path / "etc" / "plasma",
        runtime_state_root=tmp_path / "var" / "lib" / "plasma",
        log_root=tmp_path / "var" / "log" / "plasma",
        systemd_root=tmp_path / "etc" / "systemd" / "system",
        root_lock_dir=tmp_path / "run" / "plasma-z2-swd05",
        reload_fence=tmp_path / "run" / "lock" / "plasma-mmio.lock",
        legacy_root_entry=tmp_path / "libexec" / "z2-path2-root-entry",
    )


def _request(tmp_path: Path):
    artifact = tmp_path / "release.tar.gz"
    sidecar = tmp_path / "release.tar.gz.sha256"
    python = tmp_path / "opt" / "plasma" / "python" / "3.12.13" / "bin" / "python3"
    artifact.write_bytes(b"artifact")
    sidecar.write_text("sidecar", encoding="utf-8")
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_text("python", encoding="utf-8")
    return deployment.DeploymentRequest(
        release_artifact=artifact,
        sidecar=sidecar,
        plasma_python=python,
        gateway_host="192.168.2.99",
        ppu_id="ppu-01",
        facility_id="lab",
        display_name="PPU 01",
    )


def _coordinator(tmp_path: Path, installer, runtime_restart_quiesce=None):
    counter = iter([100.0 + i for i in range(30)])
    installer.test_systemd_root = _paths(tmp_path).systemd_root
    if runtime_restart_quiesce is None:
        def runtime_restart_quiesce():
            installer.calls.append("quiesce")
            return {"token": "quiesce-test", "ttl_s": 60}
    return deployment.DeploymentCoordinator(
        paths=_paths(tmp_path), installer=installer,
        clock=lambda: next(counter), transaction_id_factory=lambda: "tx-001",
        runtime_restart_quiesce=runtime_restart_quiesce,
    )


def _write_journal(tmp_path: Path, *, state: str, error_code=None, error_message=None, mode=0o600):
    path = _paths(tmp_path).journal
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "schema_version": 1, "transaction_id": "tx-old", "state": state, "sequence": 4,
        "started_at_epoch_s": 10.0, "updated_at_epoch_s": 11.0,
        "release_artifact": "/tmp/old-release.tar.gz", "release_id": "old-release",
        "artifact_sha256": "a" * 64, "previous_release": "/opt/plasma/releases/older",
        "error_code": error_code, "error_message": error_message,
    }, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    path.chmod(mode)
    return path


def test_successful_transaction_orders_verify_stage_activate_health(tmp_path: Path):
    installer = FakeInstaller()
    coordinator = _coordinator(tmp_path, installer)
    result = coordinator.execute(_request(tmp_path))
    assert result["result"] == "PASS"
    assert result["transaction"]["state"] == "runtime_active"
    assert result["transaction"]["api_transaction_id"] is None  # Local CLI remains independent.
    assert result["capabilities"]["fpga_update"] is False
    assert installer.calls == ["verify", "python", "baseline", "previous", "stage", "quiesce",
        ("systemctl", "daemon-reload"),
        ("systemctl", "enable", "--no-reload", "plasma-bootstrap.service", "plasma-enroll-boot.service"),
        "activate", "health"]
    journal = json.loads(coordinator.paths.journal.read_text(encoding="utf-8"))
    assert journal["state"] == "runtime_active"
    assert coordinator.paths.journal.stat().st_mode & 0o077 == 0
    assert coordinator.paths.lock.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("site_count", [1, 2, 4, 8])
def test_deployment_coordinator_forwards_site_count_to_fresh_installer(
    tmp_path: Path, site_count: int
):
    class FreshInstaller(FakeInstaller):
        def _previous_current(self, current):
            self.calls.append("previous")
            return None

        def install_release(self, verified, **kwargs):
            assert kwargs["site_count"] == site_count
            return super().install_release(verified, **kwargs)

    request = replace(_request(tmp_path), site_count=site_count)
    result = _coordinator(tmp_path, FreshInstaller()).execute(request)
    assert result["result"] == "PASS"


@pytest.mark.parametrize("site_count", [0, 9, True, "2"])
def test_invalid_deployment_site_count_fails_before_mutation(tmp_path: Path, site_count):
    installer = FakeInstaller()
    coordinator = _coordinator(tmp_path, installer)
    with pytest.raises(deployment.DeploymentError, match="site_count"):
        coordinator.execute(replace(_request(tmp_path), site_count=site_count))
    assert installer.calls == []
    assert not coordinator.paths.journal.exists()


def test_api_transaction_id_is_recorded_by_the_locked_coordinator(tmp_path: Path):
    coordinator = _coordinator(tmp_path, FakeInstaller())
    api_id = "f" * 32
    result = coordinator.execute(replace(_request(tmp_path), api_transaction_id=api_id))
    assert result["transaction"]["api_transaction_id"] == api_id
    journal = json.loads(coordinator.paths.journal.read_text(encoding="utf-8"))
    assert journal["api_transaction_id"] == api_id
    assert journal["transaction_id"] == result["transaction"]["transaction_id"]


@pytest.mark.parametrize("api_id", ["", "f" * 31, "F" * 32, "unknown", True])
def test_invalid_api_transaction_id_is_rejected_before_coordinator_mutation(tmp_path: Path, api_id):
    coordinator = _coordinator(tmp_path, FakeInstaller())
    with pytest.raises(deployment.DeploymentError, match="API transaction identity"):
        coordinator.execute(replace(_request(tmp_path), api_transaction_id=api_id))
    assert not coordinator.paths.journal.exists()


def test_verification_failure_is_terminal_and_never_stages(tmp_path: Path):
    installer = FakeInstaller(fail_verify=True)
    coordinator = _coordinator(tmp_path, installer)
    with pytest.raises(deployment.DeploymentError, match="verification failed"):
        coordinator.execute(_request(tmp_path))
    journal = json.loads(coordinator.paths.journal.read_text(encoding="utf-8"))
    assert journal["state"] == "verify_failed"
    assert installer.calls == ["verify"]


def test_activation_failure_with_installer_rollback_is_classified_rolled_back(tmp_path: Path):
    installer = FakeInstaller(fail_install="activation failed and previous configuration/release was restored")
    coordinator = _coordinator(tmp_path, installer)
    with pytest.raises(deployment.DeploymentError, match="deployment failed"):
        coordinator.execute(_request(tmp_path))
    journal = json.loads(coordinator.paths.journal.read_text(encoding="utf-8"))
    assert journal["state"] == "rolled_back"
    assert journal["error_code"] == "activation_failed_rolled_back"


def test_release_staging_refusal_is_terminal_before_quiesce_and_admits_the_next_update(tmp_path: Path):
    """DEP-B B06-04: a same-ID payload collision found while staging changes
    nothing active; it must not fence every later deployment as recovery."""
    class CollidingInstaller(FakeInstaller):
        def _copy_release(self, verified, target, *, in_use=False, proofs=None):
            self.calls.append("stage")
            raise RuntimeError("installed release checksum manifest differs from verified input")

    installer = CollidingInstaller()
    coordinator = _coordinator(tmp_path, installer)
    with pytest.raises(deployment.DeploymentError, match="release staging refused"):
        coordinator.execute(_request(tmp_path))
    journal = json.loads(coordinator.paths.journal.read_text(encoding="utf-8"))
    assert (journal["state"], journal["error_code"]) == ("verify_failed", "release_staging_refused")
    assert "quiesce" not in installer.calls and "activate" not in installer.calls
    follow_up = FakeInstaller()
    result = _coordinator(tmp_path, follow_up).execute(_request(tmp_path))
    assert result["result"] == "PASS"


@pytest.mark.parametrize("running_same_release", [True, False])
def test_staging_defers_repair_of_the_release_the_runtime_runs(tmp_path: Path, running_same_release):
    seen = {}

    class RedeployInstaller(FakeInstaller):
        def _previous_current(self, current):
            self.calls.append("previous")
            target = _paths(tmp_path).product_root / "releases" / "1.2.3-aaaaaaaaaaaa"
            return target if running_same_release else target.with_name("1.2.2-bbbbbbbbbbbb")

        def _copy_release(self, verified, target, *, in_use=False, proofs=None):
            seen["in_use"] = in_use
            return super()._copy_release(verified, target, in_use=in_use)

    installer = RedeployInstaller()
    assert _coordinator(tmp_path, installer).execute(_request(tmp_path))["result"] == "PASS"
    assert seen["in_use"] is running_same_release
    # The repair itself runs inside install_release, after the quiesce.
    assert installer.calls.index("quiesce") < installer.calls.index("activate")


def test_rollback_failure_requires_recovery(tmp_path: Path):
    installer = FakeInstaller(fail_install="activation failed; rollback also failed")
    coordinator = _coordinator(tmp_path, installer)
    with pytest.raises(deployment.DeploymentError):
        coordinator.execute(_request(tmp_path))
    journal = json.loads(coordinator.paths.journal.read_text(encoding="utf-8"))
    assert journal["state"] == "recovery_required"
    assert journal["error_code"] == "rollback_failed"


def test_interrupted_transaction_is_promoted_to_recovery_required_before_new_work(tmp_path: Path):
    journal_path = _write_journal(tmp_path, state="activating")
    installer = FakeInstaller()
    coordinator = _coordinator(tmp_path, installer)
    with pytest.raises(deployment.DeploymentError, match="interrupted in state activating"):
        coordinator.execute(_request(tmp_path))
    journal = json.loads(journal_path.read_text(encoding="utf-8"))
    assert journal["state"] == "recovery_required"
    assert journal["error_code"] == "interrupted_transaction"
    assert installer.calls == []


def test_recovery_required_journal_blocks_retry_without_overwriting_evidence(tmp_path: Path):
    journal_path = _write_journal(tmp_path, state="recovery_required", error_code="rollback_failed", error_message="manual recovery required")
    before = journal_path.read_text(encoding="utf-8")
    coordinator = _coordinator(tmp_path, FakeInstaller())
    with pytest.raises(deployment.DeploymentError, match="requires recovery"):
        coordinator.execute(_request(tmp_path))
    assert journal_path.read_text(encoding="utf-8") == before


def test_corrupt_or_overpermissive_journal_fails_closed(tmp_path: Path):
    paths = _paths(tmp_path)
    paths.bootstrap_state_root.mkdir(parents=True, exist_ok=True)
    paths.journal.write_text("not-json\n", encoding="utf-8")
    paths.journal.chmod(0o600)
    with pytest.raises(deployment.DeploymentError, match="journal is unreadable"):
        _coordinator(tmp_path, FakeInstaller()).execute(_request(tmp_path))
    _write_journal(tmp_path, state="runtime_active", mode=0o644)
    with pytest.raises(deployment.DeploymentError, match="permissions are too broad"):
        _coordinator(tmp_path, FakeInstaller()).execute(_request(tmp_path))


def test_upgrade_quiesce_denial_is_terminal_before_activation(tmp_path: Path):
    installer = FakeInstaller()

    def busy():
        installer.calls.append("quiesce")
        raise RuntimeError("RUNTIME_RESTART_QUIESCE_NOT_GRANTED: PPU execution is active")

    coordinator = _coordinator(tmp_path, installer, runtime_restart_quiesce=busy)
    with pytest.raises(deployment.DeploymentError, match="runtime upgrade quiesce denied"):
        coordinator.execute(_request(tmp_path))
    assert installer.calls == ["verify", "python", "baseline", "previous", "stage", "quiesce"]
    journal = json.loads(coordinator.paths.journal.read_text(encoding="utf-8"))
    assert journal["state"] == "verify_failed"
    assert journal["error_code"] == "runtime_quiesce_denied"
    # A refused upgrade leaves the PPU deployable again (no recovery_required).
    assert _coordinator(tmp_path, FakeInstaller(), runtime_restart_quiesce=lambda: {}).execute(
        _request(tmp_path))["result"] == "PASS"


def test_fresh_install_needs_no_runtime_quiesce(tmp_path: Path):
    class FreshInstaller(FakeInstaller):
        def _previous_current(self, current):
            self.calls.append("previous")
            return None

    installer = FreshInstaller()

    def must_not_run():
        raise AssertionError("fresh install has no running Runtime to quiesce")

    result = _coordinator(tmp_path, installer, runtime_restart_quiesce=must_not_run).execute(_request(tmp_path))
    assert result["result"] == "PASS"
    assert "quiesce" not in installer.calls


def test_kit_standalone_upgrade_without_runtime_socket_is_terminal_not_recovery(tmp_path: Path, monkeypatch):
    """Regression for Z2 #1282 D2: the Runtime upgrade runs this module from the
    Z2 PS kit scripts/ directory (no sibling helpers). A missing helper or an
    unavailable Runtime gate must end verify_failed, never recovery_required."""
    import importlib.util
    import shutil
    import sys

    kit_scripts = tmp_path / "kit-scripts"
    kit_scripts.mkdir()
    target = kit_scripts / "ppu-bootstrap-deployment.py"
    shutil.copyfile(Path(deployment.__file__), target)
    spec = importlib.util.spec_from_file_location("plasma_kit_standalone_deployment_tx", target)
    standalone = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = standalone
    spec.loader.exec_module(standalone)
    monkeypatch.setattr(standalone, "RUNTIME_CONTROL_SOCKET", tmp_path / "absent" / "control.sock")

    installer = FakeInstaller()
    counter = iter([100.0 + i for i in range(30)])
    coordinator = standalone.DeploymentCoordinator(
        paths=_paths(tmp_path), installer=installer,
        clock=lambda: next(counter), transaction_id_factory=lambda: "tx-kit",
    )
    with pytest.raises(standalone.DeploymentError, match="RUNTIME_CONTROL_SOCKET_UNAVAILABLE"):
        coordinator.execute(_request(tmp_path))
    assert "activate" not in installer.calls
    journal = json.loads(coordinator.paths.journal.read_text(encoding="utf-8"))
    assert journal["state"] == "verify_failed"
    assert journal["error_code"] == "runtime_quiesce_denied"


def test_journal_records_observed_monotonic_phase_duration(tmp_path, monkeypatch):
    ticks = iter([10.0, 10.125, 10.375])
    monkeypatch.setattr(deployment.time, "monotonic", lambda: next(ticks))
    journal = deployment.Journal(tmp_path / "journal.json", clock=lambda: 1000.0)
    record = deployment.DeploymentRecord(schema_version=deployment.SCHEMA_VERSION,
        transaction_id="timing", state="received", sequence=0,
        started_at_epoch_s=1000.0, updated_at_epoch_s=1000.0, release_artifact="kit")
    journal.write(record, "received")
    journal.write(record, "verifying")
    journal.write(record, "verified")
    assert journal.phase_durations_ms == {"received": 125.0, "verifying": 250.0}
    assert "phase_durations_ms" not in json.loads(journal.path.read_text())

def timer_output(load="loaded", unit="disabled", active="inactive"):
    return f"LoadState={load}\nActiveState={active}\nUnitFileState={unit}\n"


APT_OFF = {timer: "off" for timer in deployment.APT_TIMERS}


def test_os_provisioning_uses_only_missing_kit_packages(tmp_path, monkeypatch):
    packages = tmp_path / "os-dependencies"
    packages.mkdir()
    for name in ("chrony", "libedit2"):
        (packages / (name + ".deb")).write_bytes(b"fixture")
    installed = {"libedit2"}
    calls = []
    assert deployment.OS_REQUIRED_PACKAGES == ("chrony",)

    def runner(argv, **kwargs):
        calls.append(argv)
        if argv[0] == "dpkg-query":
            output = "".join(f"{name}\tinstalled\t1.0\n" for name in installed)
            return SimpleNamespace(returncode=0, stdout=output, stderr="")
        if argv[0] == "dpkg":
            return SimpleNamespace(returncode=0, stdout="armhf\n" if argv[1] == "--print-architecture" else "", stderr="")
        if argv[0] == "dpkg-deb":
            return SimpleNamespace(returncode=0, stdout=Path(argv[2]).stem if argv[-1] == "Package" else "armhf", stderr="")
        if argv[0] == "apt-get" and "-s" in argv:
            return SimpleNamespace(returncode=0, stdout="Remv systemd-timesyncd\nInst chrony\n", stderr="")
        if argv[0] == "apt-get":
            installed.add("chrony")
        return SimpleNamespace(returncode=0, stdout=timer_output() if argv[1] == "show" else "", stderr="")

    monkeypatch.setattr(deployment, "_chrony_ready", lambda: "chrony" in installed)
    result = deployment._provision_os_dependencies(packages, runner=runner)
    assert result == {"action": "installed", "packages": {"chrony": "1.0"},
                      "chrony": {"service": "active", "chronyc": "available", "synchronization": "NOT_VERIFIED"},
                      "automatic_apt": APT_OFF}
    apt = [cmd for cmd in calls if cmd[0] == "apt-get"]
    assert len(apt) == 2
    assert all("Dir::Etc::sourcelist=/dev/null" in cmd and "Dir::Etc::sourceparts=-" in cmd
               and str(packages / "chrony.deb") in cmd
               and str(packages / "libedit2.deb") not in cmd for cmd in apt)
    calls.clear()
    assert deployment._provision_os_dependencies(packages, runner=runner)["action"] == "reused"
    assert not any(cmd[0] == "apt-get" or cmd[:2] == ["systemctl", "disable"] for cmd in calls)


class TimerHost:
    """Chrony is ready; the two APT timers are as given."""

    def __init__(self, monkeypatch, *states, disable=0, works=True, show=0):
        self.units = dict(zip(deployment.APT_TIMERS, states))
        self.disable, self.works, self.show, self.calls = disable, works, show, []
        monkeypatch.setattr(deployment, "_chrony_ready", lambda: True)

    def __call__(self, argv, **_kwargs):
        self.calls.append(argv)
        code, output = 0, ""
        if argv[0] == "dpkg-query":
            output = "chrony\tinstalled\t1.0\n"
        elif argv[:2] == ["systemctl", "show"]:
            code, output = self.show, timer_output(*self.units[argv[-1]])
        elif argv[:2] == ["systemctl", "disable"]:
            code = self.disable
            if not code and self.works:
                self.units.update({timer: ("loaded", "disabled", "inactive") for timer in argv[3:]})
        return SimpleNamespace(returncode=code, stdout=output, stderr="failure" if code else "")

    @property
    def changes(self):
        return [c for c in self.calls if c[0] != "dpkg-query" and c[:2] != ["systemctl", "show"]]


ON, OFF = ("loaded", "enabled", "active"), ("loaded", "disabled", "inactive")
ABSENT = ("not-found", "", "inactive")
DAILY, UPGRADE = deployment.APT_TIMERS


@pytest.mark.parametrize("states, stopped, evidence", [
    ((ON, ON), [DAILY, UPGRADE], ["off", "off"]),
    ((OFF, ON), [UPGRADE], ["off", "off"]),
    ((ABSENT, ON), [UPGRADE], ["absent", "off"]),
    ((("loaded", "enabled", "inactive"), OFF), [DAILY], ["off", "off"]),    # returns at next boot
    ((("loaded", "disabled", "active"), OFF), [DAILY], ["off", "off"]),     # still running now
    ((OFF, OFF), [], ["off", "off"]),
    ((ABSENT, ABSENT), [], ["absent", "absent"]),
    ((("masked", "masked", "inactive"), OFF), [], ["off", "off"]),
])
def test_os_provisioning_turns_off_automatic_apt_updates(tmp_path, monkeypatch, states, stopped, evidence):
    host = TimerHost(monkeypatch, *states)
    journal = []
    for expected in ("configured" if stopped else "reused", "reused"):
        result = deployment._provision_os_dependencies(
            tmp_path, runner=host, before_mutation=lambda: journal.append(len(host.changes)))
        assert result["action"] == expected
        assert result["automatic_apt"] == dict(zip(deployment.APT_TIMERS, evidence))
    # Only the timers are touched, once, and the journal is written first.
    # No service is stopped or killed: a running APT job ends by itself.
    assert host.changes == ([["systemctl", "disable", "--now", *stopped]] if stopped else [])
    assert journal == ([0] if stopped else [])


@pytest.mark.parametrize("fault", [{"disable": 1}, {"works": False}, {"show": 1}])
def test_automatic_apt_that_cannot_be_proved_off_fails(tmp_path, monkeypatch, fault):
    host = TimerHost(monkeypatch, ON, ON, **fault)
    with pytest.raises(deployment.DeploymentError) as error:
        deployment._provision_os_dependencies(tmp_path, runner=host)
    assert not isinstance(error.value, deployment.OSProvisioningRefused)
    with pytest.raises(deployment.DeploymentError):
        deployment._os_dependency_evidence(host)


def test_an_update_turns_off_automatic_apt_on_a_ready_ppu(tmp_path, monkeypatch):
    """Chrony is there already (every installed PPU): the step still runs."""
    host = TimerHost(monkeypatch, ON, ON)
    monkeypatch.setattr(deployment.subprocess, "run", host)

    class Fresh(FakeInstaller):
        def _previous_current(self, current):
            return None

    c = _coordinator(tmp_path, Fresh())
    first = c.provision_os(tmp_path, api_transaction_id="f" * 32)
    assert (first["action"], first["automatic_apt"]) == ("configured", APT_OFF)
    record = c.journal.read()
    assert (record.state, record.module) == ("verified", "os-provisioning")
    with c._deployment_lock(resume_os=("f" * 32, str(tmp_path.resolve()))):
        pass
    assert len(host.changes) == 1


@pytest.mark.parametrize("missing_package", [False, True])
def test_os_provisioning_refuses_missing_package_or_unrelated_removal(tmp_path, monkeypatch, missing_package):
    packages = tmp_path / "os-dependencies"
    packages.mkdir()
    (packages / ("libedit2.deb" if missing_package else "chrony.deb")).write_bytes(b"fixture")
    calls = []

    def runner(argv, **kwargs):
        calls.append(argv)
        if argv[0] == "dpkg-query":
            output = ""
        elif argv[0] == "dpkg":
            output = "armhf"
        elif argv[0] == "dpkg-deb":
            output = Path(argv[2]).stem if argv[-1] == "Package" else "armhf"
        else:
            output = "Remv plasma-unrelated"
        return SimpleNamespace(returncode=0, stdout=output, stderr="")

    monkeypatch.setattr(deployment, "_chrony_ready", lambda: False)
    with pytest.raises(deployment.OSProvisioningRefused,
                       match="missing OS dependencies" if missing_package else "unrelated OS packages"):
        deployment._provision_os_dependencies(packages, runner=runner)
    apt = [cmd for cmd in calls if cmd[0] == "apt-get"]
    assert len(apt) == (0 if missing_package else 1)
    assert not apt or "-s" in apt[0]


@pytest.mark.parametrize("phase", ["simulate", "install", "enable", "audit"])
def test_os_provisioning_distinguishes_preflight_and_possible_mutation(tmp_path, monkeypatch, phase):
    packages = tmp_path / "packages"
    packages.mkdir()
    (packages / "chrony.deb").write_bytes(b"fixture")
    calls = []

    def runner(argv, **kwargs):
        calls.append(argv)
        if argv[0] == "dpkg-query":
            output = ""
        elif argv[0] == "dpkg":
            output = "armhf" if argv[1] == "--print-architecture" else ("unconfigured package" if phase == "audit" else "")
        elif argv[0] == "dpkg-deb":
            output = "chrony" if argv[-1] == "Package" else "armhf"
        else:
            output = ""
        failed = ((phase == "simulate" and argv[0] == "apt-get" and "-s" in argv)
                  or (phase == "install" and argv[0] == "apt-get" and "-s" not in argv)
                  or (phase == "enable" and argv[0] == "systemctl"))
        return SimpleNamespace(returncode=int(failed), stdout=output, stderr="failure" if failed else "")

    monkeypatch.setattr(deployment, "_chrony_ready", lambda: False)
    with pytest.raises(deployment.DeploymentError) as error:
        deployment._provision_os_dependencies(packages, runner=runner)
    assert isinstance(error.value, deployment.OSProvisioningRefused) == (phase == "simulate")
    assert any(cmd[0] == "apt-get" and "-s" not in cmd for cmd in calls) == (phase != "simulate")


@pytest.mark.parametrize("outcome", ["preflight", "partial", "interrupted", "ready"])
def test_api_os_provisioning_journals_before_mutation_and_preserves_unknown(tmp_path, monkeypatch, outcome):
    class Fresh(FakeInstaller):
        def _previous_current(self, current):
            return None

    c = _coordinator(tmp_path, Fresh())
    api = "f" * 32
    packages = tmp_path / "os-dependencies"
    packages.mkdir()
    def missing():
        raise deployment.DeploymentError("OS packages missing")
    monkeypatch.setattr(deployment, "_os_dependency_evidence", missing)

    def provision(path, *, before_mutation):
        assert path == packages
        if outcome == "preflight":
            raise deployment.OSProvisioningRefused("simulation refused")
        before_mutation()
        record = c.journal.read()
        assert record.state == "staging" and record.api_transaction_id == api
        assert record.module == "os-provisioning"
        if outcome == "partial":
            raise deployment.DeploymentError("apt-get failed")
        if outcome == "interrupted":
            raise KeyboardInterrupt()
        return {"action": "installed"}

    monkeypatch.setattr(deployment, "_provision_os_dependencies", provision)
    if outcome == "ready":
        assert c.provision_os(packages, api_transaction_id=api)["action"] == "installed"
        assert c.journal.read().state == "verified"
        with c._deployment_lock(resume_os=(api, str(packages))):
            pass
        with pytest.raises(deployment.DeploymentError, match="interrupted"):
            with c._deployment_lock(resume_os=("e" * 32, str(packages))):
                pass
    else:
        expected = {"preflight": deployment.OSProvisioningRefused,
                    "partial": deployment.DeploymentError, "interrupted": KeyboardInterrupt}[outcome]
        with pytest.raises(expected):
            c.provision_os(packages, api_transaction_id=api)
        if outcome == "preflight":
            assert c.journal.read() is None
        else:
            assert c.journal.read().state == ("recovery_required" if outcome == "partial" else "staging")
            with pytest.raises(deployment.DeploymentError, match="recovery"):
                with c._deployment_lock(resume_os=(api, str(packages))):
                    pass


def test_runtime_activation_consumes_only_matching_verified_os_phase(tmp_path, monkeypatch):
    class Fresh(FakeInstaller):
        def _previous_current(self, current):
            return None

    c = _coordinator(tmp_path, Fresh())
    api = "f" * 32
    request = replace(_request(tmp_path), api_transaction_id=api)
    packages = request.release_artifact.parent / "os-dependencies"
    packages.mkdir()

    def missing():
        raise deployment.DeploymentError("OS packages missing")
    monkeypatch.setattr(deployment, "_os_dependency_evidence", missing)

    def provision(path, *, before_mutation):
        before_mutation()
        return {"action": "installed"}

    monkeypatch.setattr(deployment, "_provision_os_dependencies", provision)
    c.provision_os(packages, api_transaction_id=api)
    assert c.journal.read().state == "verified"
    result = c.execute(request)
    assert result["result"] == "PASS"
    assert c.journal.read().state == "runtime_active"
    assert c.journal.read().api_transaction_id == api
    assert c.journal.read().module is None


# --- DPS-02 D2: Force / SSH rescue with the Runtime DOWN (Coordinator execution) ---
#
# T09/T15 proved only admission. These drive the real Coordinator through
# provision_os() and execute()/_execute_locked(): the Runtime lease/quiesce is
# skipped only under this process's live Force DEPLOYMENT gate, with no Runtime
# listening AND the hardware observed quiet. Everything else keeps the
# Runtime-owned lease/quiesce (and #1282's refusal when it is absent).

def _hardware(tmp_path, monkeypatch, *, openocd=False):
    seals, records = tmp_path / "hw" / "seals", tmp_path / "hw" / "swd"
    seals.mkdir(parents=True)
    records.mkdir()
    monkeypatch.setattr(deployment, "SITE_SEAL_DIR", seals)
    monkeypatch.setattr(deployment, "SITE_ADMISSION_RECORD_DIR", records)
    monkeypatch.setattr(deployment, "FPGA_RELOAD_FENCE", tmp_path / "hw" / "plasma-mmio.lock")
    monkeypatch.setattr(deployment, "_openocd_running", lambda: openocd)
    monkeypatch.setattr(deployment, "RUNTIME_CONTROL_SOCKET", tmp_path / "absent" / "control.sock")
    return seals, records


def _gate(tmp_path, *, route="api", force=True, alive=True):
    gate = deployment.OperationGate(_paths(tmp_path).operation_state)
    gate.path.parent.mkdir(parents=True, exist_ok=True)
    if route == "local":     # SSH rescue: the device-local claim from BOOTING/RECOVERY
        gate._write("RECOVERY", reason="POST FAIL")
        return gate.claim_deployment(deployment.operation_owner("local", "rescue"),
                                     runtime_control_socket=tmp_path / "absent" / "control.sock",
                                     local=True)
    owner = deployment.operation_owner("api", "force", force=force)
    if not alive:
        owner = {**owner, "process_start": "0"}
    return gate._write("DEPLOYMENT", reason="force" if force else "deployment", owner=owner)


def _refusing_quiesce(installer, message="RUNTIME_CONTROL_SOCKET_UNAVAILABLE"):
    def quiesce():
        installer.calls.append("quiesce")
        raise RuntimeError(message)
    return quiesce


@pytest.mark.parametrize("route", ["api", "local"])
def test_dps02_force_with_runtime_down_executes_without_runtime_quiesce(tmp_path, monkeypatch, route):
    _hardware(tmp_path, monkeypatch)
    assert _gate(tmp_path, route=route)["owner"]["force"] is True
    installer = FakeInstaller()
    result = _coordinator(tmp_path, installer, runtime_restart_quiesce=_refusing_quiesce(installer)
                          ).execute(_request(tmp_path))
    assert result["result"] == "PASS"
    assert "quiesce" not in installer.calls and "activate" in installer.calls


@pytest.mark.parametrize("seal, force", [("file", False), ("last-job", False), ("unreadable", False),
                                         ("file", True)])
def test_a_release_never_replaces_the_worker_of_a_sealed_site(tmp_path, monkeypatch, seal, force):
    """#1956 PR E: the PPU is IDLE now; the new Worker might not know the seal and open the Site."""
    seals, _records = _hardware(tmp_path, monkeypatch)
    if seal == "file":
        (seals / "site2.sealed").write_text("{}")
    elif seal == "unreadable":
        monkeypatch.setattr(deployment, "SITE_SEAL_DIR", seals / "x")
        (seals / "x").write_text("not a directory")
    _gate(tmp_path, force=force)
    installer, released = FakeInstaller(), []
    monkeypatch.setattr(deployment, "quiesce_runtime_for_restart",
                        lambda _socket, *, release_token: released.append(release_token))

    def quiesce():
        if seal == "last-job" and not released:  # it ended sealed just before the quiesce
            (seals / "site2.sealed").write_text("{}")
        return {"token": "t"}
    run = lambda: _coordinator(  # noqa: E731
        tmp_path, installer, runtime_restart_quiesce=quiesce).execute(_request(tmp_path))
    if force:  # an explicit Force with a running Runtime: as before
        monkeypatch.setattr(deployment, "runtime_admission", lambda *_a, **_k: {"state": "IDLE"})
        assert run()["result"] == "PASS"
    else:
        with pytest.raises(deployment.DeploymentError, match="SITE_SEALED"):
            run()
        assert "activate" not in installer.calls and released == ["t"]  # the PPU works on
        journal = json.loads(_paths(tmp_path).journal.read_text(encoding="utf-8"))
        assert (journal["state"], journal["error_code"]) == ("verify_failed", "runtime_quiesce_denied")
        assert seal == "unreadable" or (seals / "site2.sealed").exists()
        (seals / "site2.sealed").unlink(missing_ok=True)
        monkeypatch.setattr(deployment, "SITE_SEAL_DIR", seals)
        assert run()["result"] == "PASS"  # verified or rebooted


@pytest.mark.parametrize("blocker", ["seal", "admission_record", "openocd", "openocd_unknown",
                                     "fence_held"])
def test_dps02_runtime_down_is_not_safe_off_without_quiet_hardware(tmp_path, monkeypatch, blocker):
    import fcntl
    seals, records = _hardware(tmp_path, monkeypatch,
                               openocd={"openocd": True, "openocd_unknown": None}.get(blocker, False))
    if blocker == "seal":
        (seals / "site1.sealed").write_text("{}")
    if blocker == "admission_record":
        (records / "swd-site2-admission").write_text("")
    if blocker == "fence_held":
        fence = deployment.FPGA_RELOAD_FENCE.open("w")
        fcntl.flock(fence.fileno(), fcntl.LOCK_EX)
    _gate(tmp_path)
    installer = FakeInstaller()
    with pytest.raises(deployment.DeploymentError, match="HARDWARE_NOT_PROVEN_QUIET"):
        _coordinator(tmp_path, installer).execute(_request(tmp_path))
    assert "activate" not in installer.calls and "quiesce" not in installer.calls
    journal = json.loads(_paths(tmp_path).journal.read_text(encoding="utf-8"))
    assert (journal["state"], journal["error_code"]) == ("verify_failed", "runtime_quiesce_denied")
    if blocker == "seal":
        assert (seals / "site1.sealed").exists()     # a software repair never clears a seal


@pytest.mark.parametrize("gate", ["none", "normal", "dead_owner"])
def test_dps02_runtime_down_without_live_force_gate_keeps_quiesce_refusal(tmp_path, monkeypatch, gate):
    _hardware(tmp_path, monkeypatch)
    if gate != "none":
        _gate(tmp_path, force=gate != "normal", alive=gate != "dead_owner")
    installer = FakeInstaller()
    with pytest.raises(deployment.DeploymentError, match="runtime upgrade quiesce denied"):
        _coordinator(tmp_path, installer, runtime_restart_quiesce=_refusing_quiesce(installer)
                     ).execute(_request(tmp_path))
    assert "quiesce" in installer.calls and "activate" not in installer.calls


@pytest.mark.parametrize("reply", ["busy", "unknown"])
def test_dps02_force_never_skips_the_lease_of_a_listening_runtime(tmp_path, monkeypatch, reply):
    import socket
    import threading
    _hardware(tmp_path, monkeypatch)
    sock_dir = tmp_path / "rt"
    sock_dir.mkdir(mode=0o755)
    path = sock_dir / "c.sock"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    path.chmod(0o600)
    server.listen(4)
    body = (b'{"ok":true,"result":{"active":false,"execution":{"busy":true},'
            b'"resource_reservation":{"state":"NONE"}}}\n' if reply == "busy" else b'{"ok":false}\n')

    def serve():
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            with conn:
                conn.recv(4096)
                conn.sendall(body)
    threading.Thread(target=serve, daemon=True).start()
    monkeypatch.setattr(deployment, "RUNTIME_CONTROL_SOCKET", path)
    assert deployment.runtime_admission(None)["state"] == reply.upper()
    _gate(tmp_path)
    installer = FakeInstaller()
    try:
        with pytest.raises(deployment.DeploymentError, match="runtime upgrade quiesce denied"):
            _coordinator(tmp_path, installer, runtime_restart_quiesce=_refusing_quiesce(
                installer, "RUNTIME_RESTART_QUIESCE_NOT_GRANTED")).execute(_request(tmp_path))
    finally:
        server.close()
    assert "quiesce" in installer.calls and "activate" not in installer.calls


@pytest.mark.parametrize("case", ["force_quiet", "force_sealed", "no_force"])
def test_dps02_provision_os_runtime_asset_lease_under_force(tmp_path, monkeypatch, case):
    seals, _ = _hardware(tmp_path, monkeypatch)
    if case == "force_sealed":
        (seals / "site1.sealed").write_text("{}")
    if case != "no_force":
        _gate(tmp_path)
    leases, provisioned = [], []

    def lease():
        leases.append("lease")
        raise deployment.DeploymentError("ASSET_SET_CONTROL_SOCKET_UNAVAILABLE")

    def missing():
        raise deployment.DeploymentError("OS packages missing")

    def provision(path, *, before_mutation):
        provisioned.append(path)
        return {"action": "installed"}

    monkeypatch.setattr(deployment, "_os_dependency_evidence", missing)
    monkeypatch.setattr(deployment, "_provision_os_dependencies", provision)
    installer = FakeInstaller()     # previous release installed: an upgrade
    coordinator = deployment.DeploymentCoordinator(paths=_paths(tmp_path), installer=installer,
                                                   quiescence_lease=lease)
    packages = tmp_path / "os-dependencies"
    packages.mkdir()
    if case == "force_quiet":
        assert coordinator.provision_os(packages)["action"] == "installed"
        assert leases == [] and provisioned == [packages.resolve()]
        return
    with pytest.raises(deployment.DeploymentError,
                       match="HARDWARE_NOT_PROVEN_QUIET" if case == "force_sealed" else "SOCKET_UNAVAILABLE"):
        coordinator.provision_os(packages)
    assert provisioned == [] and leases == ([] if case == "force_sealed" else ["lease"])
