"""The operator's unlock of a Mock PPU through the authenticated Bootstrap (#1954).

A real Bootstrap server and Manager coordinator; the Runtime control socket is
a recorder, so every test shows exactly what reached the Runtime.
"""
from __future__ import annotations

import json
import os
import socket
import sys
import threading
from dataclasses import replace
from http.client import HTTPConnection

import pytest

from .test_lom_p2a2_gateway_g13 import _manager, _ticket, lab, service  # noqa: F401 - lab is a fixture

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Unix control socket")
SHOWN = "a" * 32
ASK = {"action": "reservation.recover", "recovery_id": SHOWN, "explicit_request": True}


class Runtime:
    """Answers like the Runtime: only the current ``recovery_id`` is accepted."""

    def __init__(self, path):
        self.requests, self.answer = [], True
        self.socket = socket.socket(socket.AF_UNIX)
        self.socket.bind(str(path))
        os.chmod(path, 0o600)
        self.socket.listen()
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                connection, _ = self.socket.accept()
            except OSError:
                return
            with connection:
                request = json.loads(connection.makefile().readline())
                if request["operation"] != "recover_resource_reservation":
                    reply = {"ok": True, "result": {"busy": False}}
                else:
                    self.requests.append(request)
                    if not self.answer:
                        continue                    # applied or not: the answer is lost
                    reply = ({"ok": True, "result": {"state": "NONE"}} if request["recovery_id"] == SHOWN
                             else {"ok": False, "error": {"message": "no matching Resource Reservation recovery"}})
                connection.sendall(json.dumps(reply).encode() + b"\n")


@pytest.fixture
def mock(lab):  # noqa: F811
    ppu, gateway, paths, tmp_path = lab
    target = tmp_path / "package-target.json"
    ppu.bootstrap_paths = replace(paths, package_target_file=target)
    runtime = Runtime(paths.runtime_control_socket)
    _store, manager = _manager(tmp_path, ppu, gateway, "a")
    manager.enrollment("z2", {"entry": "ticket", "ticket": _ticket(ppu)})

    def platform(name):
        target.write_text(json.dumps({"platform": name, "board": name, "fpga_part": name}))
        target.chmod(0o600)
    platform("mock")
    yield manager, runtime, platform, ppu
    runtime.socket.close()


def test_one_confirmed_request_unlocks_the_reservation_that_was_shown(mock):
    manager, runtime, _platform, _ppu = mock
    status, body = manager.recovery_action("z2", ASK)
    assert status == 200 and body["result"] == {"reservation": "NONE"}
    assert runtime.requests == [{"operation": "recover_resource_reservation", "recovery_id": SHOWN}]


@pytest.mark.parametrize("name", ["z2", "zynq", "Mock", ""])
def test_a_ppu_that_is_not_a_mock_is_never_unlocked(mock, name):
    manager, runtime, platform, _ppu = mock
    platform(name)
    status, body = manager.recovery_action("z2", ASK)
    assert (status, body["error"]) == (403, "RESERVATION_RECOVERY_MOCK_ONLY")
    assert runtime.requests == []


@pytest.mark.parametrize("damage", [
    lambda path: path.unlink(), lambda path: path.write_text("{"), lambda path: path.chmod(0o644)])
def test_an_unproven_platform_is_not_a_mock(mock, damage):
    manager, runtime, _platform, ppu = mock
    damage(ppu.bootstrap_paths.package_target_file)
    status, body = manager.recovery_action("z2", ASK)
    assert (status, body["error"]) == (403, "RESERVATION_RECOVERY_MOCK_ONLY")
    assert runtime.requests == []


def test_a_stale_recovery_id_is_refused_by_the_runtime(mock):
    manager, runtime, _platform, _ppu = mock
    status, body = manager.recovery_action("z2", {**ASK, "recovery_id": "b" * 32})
    assert (status, body["error"]) == (409, "RESERVATION_RECOVERY_REFUSED")
    assert "no matching" in body["detail"] and len(runtime.requests) == 1


@pytest.mark.parametrize("recovery_id", [None, "", "a" * 31, "A" * 32, 7, ["a" * 32]])
def test_a_request_without_the_shown_id_never_reaches_the_runtime(mock, recovery_id):
    manager, runtime, _platform, _ppu = mock
    status, body = manager.recovery_action("z2", {**ASK, "recovery_id": recovery_id})
    assert status == 409 and body["ok"] is False
    assert runtime.requests == []


@pytest.mark.parametrize("explicit", [None, False, "true", 1])
def test_a_request_that_is_not_explicit_is_refused_by_the_manager_and_the_ppu(mock, explicit):
    manager, runtime, _platform, _ppu = mock
    ask = {**ASK, "explicit_request": explicit}
    with pytest.raises(ValueError):
        manager.recovery_action("z2", ask)
    _entry, _record, client, _payload, device_id, token = manager._authenticated("z2")
    status, body = client._json("POST", "/v1/controller/recovery", credential=token,
                                device_id=device_id, body=ask, timeout_s=10.0)
    assert (status, body["error"]) == (400, "RECOVERY_ACTION_NOT_REQUESTED")
    assert runtime.requests == []


def test_an_unauthenticated_request_is_refused(mock):
    _manager_a, runtime, _platform, ppu = mock
    connection = HTTPConnection("127.0.0.1", ppu.server_port, timeout=10)
    connection.request("POST", "/v1/controller/recovery", body=json.dumps(ASK),
                       headers={"Content-Type": "application/json"})
    assert connection.getresponse().status == 401
    assert runtime.requests == []


def test_a_lost_answer_is_reported_as_unconfirmed_and_not_sent_again(mock):
    manager, runtime, _platform, _ppu = mock
    runtime.answer = False
    status, body = manager.recovery_action("z2", ASK)
    assert (status, body["error"]) == (503, "RESERVATION_RECOVERY_UNCONFIRMED")
    assert len(runtime.requests) == 1


def test_a_runtime_that_is_not_there_is_a_refusal(mock):
    manager, runtime, _platform, ppu = mock
    ppu.bootstrap_paths.runtime_control_socket.unlink()
    status, body = manager.recovery_action("z2", ASK)
    assert (status, body["error"]) == (409, "RESERVATION_RECOVERY_REFUSED")
    assert runtime.requests == []


def test_the_action_is_a_recovery_class_and_documented():
    controller = service._controller_module()
    assert "reservation.recover" in controller.RECOVERY_ACTIONS
    assert "reservation.recover" not in controller.NORMAL_WRITES
    spec = (service.Path(__file__).resolve().parents[3]
            / "docs/development/opf-local-owner-mode-p2a0-enrollment-spec.md").read_text(encoding="utf-8")
    assert "`reservation.recover`" in spec
