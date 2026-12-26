"""The built-in Mock on macOS (#1925): what macOS has instead of /proc and
process-group ownership. The installed package is exercised on a real Mac by
tools/qualification/macos-control-station-installer-acceptance.py."""

from __future__ import annotations

import ctypes
import importlib.util
import plistlib
import socket
import struct
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from plasma_server import mock_ppu

from .ppu_control_plane_fixture import staged_control_plane

ROOT = Path(__file__).resolve().parents[3]
MACOS = ROOT / "controller" / "packaging" / "macos"
SCRIPTS = staged_control_plane()


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_boot_identity_comes_from_the_kernel_or_is_refused(monkeypatch):
    module = _load(SCRIPTS / "ppu_controller.py", "macos_mock_controller")
    failed = [0]

    def sysctlbyname(name, value, _size, _new, _new_size):
        assert name == b"kern.bootsessionuuid"
        if not failed[0]:
            value.value = b"6B29FC40-CA47-1067-B31D-00DD010662DA"
        return failed[0]

    monkeypatch.setattr(module.sys, "platform", "darwin")
    monkeypatch.setattr(ctypes, "CDLL", lambda _name: SimpleNamespace(sysctlbyname=sysctlbyname))
    assert module.boot_id() == "6B29FC40-CA47-1067-B31D-00DD010662DA"
    failed[0] = -1
    with pytest.raises(module.ControllerError):
        module.boot_id()


def test_a_deployment_owner_is_alive_only_with_its_own_start_time(monkeypatch):
    module = _load(SCRIPTS / "ppu-bootstrap-deployment.py", "macos_mock_deployment")
    started = {"at": (1798210940, 528777)}

    def proc_pidinfo(_pid, flavor, _arg, info, size):
        assert flavor == 3 and size == 136
        if started["at"] is None:
            return 0
        struct.pack_into("=QQ", info, 120, *started["at"])
        return size

    monkeypatch.setattr(module.sys, "platform", "darwin")
    monkeypatch.setattr(ctypes, "CDLL", lambda _name: SimpleNamespace(proc_pidinfo=proc_pidinfo))
    owner = module.operation_owner("api", "one")
    assert owner["process_start"] == "1798210940.528777" and module.owner_alive(owner)
    started["at"] = (1798210940, 528778)      # the same pid, another process
    assert not module.owner_alive(owner)
    started["at"] = None
    assert not module.owner_alive(owner)


@pytest.mark.parametrize(("path", "server"), [
    (ROOT / "software/python/plasma_web/gateway_runner.py", "GatewayHTTPServer"),
    (SCRIPTS / "ppu-bootstrap-service.py", "BootstrapHTTPServer")])
def test_servers_do_not_look_up_a_host_name_on_macos(monkeypatch, path, server):
    monkeypatch.setattr(sys, "platform", "darwin")
    name = "plasma_web.macos_mock_gateway" if server.startswith("Gateway") else "macos_mock_bootstrap"
    owner = getattr(_load(path, name), server)
    monkeypatch.setattr(socket, "getfqdn", lambda *_a: pytest.fail("host name lookup"))
    bound = SimpleNamespace(allow_reuse_address=True, allow_reuse_port=False, address_family=socket.AF_INET,
                            server_address=("127.0.0.1", 0), socket=socket.socket())
    try:
        owner.server_bind(bound)
        assert bound.server_address[1] > 0
    finally:
        bound.socket.close()


@pytest.mark.parametrize(("platform", "queue"), [("linux", 5), ("darwin", 64)])
def test_bootstrap_takes_a_burst_of_manager_connections_on_macos(monkeypatch, platform, queue):
    monkeypatch.setattr(sys, "platform", platform)
    service = _load(SCRIPTS / "ppu-bootstrap-service.py", f"macos_mock_queue_{platform}")
    assert service.BootstrapHTTPServer.request_queue_size == queue


@pytest.mark.parametrize(("platform", "own_group"), [("linux", True), ("darwin", False)])
def test_roles_share_the_launchd_job_group_only_on_macos(monkeypatch, tmp_path, platform, own_group):
    started, ended = {}, []
    process = SimpleNamespace(pid=77, poll=lambda: None, terminate=lambda: ended.append("terminate"),
                              kill=lambda: ended.append("kill"))
    monkeypatch.setattr(mock_ppu.subprocess, "Popen", lambda *_a, **kw: started.update(kw) or process)
    monkeypatch.setattr(mock_ppu.os, "killpg", lambda pid, signum: ended.append((pid, int(signum))))
    monkeypatch.setattr(mock_ppu.sys, "platform", platform)
    mock_ppu.Stack(mock_ppu.MockPPUSpec(root=tmp_path, control_plane=tmp_path))._spawn("runtime", ["x"])
    assert started["start_new_session"] is own_group
    mock_ppu._end(process)
    mock_ppu._end(process, kill=True)
    assert ended == ([(77, 15), (77, 9)] if own_group else ["terminate", "kill"])


def test_the_package_loads_the_mock_but_never_runs_it():
    agent = plistlib.loads((MACOS / "com.plasma.mock.plist").read_bytes())
    assert agent["Label"] == "com.plasma.mock"
    assert agent["RunAtLoad"] is False and agent["KeepAlive"] is False
    assert "AbandonProcessGroup" not in agent     # launchd ends what the launcher leaves
    assert agent["ProgramArguments"][-1].endswith("/current/bin/run-mock.sh")
    launcher = (MACOS / "run-mock.sh").read_text()
    subprocess.run(["sh", "-n", str(MACOS / "run-mock.sh")], check=True)
    assert "--fleet-size" not in launcher and "--host" not in launcher   # one PPU on 127.0.0.1
    assert "export PLASMA_MOCK_LAUNCH_AGENT=com.plasma.mock" in (MACOS / "run-manager.sh").read_text()


def test_every_package_action_ends_the_mock_and_loads_it_before_the_manager():
    install, control, uninstall = ((MACOS / name).read_text() for name in (
        "postinstall.sh", "service-control.sh", "uninstall-pilot.sh"))
    # Backup, copy and rollback cover the same three agents; stop covers them all.
    assert install.count("for label in com.plasma.mock com.plasma.manager com.plasma.console; do") == 3
    assert install.count("for label in com.plasma.console com.plasma.manager com.plasma.mock; do") == 1
    assert "com.plasma.manager com.plasma.console; do" not in install.replace("com.plasma.mock com.plasma.manager", "")
    # The Manager reads the agent state when it starts.
    assert install.index("start_service com.plasma.mock") < install.index("start_service com.plasma.manager")
    assert control.count("bootout_label com.plasma.mock\n") == 3
    assert control.index('bootstrap_plist "$MOCK_PLIST"') < control.index('bootstrap_plist "$MANAGER_PLIST"')
    assert "for label in com.plasma.console com.plasma.manager com.plasma.mock; do" in uninstall
    assert "LaunchAgents/com.plasma.mock.plist" in uninstall
