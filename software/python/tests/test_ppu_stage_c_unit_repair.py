"""#1990: a Stage C unit without its file, and a PPU without any PLASMA unit.

Host only. Installer, Coordinator, snapshot and unit files are the real ones, all
below tmp_path. Only ``systemctl`` is simulated, and unlike the other fixtures it
refuses what systemd v249 refuses (the Z2 runs Ubuntu 22.04): stop of a unit
without a file that is not running is exit status 5 (dbus-unit.c:1872); the other
names of the same call are still handled. Wants= of a missing unit is ignored.
"""
from __future__ import annotations

import itertools
import re
import shutil
import subprocess
import tarfile
import types
from dataclasses import replace
from pathlib import Path

import pytest

from .ppu_control_plane_fixture import real_control_plane
from .test_ppu_bootstrap_deployment import _paths, _request, deployment
from .test_ppu_full_copy_deployment import _sha
from .test_ppu_z2_installer import _fake_release, installer as installer_module

STAGE_C = installer_module.STAGE_C_SERVICES
SERVER, GATEWAY, HELPER = "plasma-server.service", "plasma-web.service", "plasma-runtime-activation.service"
MANAGED = (*STAGE_C, SERVER, GATEWAY, HELPER)


class Systemd:
    def __init__(self, root: Path):
        self.root, self.text, self.active, self.calls = root, {}, {}, []
        self.broken, self.bad_setting = set(), set()
        self.ids = itertools.count(1)

    def _read(self, name):
        unit = self.root / name
        if not unit.is_file():
            return None
        return "\n".join([unit.read_text(), *(p.read_text() for p in sorted((self.root / (name + ".d")).glob("*.conf")))])

    def _load(self, name):
        if self.text.get(name) is None:
            self.text[name] = self._read(name)
        return self.text[name]

    def _names(self, name, key):
        return " ".join(re.findall(rf"^{key}=(.*)$", self.text.get(name) or "", re.M)).split()

    def start(self, name, required=True):
        if self._load(name) is None:
            if required:
                raise LookupError(f"Unit {name} not found.")
            return
        if name in self.broken:
            if required:
                raise LookupError(f"Job for {name} failed.")
            return
        if name in self.active:
            return
        for dep in self._names(name, "Requires"):
            if dep.endswith(".service"):
                self.start(dep)
        for dep in self._names(name, "Wants"):
            if dep.endswith(".service"):
                self.start(dep, required=False)
        self.active[name] = f"{next(self.ids):032x}"

    def _users(self, name):
        return [u for u in list(self.active) if name in self._names(u, "Requires") + self._names(u, "PartOf")]

    def stop(self, name):
        if self._load(name) is None and name not in self.active:
            raise LookupError(f"Unit {name} not loaded.")
        self.active.pop(name, None)
        for user in self._users(name):
            self.stop(user)

    def restart(self, names):
        for name in names:
            if self._load(name) is None:
                raise LookupError(f"Unit {name} not found.")
        again = list(names)
        for name in names:
            again += [u for u in self._users(name) if u not in again]
        for name in again:
            self.active.pop(name, None)
        for name in again:
            self.start(name)

    def reload(self):
        self.text = {name: self._read(name) for name in {*self.text, *self.active}}

    def boot(self):
        self.text, self.active = {}, {}
        for link in sorted((self.root / "multi-user.target.wants").glob("plasma-*")):
            if link.name in MANAGED:
                self.start(link.name)

    def run(self, argv, **kwargs):
        assert argv[0] == "systemctl", argv
        args = list(argv[1:])
        self.calls.append(tuple(args))
        verb, names = args[0], [a for a in args[1:] if not a.startswith("-")]
        error, out = "", ""
        code = 0
        if verb == "daemon-reload":
            self.reload()
        elif verb == "list-units":
            pass
        elif verb == "show":
            name = names[0]
            self._load(name)
            load = ("bad-setting" if name in self.bad_setting else
                    "loaded" if self.text[name] is not None else "not-found")
            shown = {"LoadState": load, "ActiveState": "active" if name in self.active else "inactive",
                     "InvocationID": self.active.get(name, "")}
            wanted = next(a for a in args if a.startswith("--property=")).split("=", 1)[1].split(",")
            out = "".join(f"{key}={shown[key]}\n" for key in wanted)
        elif verb == "is-active":
            code = 0 if all(n in self.active for n in names) else 3
        elif verb == "enable":
            wants = self.root / "multi-user.target.wants"
            wants.mkdir(exist_ok=True)
            for name in names:
                (wants / name).unlink(missing_ok=True)
                (wants / name).symlink_to("../" + name)
                if "--now" in args:
                    self.start(name)
        elif verb == "restart":
            try:
                self.restart(names)
            except LookupError as exc:
                code, error = 5, str(exc)
        elif verb in {"start", "stop"}:
            for name in names:  # every name is handled; the first error wins
                try:
                    getattr(self, verb)(name)
                except LookupError as exc:
                    code, error = code or 5, error or str(exc)
        else:
            raise AssertionError(argv)
        if kwargs.get("check") and code:
            raise subprocess.CalledProcessError(code, argv, stderr=error)
        return types.SimpleNamespace(returncode=code, stdout=out, stderr=error)


class Device:
    def __init__(self, tmp_path, monkeypatch, installer):
        from .test_z2_python_runtime_artifact import MODULE as tool, _built
        self.tmp, self.mp, self.installer = tmp_path, monkeypatch, installer
        self.paths = _paths(tmp_path)
        request = _request(tmp_path)
        shutil.rmtree(self.paths.product_root / "python")
        artifact, sidecar = _built(tmp_path, monkeypatch, "runtime-python")
        self.request = replace(request, release_artifact=_fake_release(tmp_path / "release"), sidecar=None,
                               python_artifact=artifact, python_sidecar=sidecar)
        bundle = tmp_path / "release/bundle/plasma-release"
        shutil.rmtree(bundle / "runtime/control-plane")
        _core, runtime, _manifest = real_control_plane()
        shutil.copytree(runtime / "control-plane", bundle / "runtime/control-plane")
        shutil.copytree(runtime / "root-code", bundle / "runtime/root-code")
        (bundle / "SHA256SUMS").write_text("".join(
            f"{_sha(p)}  {p.relative_to(bundle).as_posix()}\n"
            for p in sorted(bundle.rglob("*")) if p.is_file() and p.name != "SHA256SUMS"))
        with tarfile.open(self.request.release_artifact, "w:gz") as archive:
            archive.add(bundle, arcname="plasma-release")
        Path(str(self.request.release_artifact) + ".sha256").write_text(
            f"{_sha(self.request.release_artifact)}  {self.request.release_artifact.name}\n")
        self.sd = Systemd(self.paths.systemd_root)
        (tmp_path / "proc").mkdir()
        monkeypatch.setattr(installer, "Path", lambda *a: tmp_path / "proc" if a == ("/proc",) else Path(*a))
        monkeypatch.setattr(installer, "subprocess", types.SimpleNamespace(
            run=self.sd.run, CalledProcessError=subprocess.CalledProcessError,
            SubprocessError=subprocess.SubprocessError))
        monkeypatch.setattr(installer, "_require_target_baseline", lambda: None)
        monkeypatch.setattr(installer, "validate_plasma_python",
                            lambda path, **kw: installer.PythonRuntime(path, "3.12.13", "armv7l"))
        monkeypatch.setattr(installer.os, "chown", lambda *a: None)
        monkeypatch.setattr(installer.pwd, "getpwnam", lambda n: types.SimpleNamespace(pw_uid=1, pw_gid=1))
        monkeypatch.setattr(installer.grp, "getgrnam", lambda n: types.SimpleNamespace(gr_gid=1))
        real_install = installer.install_release
        monkeypatch.setattr(installer, "install_release",
                            lambda verified, **kw: real_install(verified, ensure_service_account=lambda: None, **kw))
        load = deployment._load_installer
        monkeypatch.setattr(deployment, "_load_installer",
                            lambda path: tool if Path(path).name == "z2-python-runtime.py" else load(path))
        self.fail_health = None
        monkeypatch.setattr(installer, "_health_ready", self._health)
        monkeypatch.setattr(deployment, "runtime_down_hardware_blockers", lambda: [])
        monkeypatch.setattr(deployment, "quiesce_runtime_for_restart", lambda *a, **kw: {})
        self.tx = itertools.count(1)

    def _health(self, _host):
        # gateway_base.py: ready means the Runtime answers; it does not look at Stage C.
        if self.fail_health is not None:
            raise self.fail_health
        if not {SERVER, GATEWAY} <= set(self.sd.active):
            raise self.installer.Z2InstallerError("not ready")
        return {"gateway": "alive", "execution": "ready"}

    def _quiesce(self):
        if SERVER not in self.sd.active:
            raise deployment._RuntimeQuiesceDenied("RUNTIME_CONTROL_SOCKET_UNAVAILABLE")
        return {"token": "t", "ttl_s": 60}

    def coordinator(self):
        tx = f"tx-{next(self.tx)}"
        return deployment.DeploymentCoordinator(
            paths=self.paths, installer=self.installer, transaction_id_factory=lambda: tx,
            runtime_restart_quiesce=self._quiesce)

    def update(self):
        self.sd.calls.clear()
        coordinator = self.coordinator()
        try:
            result, error = coordinator.execute(self.request), None
        except deployment.DeploymentError as exc:
            result, error = None, str(exc)
        record = coordinator.journal.read()
        return types.SimpleNamespace(result=result, error=error, state=record.state, code=record.error_code,
                                     active=set(self.sd.active), calls=list(self.sd.calls))

    def installed(self):
        first = self.update()
        assert first.error is None and first.active == set(MANAGED), first
        return self

    def lose(self, unit):
        self.sd.stop(unit)
        (self.paths.systemd_root / unit).unlink()
        self.sd.reload()


@pytest.fixture
def device(tmp_path, monkeypatch):
    return Device(tmp_path, monkeypatch, installer_module)


@pytest.fixture
def device(tmp_path, monkeypatch):
    return Device(tmp_path, monkeypatch, installer_module)


NOT_READY = installer_module.Z2InstallerError("not ready")


class _PowerLoss(BaseException):
    """Bypasses ordinary exception compensation, as process loss would."""


def test_first_installation_on_a_ppu_without_plasma_units(device):
    first = device.update()
    assert first.error is None and first.state == "runtime_active" and first.active == set(MANAGED)
    # Installed again: nothing is touched.
    again = device.update()
    assert again.error is None and not any(c[0] in {"restart", "start", "stop"} for c in again.calls)


def test_failed_first_installation_is_rolled_back_to_no_plasma_unit(device):
    device.fail_health = NOT_READY
    failed = device.update()
    assert failed.state == "rolled_back" and not failed.active
    assert not any((device.paths.systemd_root / unit).exists() for unit in MANAGED)
    device.fail_health = None
    assert device.update().active == set(MANAGED)


@pytest.mark.parametrize("lost", [(STAGE_C[0],), (STAGE_C[1],), STAGE_C])
def test_same_release_repairs_missing_stage_c_units_without_restarting_the_runtime(device, lost):
    device.installed()
    for unit in lost:
        device.lose(unit)
    runtime = device.sd.active[SERVER]
    repaired = device.update()
    assert repaired.error is None and repaired.active == set(MANAGED)
    assert device.sd.active[SERVER] == runtime
    assert repaired.result["installer_evidence"]["activation"]["started"] == sorted(lost)


@pytest.mark.parametrize("unit", STAGE_C)
def test_missing_unit_file_of_a_running_service_gets_the_current_unit(device, unit):
    device.installed()
    (device.paths.systemd_root / unit).unlink()
    before = device.sd.active[unit]
    repaired = device.update()
    assert repaired.error is None and repaired.active == set(MANAGED)
    assert device.sd.active[unit] != before


@pytest.mark.parametrize("unit", STAGE_C)
def test_repair_that_does_not_start_is_rolled_back_with_the_runtime_running(device, unit):
    device.installed().lose(unit)
    device.sd.broken.add(unit)
    failed = device.update()
    assert failed.state == "rolled_back" and failed.active == set(MANAGED) - {unit}
    assert not (device.paths.systemd_root / unit).exists()
    device.sd.broken.clear()
    assert device.update().active == set(MANAGED)


@pytest.mark.parametrize("unit", STAGE_C)
@pytest.mark.parametrize("failure", [None, NOT_READY])
def test_python_replacement_with_a_missing_unit(device, unit, failure):
    device.installed().lose(unit)
    from .test_z2_python_runtime_artifact import _built
    artifact, sidecar = _built(device.tmp, device.mp, "replacement", marker="# replacement\n")
    device.request = replace(device.request, python_artifact=artifact, python_sidecar=sidecar)
    library = device.paths.product_root / "python/3.12.13/lib/python3.12/os.py"
    old = library.read_text()
    device.fail_health = failure
    done = device.update()
    if failure is None:
        assert done.error is None and done.active == set(MANAGED)
        assert library.read_text() == "# replacement\n"
    else:
        assert done.state == "rolled_back" and done.active == set(MANAGED) - {unit}
        assert library.read_text() == old


@pytest.mark.parametrize("unit", STAGE_C)
def test_interrupted_update_with_a_missing_unit_recovers(device, unit):
    device.installed().lose(unit)
    device.fail_health = _PowerLoss()
    with pytest.raises(_PowerLoss):
        device.update()
    device.fail_health = None
    fresh = device.coordinator()
    with fresh._deployment_lock():
        pass
    assert fresh.journal.read().state == "rolled_back"
    assert set(device.sd.active) == set(MANAGED) - {unit}
    assert device.update().active == set(MANAGED)


def test_only_a_missing_and_inactive_unit_is_left_out_of_the_stop(device):
    device.installed()
    device.lose(STAGE_C[0])
    device.sd.calls.clear()
    installer_module.stop_python_consumers(device.paths)
    stop = next(c for c in device.sd.calls if c[0] == "stop")
    assert set(stop[1:]) == set(MANAGED) - {STAGE_C[0]} and not device.sd.active
    # A unit systemd cannot read is not "missing": systemd refuses it, and so do we.
    device.sd.bad_setting.add(STAGE_C[0])
    with pytest.raises(installer_module.Z2InstallerError, match="exit status 5"):
        installer_module.stop_python_consumers(device.paths)


def test_unreadable_unit_state_refuses_before_any_stop(device):
    device.installed()
    run = device.sd.run
    def unreadable(argv, **kwargs):
        if argv[1] == "show":
            raise subprocess.CalledProcessError(1, argv)
        return run(argv, **kwargs)
    device.mp.setattr(installer_module.subprocess, "run", unreadable)
    with pytest.raises(subprocess.CalledProcessError):
        installer_module.stop_python_consumers(device.paths)
    assert set(device.sd.active) == set(MANAGED)
